#!/usr/bin/env python3
"""PreToolUse guardrail for Write: blocks overwriting a curated file with a much shorter text.

An agent sometimes rewrites TASKS.md or a memory note with Write and loses most of
the content. This hook denies such a Write. Edit is out of scope: it changes a
fragment, not the whole file.

A path is curated when one of these is true:

  - its basename, case-insensitive, is TASKS.md, DECISIONS.md, CLAUDE.md or AGENTS.md;
  - it is a `*.md` file whose DIRECT parent directory is named `memory`
    (`memory/x.md` counts; `memory_old/x.md` and `memory/sub/x.md` do not).

The check runs on the given path and on the path after symlink resolution.

Deny when all of these are true, otherwise allow:

  - the path is curated;
  - the file exists and has 10 or more lines;
  - the new content has fewer than 40% of the old line count.

Both sides are counted with `len(text.splitlines())`.

One-time bypass: an allow marker for the exact resolved path. The user must agree
first. Then run `python3 ~/.claude/hooks/curated-write-guard.py --allow <path>`.
The marker is a file in ~/.claude/state/curated-write-allow/, named by the sha256 of
the resolved path. It is valid for 15 minutes from its mtime. The hook deletes it
when it lets a Write through, and deletes an expired one.

CLAUDE_WRITE_GUARD=0 allows everything. Fails open on any error; the log gets only
the error type. The log (~/.claude/logs/curated-write-guard.jsonl) holds counts, never
file content. Twin: handleCuratedWriteGuard in ~/.config/opencode/plugins/claude-hooks.js.
"""
import hashlib
import json
import os
import shlex
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

CURATED_NAMES = {"tasks.md", "decisions.md", "claude.md", "agents.md"}
MIN_LINES = 10
MARKER_TTL = 15 * 60  # секунд


def home_dir():
    return Path.home()


def log_event(file_path, decision, old_lines=None, new_lines=None, marker_used=False, reason=None):
    """Counts and decision only. The payload holds file content, so it never lands here."""
    try:
        log_path = home_dir() / ".claude" / "logs" / "curated-write-guard.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "file_path": file_path,
                "decision": decision,
                "old_lines": old_lines,
                "new_lines": new_lines,
                "marker_used": marker_used,
                "reason": reason,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass  # логирование не должно ломать запись


def respond_deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


def marker_path(resolved):
    digest = hashlib.sha256(resolved.encode()).hexdigest()
    return home_dir() / ".claude" / "state" / "curated-write-allow" / digest


def is_curated(path):
    p = Path(path)
    if p.name.lower() in CURATED_NAMES:
        return True
    return p.suffix.lower() == ".md" and p.parent.name.lower() == "memory"


def take_marker(resolved):
    """True when a fresh marker exists for the path. The marker is deleted either way."""
    marker = marker_path(resolved)
    try:
        age = time.time() - marker.stat().st_mtime
        marker.unlink()
    except OSError:
        return False  # маркера нет, его забрали или каталог не читается: разрешения нет, гард остаётся
    return age <= MARKER_TTL


def create_marker(path):
    resolved = os.path.realpath(path)
    marker = marker_path(resolved)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    expires = datetime.now() + timedelta(seconds=MARKER_TTL)
    sys.stdout.buffer.write(f"Разрешение на одну перезапись {resolved} действует до {expires:%H:%M:%S}.\n".encode("utf-8"))


def main():
    if os.environ.get("CLAUDE_WRITE_GUARD") == "0":
        return

    data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if data.get("tool_name") != "Write":
        return
    tool_input = data.get("tool_input") or {}
    file_path = tool_input.get("file_path")
    content = tool_input.get("content")
    if not isinstance(file_path, str) or not file_path or not isinstance(content, str):
        return

    resolved = os.path.realpath(file_path)
    if not (is_curated(file_path) or is_curated(resolved)):
        return
    try:
        old_text = Path(resolved).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return  # создание файла, не потеря
    old_lines = len(old_text.splitlines())
    new_lines = len(content.splitlines())
    if old_lines < MIN_LINES or new_lines * 5 >= old_lines * 2:
        return

    if take_marker(resolved):
        log_event(file_path, "allow-marker", old_lines, new_lines, marker_used=True)
        return

    reason = (
        f"Write заблокирован: {Path(file_path).name} сократится с {old_lines} до {new_lines} строк "
        "(меньше 40% от прежнего), и большая часть записей пропадёт. Верни недостающее содержимое "
        "или правь файл через Edit. Если полная перезапись и есть задача — сначала спроси "
        "пользователя. Только после его согласия выполни "
        f"`python3 ~/.claude/hooks/curated-write-guard.py --allow {shlex.quote(file_path)}` и повтори Write. "
        "Разрешение действует 15 минут и на одну запись."
    )
    log_event(file_path, "deny", old_lines, new_lines)
    respond_deny(reason)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        if len(sys.argv) != 3 or sys.argv[1] != "--allow":
            sys.exit("usage: curated-write-guard.py --allow <path>")
        create_marker(sys.argv[2])
        sys.exit(0)
    try:
        main()
    except Exception as error:
        # В лог только тип: repr некоторых ошибок цитирует входные данные.
        detail = f", errno={error.errno}" if isinstance(error, OSError) else ""
        log_event(None, "allow-on-error", reason=f"{type(error).__name__}{detail}")
