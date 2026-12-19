"""Parse, filter, summarize and render binary-safe Git patches."""

import os
import re

_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MODE = re.compile(r"[0-7]{6}")
_TOKEN = re.compile(r"[0-9a-f]{64}")
_SIMPLE = {
    ord("a"): 7,
    ord("b"): 8,
    ord("f"): 12,
    ord("n"): 10,
    ord("r"): 13,
    ord("t"): 9,
    ord("v"): 11,
    ord("\\"): 92,
    ord('"'): 34,
}


class _Change:
    def __init__(self, **fields):
        self.__dict__.update(fields)


def _lines(patch):
    result = []
    pos = 0
    while pos < len(patch):
        end = patch.find(b"\n", pos)
        if end < 0:
            result.append((pos, len(patch), patch[pos:]))
            break
        result.append((pos, end + 1, patch[pos:end]))
        pos = end + 1
    return result


def _read_quoted(data, start=0):
    if start >= len(data) or data[start] != 34:
        raise ValueError("Invalid quoted path")
    out = bytearray()
    i = start + 1
    while i < len(data):
        char = data[i]
        if char == 34:
            return bytes(out), i + 1
        if char != 92:
            out.append(char)
            i += 1
            continue
        i += 1
        if i >= len(data):
            raise ValueError("Invalid quoted path")
        escaped = data[i]
        if 48 <= escaped <= 55:
            end = i
            while end < len(data) and end < i + 3 and 48 <= data[end] <= 55:
                end += 1
            value = int(data[i:end], 8)
            if value > 255:
                raise ValueError("Invalid quoted path")
            out.append(value)
            i = end
        elif escaped in _SIMPLE:
            out.append(_SIMPLE[escaped])
            i += 1
        else:
            raise ValueError("Invalid quoted path")
    raise ValueError("Invalid quoted path")


def _decode_path(raw):
    if raw.startswith(b'"'):
        value, end = _read_quoted(raw, 0)
        if end != len(raw):
            raise ValueError("Invalid quoted path")
        raw = value
    return os.fsdecode(raw)


def _diff_path(raw, prefix):
    token = raw
    if token.startswith(b'"'):
        token, end = _read_quoted(token, 0)
        if raw[end:] not in (b"", b"\t"):
            raise ValueError("Invalid diff path")
    elif token.endswith(b"\t"):
        token = token[:-1]
    if token == b"/dev/null":
        return None
    if prefix and token.startswith(prefix):
        token = token[len(prefix):]
    return os.fsdecode(token)


def _header_paths(rest, old_dash, new_dash):
    if rest.startswith(b'"'):
        try:
            old, end = _read_quoted(rest, 0)
            if end >= len(rest) or rest[end:end + 1] != b" ":
                raise ValueError("Invalid diff header")
            tail = rest[end + 1:]
            if tail.startswith(b'"'):
                new, used = _read_quoted(tail, 0)
                if used != len(tail):
                    raise ValueError("Invalid diff header")
            else:
                new = tail
            if old.startswith(b"a/"):
                old = old[2:]
            if new.startswith(b"b/"):
                new = new[2:]
            return os.fsdecode(old), os.fsdecode(new)
        except ValueError:
            pass
    if rest.startswith(b"a/"):
        length = (len(rest) - 5) / 2
        if length >= 0 and length == int(length):
            size = int(length)
            path = rest[2:2 + size]
            if (
                rest[2 + size:2 + size + 3] == b" b/"
                and rest[2 + size + 3:] == path
            ):
                value = os.fsdecode(path)
                return value, value
    if old_dash is not None or new_dash is not None:
        value = new_dash if new_dash is not None else old_dash
        return value, value
    raise ValueError("Cannot parse diff header paths")


def _mode(raw):
    token = raw.strip().decode("ascii", "replace")
    return token if _MODE.fullmatch(token) else None


def parse(patch):
    """Parse a Git binary patch into file records with byte slices and hunks."""
    if not isinstance(patch, bytes):
        raise ValueError("patch must be bytes")
    lines = _lines(patch)
    starts = [
        index
        for index, (_, _, content) in enumerate(lines)
        if content.startswith(b"diff --git ")
    ]
    changes = []
    for position, start in enumerate(starts):
        stop = starts[position + 1] if position + 1 < len(starts) else len(lines)
        section_start = lines[start][0]
        section_end = lines[stop][0] if stop < len(lines) else len(patch)
        rest = lines[start][2][len(b"diff --git "):]
        header = []
        first_hunk = None
        binary = False
        for index in range(start + 1, stop):
            content = lines[index][2]
            if content.startswith(b"@@"):
                first_hunk = index
                break
            if content == b"GIT binary patch" or content.startswith(b"Binary files "):
                binary = True
                break
            header.append(content)

        old_mode = new_mode = index_mode = None
        added = deleted = False
        rename_from = rename_to = copy_from = copy_to = None
        old_dash = new_dash = None
        for content in header:
            if content.startswith(b"new file mode "):
                added = True
                new_mode = _mode(content[14:])
            elif content.startswith(b"deleted file mode "):
                deleted = True
                old_mode = _mode(content[18:])
            elif content.startswith(b"old mode "):
                old_mode = _mode(content[9:])
            elif content.startswith(b"new mode "):
                new_mode = _mode(content[9:])
            elif content.startswith(b"rename from "):
                rename_from = _decode_path(content[12:])
            elif content.startswith(b"rename to "):
                rename_to = _decode_path(content[10:])
            elif content.startswith(b"copy from "):
                copy_from = _decode_path(content[10:])
            elif content.startswith(b"copy to "):
                copy_to = _decode_path(content[8:])
            elif content.startswith(b"index "):
                parts = content.split()
                if parts and _MODE.fullmatch(parts[-1].decode("ascii", "replace")):
                    index_mode = parts[-1].decode("ascii")
            elif content.startswith(b"--- "):
                old_dash = _diff_path(content[4:], b"a/")
            elif content.startswith(b"+++ "):
                new_dash = _diff_path(content[4:], b"b/")

        if index_mode is not None:
            old_mode = old_mode or index_mode
            new_mode = new_mode or index_mode
        if added:
            old_mode = None
        elif deleted:
            new_mode = None

        if rename_from is not None or rename_to is not None:
            if rename_from is None or rename_to is None:
                raise ValueError("Invalid rename header")
            old_path, new_path = rename_from, rename_to
            status = "renamed"
        elif copy_from is not None or copy_to is not None:
            if copy_from is None or copy_to is None:
                raise ValueError("Invalid copy header")
            old_path, new_path = copy_from, copy_to
            status = "copied"
        else:
            old_path, new_path = _header_paths(rest, old_dash, new_dash)
            if added or old_dash is None and new_dash is not None:
                status = "added"
                old_path = None
                new_path = new_path or old_path
            elif deleted or new_dash is None and old_dash is not None:
                status = "deleted"
                new_path = None
            elif (
                old_mode
                and new_mode
                and old_mode[:3] != new_mode[:3]
            ):
                status = "typechange"
            else:
                status = "modified"

        if status == "added":
            path = new_path
            old_path = None
        elif status == "deleted":
            path = old_path
            new_path = None
            old_path = None
        elif status in ("renamed", "copied"):
            path = new_path
        else:
            path = new_path if new_path is not None else old_path
            old_path = None
        if path is None:
            raise ValueError("Diff is missing a file path")

        hunks = []
        additions = deletions = 0
        if first_hunk is not None and not binary:
            hunk_lines = []
            for index in range(first_hunk, stop):
                content = lines[index][2]
                if content.startswith(b"diff --git "):
                    break
                if content.startswith(b"@@") and _HUNK.match(content):
                    hunk_lines.append(index)
            for number, index in enumerate(hunk_lines):
                next_index = (
                    hunk_lines[number + 1] if number + 1 < len(hunk_lines) else stop
                )
                hunk_add = hunk_del = 0
                for body in range(index + 1, next_index):
                    content = lines[body][2]
                    if content.startswith(b"+"):
                        hunk_add += 1
                    elif content.startswith(b"-"):
                        hunk_del += 1
                end_offset = (
                    lines[next_index][0] if next_index < len(lines) else len(patch)
                )
                hunks.append(
                    {
                        "index": number,
                        "start": lines[index][0],
                        "end": end_offset,
                        "header": lines[index][2].decode("utf-8", "replace"),
                        "additions": hunk_add,
                        "deletions": hunk_del,
                    }
                )
                additions += hunk_add
                deletions += hunk_del
        changes.append(
            _Change(
                path=path,
                old_path=old_path,
                status=status,
                binary=binary,
                old_mode=old_mode,
                new_mode=new_mode,
                additions=additions,
                deletions=deletions,
                start=section_start,
                end=section_end,
                hunks=hunks,
            )
        )
    return changes


def check_files(files):
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list of exact paths")
    for item in files:
        if not isinstance(item, str) or not item or "\x00" in item:
            raise ValueError("files must contain valid exact paths")
    return list(files)


def check_hunks(hunks):
    if not isinstance(hunks, list) or not hunks:
        raise ValueError("hunks must be a non-empty list of selectors")
    result = []
    for item in hunks:
        if not isinstance(item, dict) or set(item) != {"path", "index"}:
            raise ValueError("Each hunk selector requires path and index")
        path, index = item["path"], item["index"]
        if not isinstance(path, str) or not path or "\x00" in path:
            raise ValueError("Invalid hunk selector path")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError("Invalid hunk index")
        result.append((path, index))
    return result


def select(changes, files=None):
    if files is None:
        return list(changes)
    wanted = set(check_files(files))
    return [
        change
        for change in changes
        if change.path in wanted or change.old_path in wanted
    ]


def details(changes, files=None):
    result = []
    for change in select(changes, files):
        result.append(
            {
                "path": change.path,
                "old_path": change.old_path,
                "status": change.status,
                "binary": change.binary,
                "old_mode": change.old_mode,
                "new_mode": change.new_mode,
                "additions": change.additions,
                "deletions": change.deletions,
                "hunks": [
                    {
                        "index": hunk["index"],
                        "header": hunk["header"],
                        "additions": hunk["additions"],
                        "deletions": hunk["deletions"],
                    }
                    for hunk in change.hunks
                ],
            }
        )
    return result


def _special(path):
    return any(
        ord(char) < 33 or ord(char) >= 127 or char in '"\\'
        for char in path
    )


def _executable(mode):
    if not mode:
        return False
    try:
        return bool(int(mode, 8) & 0o111)
    except ValueError:
        return False


def risks(changes, files=None):
    result = []

    def add(change, kind):
        result.append({"path": change.path, "kind": kind})

    for change in select(changes, files):
        name = change.path.rsplit("/", 1)[-1].lower()
        if name in {"package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
                    "pyproject.toml", "pipfile", "poetry.lock", "uv.lock", "cargo.toml",
                    "cargo.lock", "go.mod", "go.sum", "pom.xml", "gemfile"} or name.startswith("requirements"):
            add(change, "dependency")
        if name.endswith((".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf")) or name.startswith(".env"):
            add(change, "config")
        if change.binary:
            add(change, "binary")
        if _special(change.path):
            add(change, "special-path")
        old_type = change.old_mode[:3] if change.old_mode else None
        new_type = change.new_mode[:3] if change.new_mode else None
        if old_type == "120" or new_type == "120":
            add(change, "symlink")
        if old_type == "160" or new_type == "160":
            add(change, "submodule")
        if change.status == "typechange" or (
            old_type and new_type and old_type != new_type
        ):
            add(change, "typechange")
        if _executable(change.new_mode) or _executable(change.old_mode):
            add(change, "executable")
    return result


def summary(changes, files=None):
    chosen = select(changes, files)
    return {
        "file_count": len(chosen),
        "additions": sum(change.additions for change in chosen),
        "deletions": sum(change.deletions for change in chosen),
        "binary_files": sum(1 for change in chosen if change.binary),
        "risks": risks(chosen),
    }


def render(patch, files=None, hunks=None):
    """Render all or exact-path/hunk-selected sections of a Git patch."""
    if not isinstance(patch, bytes):
        raise ValueError("patch must be bytes")
    if files is None and hunks is None:
        return patch
    changes = select(parse(patch), files)
    if hunks is None:
        return b"".join(patch[change.start:change.end] for change in changes)

    selectors = check_hunks(hunks)
    wanted = {}
    for path, index in selectors:
        matches = [
            change
            for change in changes
            if change.path == path or change.old_path == path
        ]
        if not matches:
            raise ValueError("Hunk selector references an unknown or excluded file")
        for change in matches:
            if index >= len(change.hunks):
                raise ValueError("Hunk selector index is out of range")
            wanted.setdefault(id(change), set()).add(index)
    output = []
    for change in changes:
        indices = wanted.get(id(change))
        if not indices:
            continue
        if not change.hunks:
            raise ValueError("Hunk selector references a binary or empty file")
        output.append(patch[change.start:change.hunks[0]["start"]])
        for hunk in change.hunks:
            if hunk["index"] in indices:
                output.append(patch[hunk["start"]:hunk["end"]])
    return b"".join(output)
