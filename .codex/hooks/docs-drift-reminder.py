#!/usr/bin/env python3
"""PostToolUse nudge: editing an orchestration file should raise the question
of whether docs/orchestration-architecture.md needs updating too.

Cannot judge "significant" — that's a judgment call for whoever is editing,
not a lint rule. So this only reminds, once per (session, file), and never
blocks: the edit has already happened by the time PostToolUse fires.

A Codex `apply_patch` call counts every file it adds, updates, deletes or moves;
one message lists all new orchestration files. Paths are compared normalized.

Fails open on any error: a broken reminder must never break Edit/Write.
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

CLAUDE_DIR = Path.home() / ".claude"
DOC_PATH = CLAUDE_DIR / "docs" / "orchestration-architecture.md"
SEEN_LOG = CLAUDE_DIR / "logs" / "docs-drift-reminders.jsonl"
AGENTS_DIR = CLAUDE_DIR / "agents"

# Files whose meaning is the orchestration design itself, not incidental code.
ORCH_FILES = {
    CLAUDE_DIR / "skills" / "task-orchestration" / "SKILL.md",
    CLAUDE_DIR / "skills" / "code-tier-assessment" / "SKILL.md",
    CLAUDE_DIR / "hooks" / "log-subagent.py",
    CLAUDE_DIR / "hooks" / "require-orchestration.py",
    CLAUDE_DIR / "hooks" / "brief_fields.py",
    CLAUDE_DIR / "tools" / "agent-stats.py",
    CLAUDE_DIR / "tools" / "first-pass.py",
}


def path_key(path) -> str:
    """Comparable form of a path: on Windows, case and slashes do not matter."""
    return os.path.normcase(os.path.normpath(path))


def is_orchestration_file(path: str) -> bool:
    key = path_key(path)
    if key in {path_key(watched) for watched in ORCH_FILES}:
        return True
    return os.path.dirname(key) == path_key(AGENTS_DIR) and key.endswith(".md")


def reminded_keys(session_id) -> set:
    if not SEEN_LOG.is_file():
        return set()
    keys = set()
    with SEEN_LOG.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("session_id") == session_id and rec.get("file_path"):
                keys.add(path_key(rec["file_path"]))
    return keys


def remember(session_id, path: str):
    SEEN_LOG.parent.mkdir(parents=True, exist_ok=True)
    with SEEN_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "file_path": path,
        }, ensure_ascii=False) + "\n")


def remind(paths: list):
    context = (
        f"Ты изменил файлы оркестрации ({', '.join(paths)}). Если изменение существенное "
        "(новая роль или тир, другая механика эскалации, другой формат брифа "
        f"или лога) — обнови {DOC_PATH}. Если это мелкая правка, ничего не делай."
    )
    print(json.dumps({
        "systemMessage": f"Напоминание: проверь {DOC_PATH.name} после правки оркестрации.",
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": context,
        },
    }))


def edited_paths(data) -> list:
    tool_input = data.get("tool_input") or {}
    if data.get("tool_name") in ("Edit", "Write"):
        file_path = tool_input.get("file_path")
        return [os.path.normpath(file_path)] if file_path else []
    if data.get("tool_name") != "apply_patch":
        return []
    sys.dont_write_bytecode = True  # keep __pycache__ out of the hooks directory
    import codex_patch  # here, so that its failure cannot disable the Edit/Write path

    cwd = data.get("cwd") or os.getcwd()
    return [
        codex_patch.resolve(path, cwd)
        for op in codex_patch.parse(tool_input.get("command"))
        for path in (op.path, op.move_to) if path
    ]


def main():
    data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    paths = [path for path in edited_paths(data) if is_orchestration_file(path)]
    if not paths:
        return
    session_id = data.get("session_id")
    seen = reminded_keys(session_id)
    new = {}  # by key, so that one file named twice is listed once
    for path in paths:
        if path_key(path) not in seen:
            new.setdefault(path_key(path), path)
    if not new:
        return
    remind(list(new.values()))
    for path in new.values():
        remember(session_id, path)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # a broken reminder must never break Edit/Write
