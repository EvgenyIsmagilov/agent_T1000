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
        input=stdin, capture_output=True, text=True, encoding="utf-8",
        env={**base, "HOME": str(home), "USERPROFILE": str(home), **(env or {})},
    )


def read_log(home: Path) -> str:
    log = home / ".claude" / "logs" / "curated-write-guard.jsonl"
    return log.read_text(encoding="utf-8") if log.exists() else ""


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
    text = (home / ".claude" / "logs" / "curated-write-guard.jsonl").read_text(encoding="utf-8")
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


@pytest.mark.skipif(os.name == "nt", reason="Windows chmod mode bits do not remove directory read access")
def test_unreadable_marker_dir_means_no_marker(home, work):
    path = make(work / "TASKS.md", 20)
    allow_cli(home, path)
    marker_dir = marker_of(home, path).parent
    marker_dir.chmod(0)
    try:
        assert decide(home, path, lines(1)) == "deny"
    finally:
        marker_dir.chmod(0o700)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory mode bits do not change its ACL")
def test_windows_marker_still_allows_only_once_after_chmod(home, work):
    path = make(work / "TASKS.md", 20)
    allow_cli(home, path)
    marker_dir = marker_of(home, path).parent
    marker_dir.chmod(0)
    try:
        assert decide(home, path, lines(1)) == "allow"
        assert decide(home, path, lines(1)) == "deny"
    finally:
        marker_dir.chmod(0o700)


@pytest.mark.parametrize("stream_env", [{}, {"PYTHONIOENCODING": "cp1251", "PYTHONUTF8": "0"}])
def test_utf8_stdin_curated_path_big_shrink_is_denied(home, work, stream_env):
    directory = work / "ПК"
    directory.mkdir()
    path = make(directory / "TASKS.md", 20)
    payload = {
        "hook_event_name": "PreToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(path), "content": lines(1)},
    }
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"), capture_output=True,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home), **stream_env},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout, "UTF-8 path must not be treated as a new file"
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert SENTINEL not in read_log(home)


def test_invalid_utf8_stdin_logs_type_only(home):
    result = subprocess.run(
        [sys.executable, str(HOOK)], input=b"\xff SECRET-STDIN-MARKER-xyz",
        capture_output=True,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b""
    assert "UnicodeDecodeError" in read_log(home)
    assert "SECRET-STDIN-MARKER-xyz" not in read_log(home)


# --- кодировка: сырой UTF-8 на stdin при кодовой странице cp1251 ------------

CP1251 = {"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1251"}


def run_bytes(home: Path, stdin: bytes, args: list[str] | None = None) -> bytes:
    base = {key: value for key, value in os.environ.items() if not key.startswith("CLAUDE_")}
    result = subprocess.run(
        [sys.executable, str(HOOK), *(args or [])], input=stdin, capture_output=True,
        env={**base, "HOME": str(home), "USERPROFILE": str(home), **CP1251},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("line", ["plain entry", "запись И"], ids=["ascii", "non-ascii"])
def test_non_ascii_file_gets_the_same_decision_and_a_utf8_log(home: Path, work: Path, line: str) -> None:
    folder = work / "память-И"
    folder.mkdir()
    path = folder / "DECISIONS.md"
    path.write_text(f"{line}\n" * 50, encoding="utf-8")
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": "И\n"}}

    stdout = run_bytes(home, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    assert json.loads(stdout.decode("utf-8"))["hookSpecificOutput"]["permissionDecision"] == "deny"
    log = home / ".claude" / "logs" / "curated-write-guard.jsonl"
    row = json.loads(log.read_text(encoding="utf-8"))
    assert (row["file_path"], row["old_lines"]) == (str(path), 50)


def test_allow_command_prints_utf8(home: Path, work: Path) -> None:
    path = work / "память-И" / "DECISIONS.md"

    stdout = run_bytes(home, b"", args=["--allow", str(path)])

    assert "Разрешение на одну перезапись" in stdout.decode("utf-8")
    assert "память-И" in stdout.decode("utf-8")
