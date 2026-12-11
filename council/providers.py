"""Headless Windows adapters. All prompt material travels over standard input."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

DATA = Path(os.environ["LOCALAPPDATA"]) / "Council"
TOOLS = DATA / "tools"
HIDDEN = subprocess.CREATE_NO_WINDOW
MEMBERS = ("codex", "antigravity", "claude")
NAMES = dict(zip(MEMBERS, ("Codex", "Antigravity", "Claude Code")))


class SessionError(Exception):
    pass


class Cancelled(SessionError):
    pass


@lru_cache(maxsize=1)
def registered_codex():
    query = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation",
        ],
        capture_output=True,
        text=True,
        creationflags=HIDDEN,
        timeout=15,
    )
    if query.stdout.strip():
        return Path(query.stdout.strip()) / "app/resources/codex.exe"
    return None


def executable(member):
    programs = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    if member == "codex":
        candidates = [os.getenv("CODEX_APP_RUNTIME_CLI_PATH"), shutil.which("codex.exe")]
        try:
            candidates.extend(
                sorted(
                    (programs / "WindowsApps").glob("OpenAI.Codex_*/app/resources/codex.exe"),
                    reverse=True,
                )
            )
        except OSError:
            pass
        if not any(p and Path(p).is_file() for p in candidates):
            registered = registered_codex()
            if registered and not registered.is_file():
                registered_codex.cache_clear()
                registered = registered_codex()
            candidates.append(registered)
        npm = Path(os.environ["APPDATA"]) / "npm/node_modules/@openai/codex"
        if npm.is_dir():
            candidates.extend(
                npm.glob("node_modules/@openai/codex-win32-*/vendor/*/codex/codex.exe")
            )
    elif member == "antigravity":
        candidates = [
            TOOLS / "antigravity/agy.exe",
            shutil.which("agy.exe"),
            Path(os.environ["LOCALAPPDATA"]) / "agy/bin/agy.exe",
        ]
    else:
        candidates = [
            Path.home() / ".local/bin/claude.exe",
            shutil.which("claude.exe"),
            TOOLS / "claude/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
        ]
    return next((str(p) for p in candidates if p and Path(p).is_file()), None)


def cli_environment(exe):
    # The Windows updater starts its own visible console even when its parent is hidden.
    if Path(exe).name.casefold() == "agy.exe":
        return {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    return None


def read_cli(exe, args, stdin=""):
    with tempfile.TemporaryDirectory(prefix="council-account-") as folder:
        return subprocess.run(
            [exe, *args],
            cwd=folder,
            input=stdin,
            env=cli_environment(exe),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=HIDDEN,
        )


def claude_controls(exe, requests, model=""):
    args = [
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--tools",
        "",
        "--strict-mcp-config",
    ]
    if model:
        args.extend(["--model", model])
    stdin = "".join(
        json.dumps({"type": "control_request", "request_id": key, "request": value}) + "\n"
        for key, value in requests
    )
    return read_cli(exe, args, stdin)


def control_response(output, request_id):
    for line in output.splitlines():
        if line.strip():
            event = json.loads(line)
            reply = event.get("response", {})
            if event.get("type") == "control_response" and reply.get("request_id") == request_id:
                return reply.get("response", {})
    return {}


class ProcessGroup:
    def __init__(self):
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.children = set()

    def check(self):
        if self.event.is_set():
            raise Cancelled("Discussion stopped.")

    @staticmethod
    def kill(process):
        if process.poll() is None:
            subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=HIDDEN,
            )

    def stop(self):
        with self.lock:
            self.event.set()
            children = list(self.children)
        for process in children:
            self.kill(process)

    def run(self, args, stdin, cwd):
        with self.lock:
            self.check()
            process = subprocess.Popen(
                args,
                cwd=cwd,
                env=cli_environment(args[0]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=HIDDEN,
            )
            self.children.add(process)
        try:
            try:
                out, err = process.communicate(stdin.encode(), timeout=240)
            except subprocess.TimeoutExpired:
                self.kill(process)
                process.communicate()
                raise SessionError("The provider timed out. Try again in a moment.")
            self.check()
            return (
                process.returncode,
                out.decode("utf-8", "replace"),
                err.decode("utf-8", "replace"),
            )
        finally:
            with self.lock:
                self.children.discard(process)


def provider_error(name, message):
    if re.search(
        r"quota|capacity|rate.limit|usage.limit|resource.exhausted|429|credits", message, re.I
    ):
        return SessionError(f"{name} reported a usage limit. Check the account and retry later.")
    if re.search(r"authenticat|log.?in|sign.?in|unauthorized|401|credentials", message, re.I):
        return SessionError(f"{name} needs sign-in. Open Connections and reconnect it.")
    if re.search(r"model.*(?:available|found|valid|supported)", message, re.I):
        return SessionError(f"{name} could not use the selected model. Check Connections.")
    return SessionError(f"{name} could not complete its turn. Check its connection and retry.")


MODEL_FIELDS = {
    "codex": ("codex_model", "codex_effort"),
    "antigravity": ("gemini_model", None),
    "claude": ("direct_model", "direct_effort"),
}


class Providers:
    def __init__(self, group, settings):
        self.group = group
        self.settings = dict(settings)
        self.paths = {key: executable(key) for key in MEMBERS}

    def ask(self, member, prompt):
        model_key, effort_key = MODEL_FIELDS[member]
        return self._ask(member, prompt, self.settings[model_key], self.settings.get(effort_key))

    def summarize(self, member, prompt):
        return self._ask(
            member, prompt, self.settings["summary_model"], self.settings["summary_effort"]
        )

    def _ask(self, member, prompt, model, effort):
        name = NAMES[member]
        exe = self.paths[member]
        if not exe:
            raise SessionError(f"{name} is missing. Open Connections to set it up.")
        with tempfile.TemporaryDirectory(prefix="council-") as temp:
            reply = Path(temp) / "answer.txt"
            if member == "codex":
                args = [
                    exe,
                    "exec",
                    "--ignore-user-config",
                    "--ignore-rules",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "-s",
                    "read-only",
                    "-c",
                    'approval_policy="never"',
                    "--color",
                    "never",
                    "-o",
                    str(reply),
                ]
                if model:
                    args.extend(["--model", model])
                if effort:
                    args.extend(
                        [
                            "-c",
                            "model_reasoning_effort=" + json.dumps(effort),
                        ]
                    )
                args.append("-")
            elif member == "claude":
                args = [
                    exe,
                    "-p",
                    "--output-format",
                    "json",
                    "--no-session-persistence",
                    "--tools",
                    "",
                    "--strict-mcp-config",
                    "--disable-slash-commands",
                    "--permission-mode",
                    "dontAsk",
                ]
                if model:
                    args.extend(["--model", model])
                if effort:
                    args.extend(["--effort", effort])
            else:
                args = [
                    exe,
                    "--mode",
                    "plan",
                    "--input-format",
                    "stream-json",
                    "--output-format",
                    "stream-json",
                    "--model",
                    model,
                ]
                prompt = (
                    json.dumps(
                        {"event": "user", "message": {"content": prompt}}, ensure_ascii=False
                    )
                    + "\n"
                )
            try:
                code, out, err = self.group.run(args, prompt, temp)
            except SessionError as exc:
                if isinstance(exc, Cancelled):
                    raise
                raise SessionError(f"{name} · {exc}") from exc
            except OSError as exc:
                raise SessionError(f"{name} could not start. Check its installation.") from exc
            if code:
                raise provider_error(name, err + out[-1500:])
            try:
                if member == "codex":
                    answer = reply.read_text(encoding="utf-8")
                elif member == "claude":
                    envelope = json.loads(out)
                    if envelope.get("is_error") or envelope.get("subtype") != "success":
                        raise provider_error(name, str(envelope.get("result", "")))
                    answer = envelope["result"]
                else:
                    results = [
                        event["result"]
                        for line in out.splitlines()
                        if line.strip() and (event := json.loads(line)).get("event") == "result"
                    ]
                    if len(results) != 1 or results[0]["status"] != "SUCCESS":
                        raise provider_error(
                            name, str(results[-1].get("error", "")) if results else err
                        )
                    answer = results[0]["response"]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise SessionError(
                    f"{name} returned an unreadable response. Retry this prompt."
                ) from exc
            if not isinstance(answer, str) or not answer.strip() or len(answer) > 200_000:
                raise SessionError(f"{name} returned an empty or oversized response.")
            return answer.strip()
