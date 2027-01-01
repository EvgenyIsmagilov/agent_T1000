#!/usr/bin/env python3
"""PreToolUse guardrail for Edit/Write/apply_patch: blocks weakening a linter or type-checker config.

The completion gate says "no validation was disabled or weakened merely to pass".
Nothing enforced it. When `ruff` complains, editing `ruff.toml` is the cheapest
way to make the complaint stop, and the run still reports green. This turns that
line from a promise into a gate.

Two kinds of file, handled differently:

  - Dedicated configs (`ruff.toml`, `.flake8`, `.pre-commit-config.yaml`, ...):
    the whole file is tuning, so any modification is denied. Creating one where
    none exists is allowed — there is nothing to weaken yet.
  - Mixed files (`pyproject.toml`, `setup.cfg`, `tox.ini`): they hold
    dependencies and project metadata next to the tool settings. Blocking them
    outright would forbid legitimate work, so the edit is applied in memory and
    only the `[tool.ruff]`-class sections are compared before and after. A
    dependency bump passes; a widened `ignore` list does not.

Ported in spirit from ECC's `pre:config-protection`, with the mixed-file
comparison added: upstream skips `pyproject.toml` entirely, which in a Python
repo is where the ruff and mypy settings usually live.

A Codex `apply_patch` call is judged as a whole: one violating operation denies
it. Operations on the same file are combined in memory before the comparison.
A patch that cannot be parsed, or a hunk that does not fit a mixed file, passes
with an `allow-unparsed-patch` log row. A pass prints nothing.

Not a security boundary. Fails open on any error, and an agent that genuinely
needs a config change can ask the user or set CLAUDE_CONFIG_PROTECTION=0.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

LOG_PATH = Path.home() / ".claude" / "logs" / "config-protection.jsonl"

# Every entry lowercase; matching lowercases the basename too. On macOS APFS a
# write to `.ESLINTRC.JS` lands on the same inode as `.eslintrc.js`, so a
# case-sensitive lookup would let a case-variant slip straight past the guard.
DEDICATED = {
    # Python
    "ruff.toml", ".ruff.toml",
    "mypy.ini", ".mypy.ini",
    ".flake8",
    "pytest.ini",
    ".pylintrc", "pylintrc",
    ".isort.cfg",
    ".bandit", "bandit.yaml",
    ".pre-commit-config.yaml", ".pre-commit-config.yml",
    # SQL
    ".sqlfluff",
    # Shell and markup
    ".shellcheckrc",
    ".yamllint", ".yamllint.yaml", ".yamllint.yml",
    ".markdownlint.json", ".markdownlint.yaml", ".markdownlintrc",
    ".editorconfig",
    # JS/TS, in case a project carries one
    ".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json",
    ".eslintrc.yml", ".eslintrc.yaml",
    "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs", "eslint.config.ts",
    "biome.json", "biome.jsonc",
    ".prettierrc", ".prettierrc.json", ".prettierrc.js", ".prettierrc.yml",
    ".stylelintrc", ".stylelintrc.json",
}

# Files where tool settings sit next to things an agent may legitimately change.
MIXED = {"pyproject.toml", "setup.cfg", "tox.ini"}

# Content of a file that the hook cannot determine.
UNKNOWN = object()

SECTION_HEADER = re.compile(r"^[ \t]*\[([^\]\n]+)\][ \t]*$", re.M)

# `[tool.ruff.lint]`, `[tool:pytest]`, `[flake8]`, `[coverage:report]` all match.
# `[project]`, `[build-system]` and `[tool.poetry.dependencies]` do not, so
# dependency and metadata edits pass through untouched.
TOOL_SECTION = re.compile(
    r"^(?:tool[.:])?"
    r"(ruff|mypy|flake8|pytest|coverage|black|isort|pylint|pycodestyle|pydocstyle|bandit|sqlfluff)\b",
    re.I,
)


def log_event(file_path, decision, reason, sections=None):
    """Path and decision only. The payload may hold anything, so it never lands here."""
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "file_path": file_path,
                "decision": decision,
                "sections": sections,
                "reason": reason,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass  # logging must never be the reason an edit fails


def respond_deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


def allow():
    sys.exit(0)  # Codex reads silent exit 0 as a pass


def deny(file_path, reason, sections=None):
    log_event(file_path, "deny", reason, sections)
    respond_deny(reason)


def exists(path):
    """True unless the path is genuinely absent.

    `Path.exists()` reports False on EACCES and EPERM, which would read as
    "no config here yet" and wave the write through. Only ENOENT counts as
    absent; every other error leaves the guard in place.
    """
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def tool_sections(text):
    """Map every linter/type-checker section in an INI or TOML file to its body."""
    found = {}
    headers = list(SECTION_HEADER.finditer(text))
    for index, header in enumerate(headers):
        name = header.group(1).strip()
        if not TOOL_SECTION.match(name):
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        found[name] = text[header.end():end].strip()
    return found


def apply_edit(current, tool_input):
    """The file as this call would leave it, or None when that cannot be determined."""
    if "content" in tool_input:  # Write replaces the whole file
        content = tool_input.get("content")
        return content if isinstance(content, str) else None

    old = tool_input.get("old_string")
    new = tool_input.get("new_string")
    if not isinstance(old, str) or not isinstance(new, str) or old not in current:
        return None  # the Edit will fail on its own; not this hook's business
    return current.replace(old, new) if tool_input.get("replace_all") else current.replace(old, new, 1)


def changed_sections(current, updated):
    before, after = tool_sections(current), tool_sections(updated)
    return sorted(
        name for name in set(before) | set(after)
        if before.get(name) != after.get(name)
    )


def read_for_patch(path):
    """Text of a file, None when it is absent, UNKNOWN when it cannot be read."""
    if not exists(path):
        return None
    try:
        # utf-8-sig and universal newlines: a BOM or CRLF would hide section headers.
        return Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return UNKNOWN


def patch_violations(command, cwd):
    """(path, changed sections or None) for every config the patch would weaken."""
    sys.dont_write_bytecode = True  # keep __pycache__ out of the hooks directory
    import codex_patch  # here, so that its failure cannot disable the Edit/Write path

    try:
        operations = [
            (op, codex_patch.resolve(op.path, cwd),
             codex_patch.resolve(op.move_to, cwd) if op.move_to else None)
            for op in codex_patch.parse(command)
        ]
    except codex_patch.PatchError as error:
        log_event(None, "allow-unparsed-patch", str(error))
        return []

    def name(path):
        return os.path.basename(path).lower()

    violations = {}
    for _, source, destination in operations:
        for path in (source, destination):
            if path and name(path) in DEDICATED and exists(path):
                violations[os.path.normcase(path)] = (path, None)

    # Files whose content matters: mixed ones and whatever is later moved onto them.
    relevant = set()
    for _, source, destination in reversed(operations):
        target = destination or source
        if name(target) in MIXED or os.path.normcase(target) in relevant:
            relevant.add(os.path.normcase(source))

    originals, files = {}, {}  # by normcased path; None means absent

    def load(path):
        key = os.path.normcase(path)
        if key not in files:
            files[key] = read_for_patch(path)
            if name(path) in MIXED:
                originals[key] = (path, files[key])
        return files[key]

    for op, source, destination in operations:
        source_key = os.path.normcase(source)
        target = destination or source
        if name(source) in MIXED:
            load(source)
        if name(target) in MIXED:
            load(target)
        elif source_key not in relevant:
            if name(source) in MIXED:  # moved away from a mixed file
                files[source_key] = None
            continue

        if op.kind == "add":
            updated = op.content
        elif op.kind == "delete":
            updated = None
        else:
            updated = load(source)
            if isinstance(updated, str) and op.hunks:
                try:
                    updated = codex_patch.apply_hunks(updated, op.hunks)
                except codex_patch.PatchError as error:
                    log_event(source, "allow-unparsed-patch", str(error))
                    continue  # this operation changes nothing; earlier ones still count
            elif updated is None:
                continue  # Codex rejects an update of a missing file
        target_key = os.path.normcase(target)
        if destination:
            files[source_key] = None
            # Codex writes the destination, then removes the source: on itself, that is a delete.
            if target_key == source_key:
                updated = None
        files[target_key] = updated

    for key, (path, original) in originals.items():
        final = files[key]
        if isinstance(original, str) and final is not UNKNOWN:
            changed = changed_sections(original, final or "")
            if changed:
                violations[key] = (path, changed)
    return list(violations.values())


def check_patch(data):
    command = (data.get("tool_input") or {}).get("command")
    violations = patch_violations(command, data.get("cwd") or os.getcwd())
    if not violations:
        allow()
    listed = "; ".join(
        f"{path} ({', '.join(changed)})" if changed else path
        for path, changed in violations
    )
    reason = (
        f"Патч заблокирован целиком: он меняет настройки проверок в {listed}. "
        "Ослаблять их, чтобы проверка прошла, нельзя — почини код. "
        "Остальные правки из патча отправь отдельно. "
        "Если правка конфига и есть задача — спроси пользователя; "
        "временно снять гард можно через CLAUDE_CONFIG_PROTECTION=0."
    )
    for path, changed in violations:
        log_event(path, "deny", reason, changed)
    respond_deny(reason)


def main():
    if os.environ.get("CLAUDE_CONFIG_PROTECTION") == "0":
        allow()
        return

    data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if data.get("tool_name") == "apply_patch":
        check_patch(data)
    if data.get("tool_name") not in ("Edit", "Write"):
        allow()
        return

    tool_input = data.get("tool_input") or {}
    file_path = tool_input.get("file_path")
    if not file_path:
        allow()
        return

    basename = os.path.basename(file_path).lower()
    if basename not in DEDICATED and basename not in MIXED:
        allow()
        return

    if not exists(file_path):
        allow()  # writing a config into a project that has none is a bootstrap, not a weakening
        return

    if basename in DEDICATED:
        deny(file_path, (
            f"Правка {basename} заблокирована. Этот файл целиком настраивает проверки, "
            "и менять его, когда проверка не проходит, — значит ослаблять проверку, "
            "а не чинить код. Почини код. Если менять конфиг и есть сама задача — "
            "спроси пользователя; временно снять гард можно через CLAUDE_CONFIG_PROTECTION=0."
        ))
        return

    try:
        current = Path(file_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        allow()  # cannot read it, so cannot judge it
        return

    updated = apply_edit(current, tool_input)
    if updated is None:
        allow()
        return

    changed = changed_sections(current, updated)
    if not changed:
        allow()  # dependencies, metadata, scripts — none of this hook's concern
        return

    deny(file_path, (
        f"Правка {basename} меняет настройки проверок: {', '.join(changed)}. "
        "Ослаблять их, чтобы проверка прошла, нельзя — почини код. "
        "Остальные секции этого файла (зависимости, метаданные) гард не трогает. "
        "Если правка конфига и есть задача — спроси пользователя; "
        "временно снять гард можно через CLAUDE_CONFIG_PROTECTION=0."
    ), changed)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log_event(None, "allow-on-error", repr(error))
        allow()
