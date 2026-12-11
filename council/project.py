"""Resolve user-named projects and provide a shared, read-only view for a discussion."""

import ctypes
import json
import os
import re
import stat
import threading
from pathlib import Path

from .files import destination, fingerprint, safe_relative
from .providers import SessionError

PATH_START = r"(?:[A-Za-z]:[\\/]|(?:~[\\/])?Documents[\\/])"
QUOTE = "\"'`"
NAMED_PATH = re.compile(
    rf"""\b(?:in|under|inside|at|from|open|review|inspect|check)\s+(?:the\s+(?:folder|project)\s+)?(["'`]?)(?={PATH_START})""",
    re.I,
)
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".next",
    ".cache",
    ".idea",
    ".vs",
    "bin",
    "obj",
    "dist",
    "build",
    "target",
    "coverage",
}
PRIVATE = {
    ".env",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials.json",
    "secrets.json",
    "id_rsa",
    "id_ed25519",
    ".ssh",
    ".aws",
    ".gnupg",
}
BINARY = {
    ".exe",
    ".dll",
    ".zip",
    ".gz",
    ".7z",
    ".png",
    ".jpg",
    ".jpeg",
    ".pdf",
    ".ico",
    ".bin",
    ".pyc",
    ".pdb",
    ".so",
    ".wasm",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".mp4",
    ".rbxl",
}
MAX_FILE_BYTES = 4_000_000
READ_CHARS = 9_000


def documents_path():
    buffer = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer) == 0:
        return Path(buffer.value)
    return Path.home() / "Documents"


def project_from_message(text, *, standalone=False):
    """Only the user's own text can name a project. Never infer roots from model output."""
    clean = text.strip()
    if "\n" in clean:
        if standalone or "```" in clean or not project_request(clean):
            return ""
        paths = {project_from_message(line, standalone=True) for line in clean.splitlines()}
        paths.discard("")
        return paths.pop() if len(paths) == 1 else ""
    quoted = clean[:1] in QUOTE and len(clean) > 1 and clean[-1] == clean[0]
    if quoted:
        clean = clean[1:-1].strip()
    bare = re.match(PATH_START, clean, re.I)
    if not bare:
        if standalone or len(clean) > 2000 or not project_request(clean):
            return ""
        match = NAMED_PATH.search(clean)
        if not match:
            return ""
        clean = clean[match.end() :]
        if quote := match[1]:
            clean = clean.partition(quote)[0]
            quoted = True
    tail = clean.strip()
    candidates = [tail]
    if not standalone and not quoted and len(tail) < 2000:
        candidates += [tail[: m.start()] for m in reversed(list(re.finditer(r"\s+", tail)))]
    for value in candidates:
        value = value.rstrip(".,;!?")
        if not value or ".." in re.split(r"[\\/]", value):
            continue
        relative = re.match(r"^(?:~[\\/])?Documents[\\/](.+)", value, re.I)
        path = documents_path() / relative[1] if relative else Path(value)
        try:
            if not path.is_absolute() or not path.is_dir():
                continue
            # A request can name a parent and then a specific folder beneath it.
            sub = re.search(r"""\bfolder\s+["'`]?([\w.-]+)""", tail[len(value) :], re.I)
            if sub and safe_relative(sub[1]) and (path / sub[1]).is_dir():
                path = path / sub[1]
            return str(path.resolve(strict=True))
        except OSError:
            continue
    if bare and not standalone:
        raise SessionError(
            "Council couldn't open that folder on this PC. Check the path or use Open folder. Use Attach for an individual file."
        )
    return ""


def project_request(text):
    if re.search(
        r"\b(?:don't|do not|never|without|avoid)\s+(?:read(?:ing)?|open(?:ing)?|inspect(?:ing)?|access(?:ing)?|shar(?:e|ing))\b",
        text,
        re.I,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:open|find|review|inspect|check|read|search|audit|scan|look|fix|list|analy[sz]e|implement|change|update)\b",
            text,
            re.I,
        )
    )


def shareable(name):
    lower = name.casefold()
    return (
        lower not in PRIVATE
        and not lower.startswith(".env.")
        and not lower.endswith((".pem", ".key", ".pfx", ".p12"))
        and not lower.startswith("id_rsa.")
    )


class Project:
    def __init__(self, root, check):
        self.root = Path(root)
        if not self.root.is_dir():
            raise SessionError(
                "The project folder is unavailable. Choose its current location with Open folder."
            )
        self.check = check
        self._lock = threading.Lock()
        self.originals = {}
        self._evidence = {}
        self._ranges = {}

    def resolve(self, name, directory=False):
        if directory and name in ("", "."):
            return self.root
        if not safe_relative(name) or not all(shareable(part) for part in name.split("/")):
            raise ValueError("Choose a regular project path from the listing.")
        if any(part.casefold() in SKIP_DIRS for part in name.split("/")):
            raise ValueError("Dependency and build folders are skipped.")
        return destination(self.root, name)

    def entries(self, folder):
        self.check()
        with os.scandir(folder) as listing:
            result = []
            for item in listing:
                if not shareable(item.name) or not safe_relative(item.name):
                    continue
                try:
                    info = item.stat(follow_symlinks=False)
                    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    directory = stat.S_ISDIR(info.st_mode)
                    if directory and item.name.casefold() in SKIP_DIRS:
                        continue
                    if not directory and (
                        not stat.S_ISREG(info.st_mode) or Path(item.name).suffix.lower() in BINARY
                    ):
                        continue
                    result.append((item.name, directory))
                except OSError:
                    continue
        return sorted(result, key=lambda item: (not item[1], item[0].casefold()))

    def listing(self, name, offset):
        folder = self.resolve(name, directory=True)
        entries = self.entries(folder)
        return {
            "directory": name or ".",
            "entries": [
                file + ("/" if directory else "")
                for file, directory in entries[offset : offset + 60]
            ],
            "next_offset": offset + 60 if len(entries) > offset + 60 else None,
        }

    def read(self, name, start, limit=READ_CHARS, column=1):
        path = self.resolve(name)
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("Choose a text file up to 4 MB.")
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES or b"\0" in raw:
            raise ValueError("Choose a UTF-8 text file up to 4 MB.")
        content = raw.decode("utf-8-sig")
        offset = 0
        for _ in range(start - 1):
            offset = content.find("\n", offset) + 1
            if not offset:
                raise ValueError("The requested line is past the end of the file.")
        next_break = content.find("\n", offset)
        if column - 1 > (len(content) if next_break < 0 else next_break) - offset:
            raise ValueError("The requested column is past the end of the line.")
        offset += column - 1
        end = min(len(content), offset + limit)
        if end < len(content):
            last_break = content.rfind("\n", offset, end)
            if last_break >= offset:
                end = last_break + 1
        digest = fingerprint(raw)
        old_hash, spans = self._ranges.setdefault(name.casefold(), (digest, []))
        if digest != old_hash:
            raise ValueError(
                "This file changed during inspection. Retry the discussion to read its new version."
            )
        spans.append((offset, end))
        covered = 0
        for first, last in sorted(spans):
            if first > covered:
                break
            covered = max(covered, last)
        if covered == len(content):
            self.originals.setdefault(
                name.casefold(),
                {
                    "path": name,
                    "content": content,
                    "hash": digest,
                    "bom": raw.startswith(b"\xef\xbb\xbf"),
                },
            )
        next_page = (
            None
            if end == len(content)
            else {
                "line": content.count("\n", 0, end) + 1,
                "column": end - content.rfind("\n", 0, end),
            }
        )
        return {
            "path": name,
            "line": start,
            "column": column,
            "text": content[offset:end],
            "next": next_page,
        }

    def search(self, query, scope):
        if not isinstance(query, str) or not (1 <= len(query.strip()) <= 160):
            raise ValueError("Search with a short literal string.")
        folder = self.resolve(scope, directory=True)
        queue = [folder]
        matches = []
        scanned = total = 0
        needle = query.casefold()
        for index, directory in enumerate(queue):
            self.check()
            if index >= 500:
                return {"query": query, "in": scope, "matches": matches, "limited": True}
            try:
                relative_dir = directory.relative_to(self.root).as_posix()
                entries = self.entries(self.resolve(relative_dir, directory=True))
            except (OSError, SessionError):
                continue
            for name, is_dir in entries:
                self.check()
                path = directory / name
                relative = path.relative_to(self.root).as_posix()
                if is_dir:
                    queue.append(path)
                    continue
                if len(matches) >= 18 or scanned >= 1500 or total >= 24_000_000:
                    return {"query": query, "in": scope, "matches": matches, "limited": True}
                scanned += 1
                if needle in name.casefold():
                    matches.append({"path": relative})
                try:
                    if path.stat().st_size > MAX_FILE_BYTES:
                        continue
                    # Recheck the project boundary before opening a search result.
                    with self.resolve(relative).open("rb") as stream:
                        raw = stream.read(MAX_FILE_BYTES + 1)
                    total += len(raw)
                    if b"\0" in raw or len(raw) > MAX_FILE_BYTES:
                        continue
                    for number, line in enumerate(raw.decode("utf-8-sig").splitlines(), 1):
                        at = line.casefold().find(needle)
                        if at >= 0:
                            matches.append(
                                {
                                    "path": relative,
                                    "line": number,
                                    "text": line[max(0, at - 80) : at + 180],
                                }
                            )
                            break
                except (OSError, UnicodeError, ValueError, SessionError):
                    continue
        return {"query": query, "in": scope, "matches": matches, "limited": False}

    def overview(self, request):
        root = self.listing(".", 0)
        result = {"folder": str(self.root), "listing": root}
        files = [name for name in root["entries"] if not name.endswith("/")]

        def priority(name):
            stem = Path(name).stem.casefold()
            if stem in request.casefold():
                return 0
            if stem in ("readme", "state", "issues", "todo", "overview"):
                return 1
            return 2

        excerpts = []
        for name in sorted(files, key=priority):
            if len(excerpts) >= 3:
                break
            if len(files) > 1 and priority(name) == 2:
                continue
            try:
                excerpts.append(self.read(name, 1, 1800))
            except (ValueError, OSError, SessionError):
                continue
        result["excerpts"] = excerpts
        return result

    def inspect(self, operations):
        results = []
        with self._lock:
            for op in operations[:3]:
                self.check()
                try:
                    if not isinstance(op, dict):
                        raise ValueError("Use a list, read, or search request.")
                    if "list" in op:
                        result = self.listing(op["list"], max(0, int(op.get("offset", 0))))
                    elif "read" in op:
                        result = self.read(
                            op["read"],
                            max(1, int(op.get("line", 1))),
                            READ_CHARS // min(len(operations), 3),
                            max(1, int(op.get("column", 1))),
                        )
                    elif "search" in op:
                        result = self.search(op["search"], op.get("in", "."))
                    else:
                        raise ValueError("Use a list, read, or search request.")
                except (OSError, ValueError, TypeError, SessionError) as exc:
                    self.check()
                    result = {"error": str(exc)}
                results.append(result)
                key = json.dumps(result, ensure_ascii=False, sort_keys=True)
                self._evidence.setdefault(key, result)
        return results

    def evidence(self):
        return list(self._evidence.values())

    def check_edits(self, proposals, attachments):
        known = set(self.originals) | {item["path"].casefold() for item in attachments}
        for item in proposals:
            name = item["path"]
            if name.casefold() not in known and destination(self.root, name).exists():
                raise ValueError(
                    f"{name} was not fully read. Omit that replacement and explain the missing source."
                )
