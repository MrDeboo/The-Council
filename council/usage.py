"""Read connection state and quota windows without sending a model prompt."""

import json
import re
import subprocess
import tempfile
import threading

from .providers import HIDDEN, claude_controls, control_response, executable, read_cli


def window(label, remaining, reset=None):
    if type(remaining) not in (int, float) or not 0 <= remaining <= 100:
        return []
    return [{"label": label, "remaining": remaining, "reset": reset}]


def codex_windows(result, model):
    limits = result.get("rateLimits") or {}
    for item in (result.get("rateLimitsByLimitId") or {}).values():
        if model and item.get("normalModelSlug") == model:
            limits = item
            break
    windows = []
    for key, default in (("primary", "Primary limit"), ("secondary", "Secondary limit")):
        bucket = limits.get(key) or {}
        used = bucket.get("usedPercent")
        duration = bucket.get("windowDurationMins")
        if isinstance(used, (int, float)):
            label = {300: "5 hours", 10080: "Weekly", 1440: "Daily"}.get(duration)
            windows += window(
                label or (f"{duration} minutes" if duration else default),
                100 - used,
                bucket.get("resetsAt"),
            )
    return windows


def codex_usage(exe, model):
    # The app server needs stdin to stay open until it returns the account result.
    with (
        tempfile.TemporaryDirectory(prefix="council-account-") as folder,
        subprocess.Popen(
            [exe, "app-server"],
            cwd=folder,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            creationflags=HIDDEN,
        ) as process,
    ):
        timer = threading.Timer(18, process.kill)
        timer.start()

        def send(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        def receive(request_id):
            for line in process.stdout:
                response = json.loads(line)
                if response.get("id") == request_id:
                    return response.get("result", {})
            return {}

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "council", "title": "Council", "version": "1.0"},
                        "capabilities": {},
                    },
                }
            )
            if not receive(1):
                return []
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read", "params": {}})
            return codex_windows(receive(2), model)
        finally:
            timer.cancel()
            process.kill()


def gemini_windows(groups, model):
    groups = [group for group in groups if "gemini" in group.get("name", "").lower()]
    if len(groups) > 1:
        base = re.sub(r"-(?:low|medium|high|xhigh|max|ultra)$", "", model).replace("-", " ").lower()
        groups = [
            group
            for group in groups
            if base and base in (group.get("name", "") + " " + group.get("description", "")).lower()
        ]
    windows = []
    for group in groups:
        for item in group.get("buckets", []):
            fraction = item.get("remaining_fraction")
            if type(fraction) in (int, float):
                label = {"5h": "5 hours", "weekly": "Weekly", "daily": "Daily"}.get(
                    item.get("window")
                )
                windows += window(
                    label or item.get("name", "Model quota"), 100 * fraction, item.get("reset_time")
                )
    return windows


def claude_windows(report):
    if not report.get("rate_limits_available"):
        return []
    windows = []
    for item in (report.get("rate_limits") or {}).get("limits", []):
        if item.get("is_active") is False:
            continue
        percent = item.get("percent_precise")
        if percent is None:
            percent = item.get("percent")
        if type(percent) not in (int, float):
            continue
        label = {
            "weekly": "Weekly",
            "session": "5 hours",
            "five_hour": "5 hours",
            "daily": "Daily",
        }.get(item.get("group")) or item.get("kind", "Plan limit").replace("_", " ").capitalize()
        scope = ((item.get("scope") or {}).get("model") or {}).get("display_name")
        windows += window(
            f"{label} · {scope}" if scope else label, 100 - percent, item.get("resets_at")
        )
    return windows


def read_account(member, model):
    status = "Unverified"
    try:
        exe = executable(member)
        if not exe:
            return "Missing", []
        args = {
            "antigravity": ["usage", "--json"],
            "codex": ["login", "status"],
            "claude": ["auth", "status"],
        }[member]
        check = read_cli(exe, args)
        output = check.stdout + check.stderr
        if member == "antigravity" and not check.returncode:
            report = json.loads(check.stdout)
            if report.get("status") == "SUCCESS":
                groups = report.get("command", {}).get("data", {}).get("groups", [])
                if groups:
                    return "Ready", gemini_windows(groups, model)
        elif member == "claude" and check.stdout.strip():
            signed_in = json.loads(check.stdout).get("loggedIn")
            if signed_in is False:
                return "Sign in", []
            if signed_in is True:
                status = "Ready"
                reply = claude_controls(
                    exe,
                    [
                        ("start", {"subtype": "initialize"}),
                        ("usage", {"subtype": "get_usage", "skip_behaviors": True}),
                    ],
                    model,
                )
                return status, claude_windows(control_response(reply.stdout, "usage"))
        elif member == "codex" and not check.returncode and "logged in" in output.lower():
            status = "Ready"
            return status, codex_usage(exe, model)
        if re.search(
            r"not logged in|not signed in|unauthenticated|authentication required|login required|sign in",
            output,
            re.I,
        ):
            status = "Sign in"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
        pass
    return status, []
