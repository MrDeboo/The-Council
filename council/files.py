import difflib
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path, PureWindowsPath

from .providers import SessionError


def safe_relative(name):
    if not isinstance(name, str) or not name or len(name) > 240:
        return False
    path = PureWindowsPath(name)
    return (
        not path.drive
        and not path.root
        and "\\" not in name
        and all(
            part not in ("", ".", "..")
            and not part.endswith((" ", "."))
            and not re.search(r'[<>:"|?*\x00-\x1f]', part)
            and not re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", part, re.I)
            for part in name.split("/")
        )
    )


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()


def destination(root, rel):
    if not safe_relative(rel):
        raise SessionError("The proposed file name is invalid.")
    base = Path(root).resolve(strict=True)
    path = base
    for part in rel.split("/"):
        path = path / part
        if (
            os.path.lexists(path)
            and path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise SessionError(
                "Choose a regular project file. This path contains a link or junction."
            )
    if not path.resolve().is_relative_to(base):
        raise SessionError("The file is outside this project.")
    return path


def snapshot(paths, project):
    items = []
    size = 0
    for path in map(Path, paths):
        name = path.relative_to(project).as_posix() if project else path.name
        if project:
            destination(project, name)
        if path.stat().st_size > 100_000:
            raise SessionError(
                f"{path.name} is too large. Attach up to 100 KB of UTF-8 text in total."
            )
        raw = path.read_bytes()
        size += len(raw)
        if size > 100_000 or b"\0" in raw or len(items) >= 12:
            raise SessionError("Attach up to 12 UTF-8 text files, totaling 100 KB.")
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeError as exc:
            raise SessionError(f"{path.name} is not a UTF-8 text file.") from exc
        items.append(
            {
                "path": name,
                "content": content,
                "hash": fingerprint(raw),
                "bom": raw.startswith(b"\xef\xbb\xbf"),
            }
        )
    return items


def prepare_changes(attachments, proposals):
    originals = {item["path"].casefold(): item for item in attachments}
    changes = []
    for proposal in proposals:
        before = originals.get(proposal["path"].casefold())
        content = proposal["content"]
        # Keep an approved string byte-for-byte apart from restoring the source's UTF-8 BOM.
        previous = before["content"] if before else ""
        if before and previous == content:
            continue
        changes.append(
            {
                **proposal,
                "expected": before["hash"] if before else None,
                "bom": before["bom"] if before else False,
                "applied": False,
                "diff": "".join(
                    difflib.unified_diff(
                        previous.splitlines(keepends=True),
                        content.splitlines(keepends=True),
                        fromfile="a/" + proposal["path"] if before else "/dev/null",
                        tofile="b/" + proposal["path"],
                    )
                ),
            }
        )
    return changes


def apply_change(project, change):
    path = destination(project, change["path"])
    raw = (b"\xef\xbb\xbf" if change["bom"] else b"") + change["content"].encode()
    expected = change["expected"]
    if path.exists():
        if not path.is_file():
            raise SessionError("A folder already uses this file name.")
        actual = fingerprint(path.read_bytes())
        if actual == fingerprint(raw):
            return
        if actual != expected:
            raise SessionError(
                "The file has changed or already exists. Attach its current version and ask again."
            )
    elif expected:
        raise SessionError(
            "The original file is missing. Attach the current version and ask again."
        )
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".council-", delete=False) as stream:
        stage = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            stage.unlink(missing_ok=True)
            raise
    try:
        if expected:
            if fingerprint(path.read_bytes()) != expected:
                raise SessionError("The file changed during review. Attach it again.")
            os.replace(stage, path)
        else:
            os.rename(stage, path)  # Windows refuses to replace an existing destination.
    finally:
        stage.unlink(missing_ok=True)
