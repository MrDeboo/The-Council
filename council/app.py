import base64
import ctypes
import json
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import webview

from .consensus import discuss
from .files import apply_change, prepare_changes, snapshot
from .model_catalog import discover
from .project import Project, project_from_message
from .providers import (
    DATA,
    MEMBERS,
    MODEL_FIELDS,
    NAMES,
    Cancelled,
    ProcessGroup,
    Providers,
    SessionError,
    cli_environment,
    executable,
)
from .usage import read_account

SUMMARY_DEFAULTS = {"summary_provider": "codex", "summary_model": "", "summary_effort": "medium"}
DEFAULTS = {
    **SUMMARY_DEFAULTS,
    "rounds": 3,
    "gemini_model": "gemini-4-carbon-medium",
    "codex_model": "",
    "codex_effort": "low",
    "direct_model": "",
    "direct_effort": "",
}
GUIDES = {
    "codex": "https://developers.openai.com/codex/cli/",
    "antigravity": "https://antigravity.google/docs/cli/getting-started/",
    "claude": "https://code.claude.com/docs/en/setup",
}


def parse_prompt(prompt):
    words = prompt.strip().split(maxsplit=1)
    if words and words[0].lower() == "/goal":
        return True, words[1] if len(words) == 2 else ""
    return False, prompt.strip()


class Council:
    def __init__(self, folder=DATA):
        self._folder = Path(folder)
        self._folder.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._changes = threading.Condition(self._lock)
        self._closing = False
        self._db = sqlite3.connect(self._folder / "council.sqlite3", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT);
            DELETE FROM prefs WHERE key IN ('claude_route', 'claude_model', 'model_catalog_v1');
            CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, title TEXT, project TEXT, updated REAL);
            -- Older Council releases insert into all columns by position, including digest.
            CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, chat TEXT, created REAL, prompt TEXT,
                attached TEXT, phase TEXT, round INTEGER, seats TEXT, message TEXT, answer TEXT,
                files TEXT, digest TEXT, route TEXT, project TEXT);
            UPDATE turns SET phase='Stopped', message='Council closed before the discussion finished.'
            WHERE phase IN ('Starting','Proposing','Synthesizing','Drafting','Voting');
        """)
        self._db.commit()
        self._settings = dict(DEFAULTS)
        self._catalog_lock = threading.Lock()
        self._catalog = {}
        self._unavailable = None
        for row in self._db.execute("SELECT * FROM prefs"):
            if row["key"] in DEFAULTS:
                self._settings[row["key"]] = json.loads(row["value"])
            elif row["key"] == "model_catalog_v2":
                self._catalog = json.loads(row["value"])
        self._status = dict.fromkeys(MEMBERS, "Checking")
        self._usage = {member: [] for member in MEMBERS}
        self._checked_at = None
        self._refresh_event = threading.Event()
        self._checking = False
        self._active = None
        self._group = None
        self._rev = 1
        self._window = None
        self._project = ""
        self._attached = []
        self._pending_chat = ""

    def _touch(self):
        self._rev += 1
        self._changes.notify_all()

    def wait_for_change(self, revision):
        with self._changes:
            self._changes.wait_for(lambda: self._rev != revision or self._closing)
            return None if self._closing else self._rev

    def _shutdown(self):
        with self._changes:
            self._closing = True
            self._refresh_event.set()
            self._changes.notify_all()
        self.stop()

    def _idle(self):
        if self._active:
            raise SessionError("One discussion is already in progress.")

    def state(self, chat="", revision=-1):
        with self._lock:
            if revision == self._rev:
                return None
            chats = [
                dict(row)
                for row in self._db.execute("SELECT id, title FROM chats ORDER BY updated DESC")
            ]
            turns = []
            for row in self._db.execute(
                """
                SELECT id, prompt, attached, phase, round, seats, message, answer, files, route
                FROM turns WHERE chat=? ORDER BY created
            """,
                (chat,),
            ):
                item = dict(row)
                for key in ("attached", "seats", "files"):
                    item[key] = json.loads(item[key])
                item["files"] = [
                    {"path": f["path"], "diff": f["diff"], "applied": f["applied"]}
                    for f in item["files"]
                ]
                turns.append(item)
            return {
                "rev": self._rev,
                "chats": chats,
                "turns": turns,
                "settings": dict(self._settings),
                **({"models": self._catalog} if revision < 0 else {}),
                "status": dict(self._status),
                "usage": dict(self._usage),
                "checked_at": self._checked_at,
                "checking": self._checking,
                "active": self._active,
                "project": self._project,
                "attached": [Path(p).name for p in self._attached],
            }

    def refresh(self):
        self._refresh_event.set()

    def _monitor_accounts(self):
        while True:
            self._refresh_event.clear()
            with self._lock:
                if self._closing:
                    return
                settings = self._settings.copy()
                self._checking = True
                self._touch()
            with ThreadPoolExecutor(max_workers=len(MODEL_FIELDS)) as pool:
                readings = {
                    member: pool.submit(read_account, member, settings[key])
                    for member, (key, _) in MODEL_FIELDS.items()
                }
            with self._lock:
                for member, reading in readings.items():
                    status, windows = reading.result()
                    self._status[member] = status
                    key, _ = MODEL_FIELDS[member]
                    if self._settings[key] == settings[key]:
                        self._usage[member] = windows
                self._checked_at = time.time()
                self._checking = False
                self._touch()
            self._refresh_event.wait(300)

    def _start_monitor(self):
        threading.Thread(target=self._monitor_accounts, daemon=True).start()

    def model_options(self, refresh=False):
        with self._catalog_lock:
            if refresh or self._unavailable is None:
                fresh = discover()
                with self._lock, self._db:
                    self._catalog = {**self._catalog, **fresh}
                    self._unavailable = [key for key in MEMBERS if key not in fresh]
                    self._db.execute(
                        "INSERT OR REPLACE INTO prefs VALUES(?,?)",
                        ("model_catalog_v2", json.dumps(self._catalog)),
                    )
            return {"models": self._catalog, "unavailable": self._unavailable}

    def configure(self, selections):
        with self._lock:
            self._idle()
            if (
                isinstance(selections, dict)
                and selections.keys() == DEFAULTS.keys() - SUMMARY_DEFAULTS.keys()
            ):
                selections = {**{k: self._settings[k] for k in SUMMARY_DEFAULTS}, **selections}
            if not isinstance(selections, dict) or selections.keys() != DEFAULTS.keys():
                raise SessionError("Choose a model and thinking level for each member.")
            settings = dict(selections)
            rounds = settings["rounds"]
            if type(rounds) is not int or not 1 <= rounds <= 99:
                raise SessionError("Choose a voting round limit from 1 to 99.")
            provider = settings["summary_provider"]
            if provider not in MEMBERS:
                raise SessionError("Choose a summarizer from the three providers.")
            for member, (key, effort_key) in [
                *MODEL_FIELDS.items(),
                (provider, ("summary_model", "summary_effort")),
            ]:
                model = settings[key]
                if (
                    not isinstance(model, str)
                    or len(model) > 160
                    or (model and not model.isprintable())
                    or model.strip().startswith("-")
                ):
                    raise SessionError("Enter a valid model ID.")
                settings[key] = model.strip()
                model = settings[key]
                if member == "antigravity":
                    if not model.startswith("gemini") or (
                        effort_key and settings[effort_key] != ""
                    ):
                        raise SessionError(
                            "Choose a Gemini model and its thinking variant for Antigravity."
                        )
                    continue
                effort = settings[effort_key]
                known = next((m for m in self._catalog.get(member, []) if m["id"] == model), None)
                allowed = (
                    known["levels"]
                    if known
                    else ("", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
                )
                if not isinstance(effort, str) or effort not in allowed:
                    raise SessionError(
                        f"Choose a supported thinking level for {model or 'the default model'}."
                    )
            with self._db:
                self._db.executemany(
                    "INSERT OR REPLACE INTO prefs VALUES(?,?)",
                    [(k, json.dumps(v)) for k, v in settings.items()],
                )
            for member, (key, _) in MODEL_FIELDS.items():
                if settings[key] != self._settings[key]:
                    self._usage[member] = []
                    self.refresh()
            self._settings = settings
            self._touch()

    def login(self, member):
        if member not in MEMBERS:
            raise SessionError("Unknown member.")
        exe = executable(member)
        if not exe:
            webbrowser.open(GUIDES[member])
            return
        args = {"codex": ["login"], "claude": ["auth", "login"], "antigravity": []}[member]
        proc = subprocess.Popen(
            [exe, *args],
            cwd=self._folder,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            env=cli_environment(exe),
        )

        def finish():
            proc.wait()
            self.refresh()

        threading.Thread(target=finish, daemon=True).start()

    def select_chat(self, chat):
        with self._lock:
            if chat != self._pending_chat:
                row = self._db.execute("SELECT project FROM chats WHERE id=?", (chat,)).fetchone()
                self._project = row["project"] if row else ""
                if row and not self._project:
                    # Older chats may have the folder in a user message from before
                    # pasted paths were supported. Ignore paths in assistant replies.
                    for turn in self._db.execute(
                        "SELECT prompt FROM turns WHERE chat=? ORDER BY created DESC LIMIT 40",
                        (chat,),
                    ):
                        self._project = project_from_message(
                            parse_prompt(turn["prompt"])[1], standalone=True
                        )
                        if self._project:
                            break
                self._attached = []
                self._pending_chat = chat
                self._touch()

    def choose_project(self):
        with self._lock:
            self._idle()
            origin = self._pending_chat
        picked = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if picked:
            with self._lock:
                self._idle()
                if origin != self._pending_chat:
                    return
                self._project = str(Path(picked[0]).resolve())
                self._attached = []
                if origin:
                    with self._db:
                        self._db.execute(
                            "UPDATE chats SET project=? WHERE id=?", (self._project, origin)
                        )
                self._touch()

    def attach(self):
        with self._lock:
            self._idle()
            origin = self._pending_chat
            project = self._project
        picked = self._window.create_file_dialog(
            webview.FileDialog.OPEN, directory=project, allow_multiple=True
        )
        if picked:
            with self._lock:
                self._idle()
                if origin != self._pending_chat or project != self._project:
                    return
                paths = list(dict.fromkeys([*self._attached, *map(str, picked)]))
                try:
                    snapshot(paths, project)
                except ValueError as exc:
                    raise SessionError("Select files inside the chosen project.") from exc
                self._attached = paths
                self._touch()

    def remove_attachment(self, index):
        with self._lock:
            if 0 <= index < len(self._attached):
                self._attached.pop(index)
                self._touch()

    def submit(self, chat, prompt):
        with self._lock:
            self._idle()
            prompt = prompt.strip()
            if not prompt or len(prompt) > 24_000:
                raise SessionError("Enter a prompt of up to 24,000 characters.")
            voting, request = parse_prompt(prompt)
            if not request:
                raise SessionError("Write your request after /goal.")
            if self._pending_chat != chat:
                raise SessionError("Select this discussion again.")
            settings = dict(self._settings)
            for member in MEMBERS:
                if self._status[member] in ("Missing", "Sign in", "Checking"):
                    raise SessionError(
                        f"{NAMES[member]} needs a connection check. Open Connections."
                    )
            project = project_from_message(request) or self._project
            try:
                attachments = snapshot(self._attached, project)
            except ValueError as exc:
                raise SessionError(
                    "The attachments are outside the new project. Remove them or keep their original project open."
                ) from exc
            tid = uuid.uuid4().hex
            created = time.time()
            with self._db:
                if not chat:
                    chat = uuid.uuid4().hex
                    self._db.execute(
                        "INSERT INTO chats VALUES(?,?,?,?)", (chat, request[:65], project, created)
                    )
                else:
                    self._db.execute(
                        "UPDATE chats SET project=?,updated=? WHERE id=?", (project, created, chat)
                    )
                history = [
                    {"prompt": parse_prompt(r["prompt"])[1], "answer": r["answer"]}
                    for r in self._db.execute(
                        "SELECT prompt,answer FROM turns WHERE chat=? AND phase IN ('Agreed','Synthesized') ORDER BY created DESC LIMIT 8",
                        (chat,),
                    )
                ]
                self._db.execute(
                    """INSERT INTO turns(id, chat, created, prompt, attached, phase, round, seats,
                                         message, answer, files, route, project)
                       VALUES(?,?,?,?,?,'Starting',0,?,'','','[]','direct',?)""",
                    (
                        tid,
                        chat,
                        created,
                        prompt,
                        json.dumps([a["path"] for a in attachments]),
                        json.dumps(dict.fromkeys(MEMBERS, "Waiting")),
                        project,
                    ),
                )
            context = {
                "request": request,
                "previous_turns": history[::-1],
                "files": [{"path": a["path"], "content": a["content"]} for a in attachments],
            }
            self._group = ProcessGroup()
            self._active = {"chat": chat, "turn": tid}
            self._pending_chat = chat
            self._project = project
            self._attached = []
            self._touch()
            threading.Thread(
                target=self._worker,
                args=(tid, self._group, settings, context, project, attachments, voting),
                daemon=True,
            ).start()
            return chat

    def _worker(self, tid, group, settings, context, project, attachments, voting):
        positions = dict.fromkeys(MEMBERS, "Waiting")

        def report(phase, round_no, seats):
            with self._lock, self._db:
                group.check()
                positions.update(seats)
                self._db.execute(
                    "UPDATE turns SET phase=coalesce(?,phase),round=coalesce(?,round),seats=? WHERE id=?",
                    (phase, round_no, json.dumps(positions), tid),
                )
                self._touch()

        try:
            team = Providers(group, settings)
            workspace = Project(project, group.check) if project else None
            if workspace:
                context["project"] = workspace.overview(context["request"])
            result = discuss(
                team,
                context,
                bool(project),
                settings["rounds"],
                report,
                workspace,
                summarizer=None if voting else settings["summary_provider"],
            )
            with self._lock, self._db:
                group.check()
                if result:
                    originals = [*(workspace.originals.values() if workspace else ()), *attachments]
                    changes = prepare_changes(originals, result["files"])
                    if not voting:
                        positions[settings["summary_provider"]] = "Summarized"
                    self._db.execute(
                        "UPDATE turns SET phase=?, seats=?, answer=?, files=? WHERE id=?",
                        (
                            "Agreed" if voting else "Synthesized",
                            json.dumps(positions),
                            result["answer"],
                            json.dumps(changes),
                            tid,
                        ),
                    )
                else:
                    self._db.execute(
                        "UPDATE turns SET phase='No consensus',message=? WHERE id=?",
                        (
                            "The members still disagreed at the round limit. Clarify your prompt or increase the limit in Council settings.",
                            tid,
                        ),
                    )
        except Exception as exc:
            phase = "Stopped" if isinstance(exc, Cancelled) else "Interrupted"
            msg = (
                str(exc)
                if isinstance(exc, SessionError)
                else "Council encountered a local or connection error. Retry the discussion."
            )
            with self._lock, self._db:
                self._db.execute("UPDATE turns SET phase=?,message=? WHERE id=?", (phase, msg, tid))
        finally:
            with self._lock:
                self._active = None
                self._group = None
                self._touch()
                self.refresh()

    def stop(self):
        with self._lock:
            group = self._group
            if group:
                group.event.set()
        if group:
            group.stop()

    def apply_file(self, turn, index):
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT files,project FROM turns WHERE id=? AND phase IN ('Agreed','Synthesized')",
                (turn,),
            ).fetchone()
            if not row:
                raise SessionError("A completed answer is required to apply a file.")
            changes = json.loads(row["files"])
            if not isinstance(index, int) or not 0 <= index < len(changes):
                raise SessionError("Unknown file.")
            if not changes[index]["applied"]:
                apply_change(row["project"], changes[index])
                changes[index]["applied"] = True
                self._db.execute("UPDATE turns SET files=? WHERE id=?", (json.dumps(changes), turn))
                self._touch()

    def copy_text(self, text):
        import System
        from System.Windows.Forms import Clipboard

        failure = []

        def copy():
            try:
                Clipboard.SetText(text)
            except Exception:
                failure.append(True)

        thread = System.Threading.Thread(System.Threading.ThreadStart(copy))
        thread.SetApartmentState(System.Threading.ApartmentState.STA)
        thread.Start()
        thread.Join()
        if failure:
            raise SessionError("The clipboard is busy. Try again.")


def window_html(root):
    ui = root / "council" / "ui"
    html = (ui / "index.html").read_text(encoding="utf-8")
    icon = base64.b64encode((root / "assets" / "council.ico").read_bytes()).decode("ascii")
    html = html.replace("__APP_ICON__", "data:image/x-icon;base64," + icon)
    for marker, filename in [
        ("APP_STYLE", "style.css"),
        ("MARKDOWN", "vendor/markdown-it.min.js"),
        ("MODEL_SETTINGS", "settings.js"),
        ("APP_SCRIPT", "ui.js"),
    ]:
        html = html.replace(f"/*{marker}*/", (ui / filename).read_text(encoding="utf-8"))
    return html


def main():
    kernel = ctypes.windll.kernel32
    kernel.CreateMutexW.restype = ctypes.c_void_p
    mutex = kernel.CreateMutexW(None, False, "Local\\CouncilDesktopApp.v1")
    if kernel.GetLastError() == 183:
        existing = ctypes.windll.user32.FindWindowW(None, "Council")
        if existing:
            ctypes.windll.user32.ShowWindow(existing, 9)
            ctypes.windll.user32.SetForegroundWindow(existing)
        return
    api = Council()
    root = Path(__file__).resolve().parents[1]
    webview.settings["ALLOW_FILE_URLS"] = False
    minimized = "--minimized" in sys.argv
    w = webview.create_window(
        "Council",
        html=window_html(root),
        js_api=api,
        width=1180,
        height=800,
        minimized=minimized,
        min_size=(760, 590),
        background_color="#1c1e23",
        text_select=True,
    )
    api._window = w

    def configure_frame():
        from webview.platforms.winforms import DwmSetWindowAttribute

        # Council doesn't consume move coordinates. Keep the framework's managed
        # and Python callbacks off the path Windows uses for each drag update.
        form = w.native
        form.Move -= form.on_move
        # Windows 11 accepts caption colors in COLORREF (0x00BBGGRR) format.
        hwnd = form.Handle.ToInt64()
        DwmSetWindowAttribute(hwnd, 20, 1)  # DWMWA_USE_IMMERSIVE_DARK_MODE
        DwmSetWindowAttribute(hwnd, 35, 0x001F1A18)  # DWMWA_CAPTION_COLOR
        DwmSetWindowAttribute(hwnd, 36, 0x00E9E7E6)  # DWMWA_TEXT_COLOR

    w.events.before_show += configure_frame
    w.events.closing += api._shutdown
    webview.start(
        api._start_monitor,
        gui="edgechromium",
        private_mode=False,
        storage_path=str(DATA / "webview"),
        icon=str(root / "assets" / "council.ico"),
    )
    kernel.CloseHandle(ctypes.c_void_p(mutex))
