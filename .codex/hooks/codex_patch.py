"""Parser for the text of a Codex `apply_patch` call. Reads and writes no files.

Hooks use it to learn which files a patch touches and what an updated file will
contain. It follows the matching rules of Codex, so an error raised here means
"cannot tell", not "the patch is harmful". Error messages never quote patch
lines: they end up in hook logs.
"""
import os
from dataclasses import dataclass, field

BEGIN = "*** Begin Patch"
END = "*** End Patch"
END_OF_FILE = "*** End of File"
MOVE = "*** Move to: "
ENVIRONMENT = "*** Environment ID:"
HEADERS = {"*** Add File: ": "add", "*** Delete File: ": "delete", "*** Update File: ": "update"}

# Typographic characters that Codex treats as ASCII in its last matching pass.
ASCII_FOLD = str.maketrans({
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
    **dict.fromkeys("\u2018\u2019\u201a\u201b", "'"),
    **dict.fromkeys("\u201c\u201d\u201e\u201f", '"'),
    **dict.fromkeys("\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " "),
})
# From exact to loose; the first pass that finds the lines wins.
PASSES = (
    lambda line: line,
    str.rstrip,
    str.strip,
    lambda line: line.strip().translate(ASCII_FOLD),
)


class PatchError(ValueError):
    """The patch cannot be parsed, or its hunks do not fit the file."""


@dataclass
class Hunk:
    contexts: list[str] = field(default_factory=list)  # text of the `@@ ...` lines
    lines: list[tuple[str, str]] = field(default_factory=list)  # (" " | "-" | "+", text)
    at_end: bool = False


@dataclass
class Operation:
    kind: str  # "add" | "delete" | "update"
    path: str  # as written in the patch
    move_to: str | None = None
    content: str = ""  # "add" only
    hunks: list[Hunk] = field(default_factory=list)  # "update" only


def resolve(path: str, cwd: str) -> str:
    """Absolute, `..`-free form of a patch path."""
    return os.path.normpath(os.path.join(cwd, path))


def parse(command: object) -> list[Operation]:
    """File operations of a patch, in order. Accepts a heredoc-wrapped patch."""
    if not isinstance(command, str):
        raise PatchError("no patch text")
    # Not splitlines(): U+2028 and form feed are ordinary characters for Codex.
    lines = [line.removesuffix("\r") for line in command.split("\n")]
    markers = [line.strip() for line in lines]
    if BEGIN not in markers or END not in markers:
        raise PatchError("no Begin/End markers")
    index = markers.index(BEGIN) + 1
    # The last one: a context line " *** End Patch" looks the same once stripped.
    end = len(markers) - 1 - markers[::-1].index(END)
    if index < end and markers[index].startswith(ENVIRONMENT):
        index += 1  # its value is ignored: hooks judge the local files

    operations = []
    while index < end:
        header = markers[index]
        prefix = next((p for p in HEADERS if header.startswith(p)), None)
        if prefix is None:
            raise PatchError(f"line {index + 1}: expected a file operation")
        operation = Operation(HEADERS[prefix], header[len(prefix):].strip())
        index += 1
        if operation.kind == "add":
            added = []
            while index < end and lines[index].startswith("+"):
                added.append(lines[index][1:] + "\n")
                index += 1
            operation.content = "".join(added)
        elif operation.kind == "update":
            if index < end and markers[index].startswith(MOVE):
                operation.move_to = markers[index][len(MOVE):].strip()
                index += 1
            index = _read_hunks(lines, markers, index, end, operation.hunks)
        operations.append(operation)
    return operations


def _read_hunks(
    lines: list[str], markers: list[str], index: int, end: int, hunks: list[Hunk]
) -> int:
    """Fill `hunks` and return the index of the next file operation."""
    while index < end:
        line = lines[index]
        if line.startswith("***") and line.rstrip() != END_OF_FILE:
            break
        hunk = Hunk()
        while index < end and (lines[index].rstrip() == "@@" or lines[index].startswith("@@ ")):
            context = lines[index][3:]
            if context.strip():
                hunk.contexts.append(context)
            index += 1
        while index < end and not lines[index].startswith(("@@", "***")):
            line = lines[index] or " "  # an empty line is an empty context line
            if line[0] not in " -+":
                raise PatchError(f"line {index + 1}: unexpected line in a hunk")
            hunk.lines.append((line[0], line[1:]))
            index += 1
        if index < end and lines[index].rstrip() == END_OF_FILE:
            hunk.at_end = True
            index += 1
            while index < end and not markers[index]:
                index += 1
        if not hunk.lines:
            raise PatchError(f"line {index + 1}: empty hunk")
        hunks.append(hunk)
    return index


def _seek(lines: list[str], wanted: list[str], start: int) -> int | None:
    for normalize in PASSES:
        target = [normalize(line) for line in wanted]
        for at in range(start, len(lines) - len(wanted) + 1):
            if all(normalize(lines[at + i]) == line for i, line in enumerate(target)):
                return at
    return None


def apply_hunks(text: str, hunks: list[Hunk]) -> str:
    """New text of an updated file. `text` must use `\\n` line endings.

    Matched context lines keep the text of the file, not of the patch, so a
    loose match does not look like a change.
    """
    source = text.split("\n")
    if source[-1] == "":
        source.pop()
    result: list[str] = []
    appended: list[str] = []
    copied = cursor = 0
    for number, hunk in enumerate(hunks, 1):
        for context in hunk.contexts:
            found = _seek(source, [context], cursor)
            if found is None:
                raise PatchError(f"hunk {number}: context line not found")
            cursor = found + 1

        body = hunk.lines
        old = [line for tag, line in body if tag != "+"]
        if not old:  # Codex puts a pure insertion at the end of the file
            appended += [line for _, line in body]
            continue
        start = max(cursor, len(source) - len(old)) if hunk.at_end else cursor
        found = _seek(source, old, start)
        if found is None and old[-1] == "":  # the patch may carry one extra blank line
            last = max(i for i, (tag, _) in enumerate(body) if tag != "+")
            body = body[:last] + body[last + 1:]
            old.pop()
            found = _seek(source, old, start)
        if found is None:
            raise PatchError(f"hunk {number}: old lines not found")

        result += source[copied:found]
        at = found
        for tag, line in body:
            if tag == "+":
                result.append(line)
                continue
            if tag == " ":
                result.append(source[at])
            at += 1
        copied = cursor = at
    result += source[copied:] + appended
    return "".join(line + "\n" for line in result)
