#!/usr/bin/env python3
"""Tests for hooks/curated-write-guard.py through its public surface: the hook is
run as a process, JSON on stdin, deny JSON or empty stdout, exit code.

HOME points at a temp directory, so the hook never writes to ~/.claude.
"""
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "curated-write-guard.py"
SENTINEL = "SENTINEL-CONTENT-9f3a"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def run_hook(home: Path, stdin: str, args: list[str] | None = None, env: dict[str, str] | None = None):
    base = {key: value for key, value in os.environ.items() if key != "CLAUDE_WRITE_GUARD"}
    return subprocess.run(
        [sys.executable, str(HOOK), *(args or [])],
        input=stdin, capture_output=True, text=True,
        env={**base, "HOME": str(home), **(env or {})},
    )


def read_log(home: Path) -> str:
    log = home / ".claude" / "logs" / "curated-write-guard.jsonl"
    return log.read_text() if log.exists() else ""


def decide(home: Path, path: Path, content: str, env: dict[str, str] | None = None) -> str:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Write",
               "tool_input": {"file_path": str(path), "content": content}}
    result = run_hook(home, json.dumps(payload), env=env)
    assert result.returncode == 0, result.stderr
    if not result.stdout:
        assert "allow-on-error" not in read_log(home), "хук упал, а тест принял это за allow"
        return "allow"
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert output["permissionDecisionReason"]
    return "deny"


def lines(count: int) -> str:
    return "".join(f"line {i}\n" for i in range(count))


def make(path: Path, count: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(lines(count))
    return path


def marker_of(home: Path, path: Path) -> Path:
    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
    return home / ".claude" / "state" / "curated-write-allow" / digest


def allow_cli(home: Path, path: Path):
    return run_hook(home, "", ["--allow", str(path)])


def test_deny_big_shrink(home, work):
    assert decide(home, make(work / "TASKS.md", 20), lines(5)) == "deny"


def test_allow_at_forty_percent(home, work):
    assert decide(home, make(work / "TASKS.md", 20), lines(8)) == "allow"


def test_deny_just_below_forty_percent(home, work):
    assert decide(home, make(work / "TASKS.md", 20), lines(7)) == "deny"


def test_allow_new_path(home, work):
    assert decide(home, work / "DECISIONS.md", lines(1)) == "allow"


def test_allow_short_existing_file(home, work):
    assert decide(home, make(work / "TASKS.md", 9), "") == "allow"


def test_allow_not_curated(home, work):
    assert decide(home, make(work / "notes.md", 20), lines(1)) == "allow"


@pytest.mark.parametrize("rel,expected", [
    ("memory/x.md", "deny"),
    ("memory_old/x.md", "allow"),
    ("memory/sub/x.md", "allow"),
    ("memory/x.txt", "allow"),
    ("tasks.md", "deny"),
    ("Claude.MD", "deny"),
    ("sub/AGENTS.md", "deny"),
])
def test_path_rules(home, work, rel, expected):
    assert decide(home, make(work / rel, 20), lines(1)) == expected


def test_marker_allows_once(home, work):
    path = make(work / "TASKS.md", 20)
    result = allow_cli(home, path)
    assert result.returncode == 0 and str(path.resolve()) in result.stdout
    assert marker_of(home, path).exists()
    assert decide(home, path, lines(1)) == "allow"
    assert not marker_of(home, path).exists()
    assert decide(home, path, lines(1)) == "deny"


def test_expired_marker_does_not_allow(home, work):
    path = make(work / "TASKS.md", 20)
    allow_cli(home, path)
    old = time.time() - 16 * 60
    os.utime(marker_of(home, path), (old, old))
    assert decide(home, path, lines(1)) == "deny"
    assert not marker_of(home, path).exists()


def test_marker_for_other_path_does_not_allow(home, work):
    path = make(work / "TASKS.md", 20)
    other = make(work / "sub" / "TASKS.md", 20)
    allow_cli(home, other)
    assert decide(home, path, lines(1)) == "deny"
    assert marker_of(home, other).exists()


def test_marker_resolves_symlink(home, work):
    path = make(work / "TASKS.md", 20)
    (work / "link.md").symlink_to(path)
    allow_cli(home, work / "link.md")
    assert marker_of(home, path).exists()


def test_kill_switch(home, work):
    path = make(work / "TASKS.md", 20)
    assert decide(home, path, lines(1), env={"CLAUDE_WRITE_GUARD": "0"}) == "allow"


@pytest.mark.parametrize("stdin", ["not json", "[]", '{"tool_name":"Write","tool_input":{"file_path":5,"content":1}}'])
def test_malformed_payload_fails_open(home, stdin):
    result = run_hook(home, stdin)
    assert (result.returncode, result.stdout) == (0, "")


def test_log_has_counts_without_content(home, work):
    path = make(work / "TASKS.md", 20)
    assert decide(home, path, lines(5) + SENTINEL) == "deny"
    text = (home / ".claude" / "logs" / "curated-write-guard.jsonl").read_text()
    entry = json.loads(text.splitlines()[-1])
    assert (entry["decision"], entry["old_lines"], entry["new_lines"], entry["marker_used"]) == ("deny", 20, 6, False)
    assert SENTINEL not in text


def test_deny_text_quotes_path_with_space(home, work):
    path = make(work / "my dir" / "TASKS.md", 20)
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": lines(1)}}
    reason = json.loads(run_hook(home, json.dumps(payload)).stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert f"--allow {shlex.quote(str(path))}" in reason


@pytest.mark.parametrize("args", [["--allow"], ["--allow", "a", "b"], ["--bogus", "a"]])
def test_cli_wrong_arguments_exit_nonzero(home, args):
    result = run_hook(home, "", args)
    assert result.returncode != 0 and result.stderr


def test_unreadable_marker_dir_means_no_marker(home, work):
    path = make(work / "TASKS.md", 20)
    allow_cli(home, path)
    marker_dir = marker_of(home, path).parent
    marker_dir.chmod(0)
    try:
        assert decide(home, path, lines(1)) == "deny"
    finally:
        marker_dir.chmod(0o700)
