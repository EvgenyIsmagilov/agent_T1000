"""Tests for apply_patch support in the Codex hooks. Each hook runs as a subprocess with its own HOME.

Run: uv run --with pytest pytest -p no:cacheprovider .codex/tests -q
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Хуки рядом с тестом: так тест проверяет и репозиторий, и установленный ~/.codex.
HOOKS = Path(os.environ.get("CODEX_HOOKS_DIR") or Path(__file__).resolve().parent.parent / "hooks")
PROT = "config-protection.py"
DRIFT = "docs-drift-reminder.py"
BOM = b"\xef\xbb\xbf"


@pytest.fixture
def home(tmp_path):
  (tmp_path / ".claude" / "logs").mkdir(parents=True)
  (tmp_path / "Проект").mkdir()
  return tmp_path


@pytest.fixture
def cwd(home):
  return home / "Проект"


def run(home, hook, payload, hooks=HOOKS, extra=None):
  env = {k: v for k, v in os.environ.items()
         if k not in ("PYTHONIOENCODING", "CLAUDE_CONFIG_PROTECTION")}
  env.update(HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="0",
             PYTHONDONTWRITEBYTECODE="1", **(extra or {}))
  raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
  proc = subprocess.run([sys.executable, str(hooks / hook)], input=raw, env=env,
                        capture_output=True, timeout=20)
  assert proc.returncode == 0, proc.stderr
  return proc.stdout


def patch(*lines):
  return "\n".join(("*** Begin Patch", *lines, "*** End Patch"))


def event(cwd, command, session="s-Игра"):
  return {"tool_name": "apply_patch", "session_id": session, "cwd": str(cwd),
          "tool_input": {"command": command}}


def protect(home, cwd, *lines, hooks=HOOKS):
  """Deny reason, or None for a pass (which must print nothing)."""
  stdout = run(home, PROT, event(cwd, patch(*lines)), hooks)
  if not stdout:
    return None
  res = json.loads(stdout.decode("utf-8"))["hookSpecificOutput"]
  assert (res["hookEventName"], res["permissionDecision"]) == ("PreToolUse", "deny"), res
  return res["permissionDecisionReason"]


def rows(home, name="config-protection.jsonl"):
  path = home / ".claude" / "logs" / name
  if not path.is_file():
    return []
  return [json.loads(x) for x in path.read_bytes().decode("utf-8").splitlines()]


def put(cwd, name, text, bom=False, crlf=False):
  path = cwd / name
  path.parent.mkdir(parents=True, exist_ok=True)
  if crlf:
    text = text.replace("\n", "\r\n")
  path.write_bytes((BOM if bom else b"") + text.encode("utf-8"))
  return path


PYPROJECT = """[tool.ruff]
# Игра
line-length = 80

[project]
name = "Игра"
dependencies = [
  "requests",
]
"""


def update(name, old, new, *extra):
  return (f"*** Update File: {name}", *extra, "@@", f"-{old}", f"+{new}")


DEP_BUMP = update("pyproject.toml", '  "requests",', '  "requests>=2",')
WEAKEN = update("pyproject.toml", "line-length = 80", "line-length = 200")


# --- dedicated configs ---
@pytest.mark.parametrize("lines", [
  update("ruff.toml", "a = 1", "a = 2"),
  ("*** Delete File: ruff.toml",),
  ("*** Add File: ruff.toml", "+a = 2"),
  ("*** Update File: ruff.toml", "*** Move to: old.toml"),
  update("./sub/../RUFF.TOML", "a = 1", "a = 2"),
  pytest.param(update(".\\ruff.toml", "a = 1", "a = 2"), marks=pytest.mark.skipif(
    os.name != "nt", reason="a backslash is a path separator only on Windows")),
  ("  *** Update File: ruff.toml  ", "@@", "-a = 1", "+a = 2"),
  ("*** Add File: tmp.txt", "+x", "*** Update File: tmp.txt", "*** Move to: ruff.toml"),
  ("*** Add File: src.py", "+x", *update("ruff.toml", "a = 1", "a = 2")),
  ("*** Environment ID: local", "*** Delete File: ruff.toml"),
], ids=["update", "delete", "add", "move-away", "dotdot-case", "backslash", "padded",
        "move-onto", "second-op", "env-id"])
def test_dedicated_denied(home, cwd, lines):
  cfg = put(cwd, "ruff.toml", "a = 1\n")
  reason = protect(home, cwd, *lines)
  assert reason and "ruff.toml" in reason.lower()
  assert rows(home)[-1]["decision"] == "deny"
  assert cfg.read_bytes() == b"a = 1\n"


def test_dedicated_absolute_path_and_all_names(home, cwd):
  a = put(cwd, "ruff.toml", "a = 1\n")
  put(cwd, ".flake8", "[flake8]\n")
  reason = protect(home, cwd.parent, f"*** Delete File: {a}",
                   f"*** Delete File: {cwd.as_posix()}/.flake8")
  assert "ruff.toml" in reason and ".flake8" in reason


def test_new_config_allowed(home, cwd):
  assert protect(home, cwd, "*** Add File: ruff.toml", "+a = 1",
                 *update("ruff.toml", "a = 1", "a = 2")) is None
  assert protect(home, cwd, "*** Add File: pyproject.toml", "+[tool.ruff]", "+a = 1") is None
  assert rows(home) == []


def test_markers_inside_added_content_are_data(home, cwd):
  put(cwd, "ruff.toml", "a = 1\n")
  assert protect(home, cwd, "*** Add File: doc.md", "+*** Update File: ruff.toml",
                 "+*** Delete File: ruff.toml", "+*** End Patch") is None
  assert rows(home) == []


def test_end_marker_as_context_line_does_not_end_patch(home, cwd):
  put(cwd, "ruff.toml", "a = 1\n")
  assert protect(home, cwd, "*** Update File: src.py", "@@", " *** End Patch", "+x",
                 "*** Delete File: ruff.toml")


def test_heredoc_wrapper(home, cwd):
  put(cwd, "ruff.toml", "a = 1\n")
  command = "<<'EOF'\n" + patch("*** Delete File: ruff.toml") + "\nEOF\n"
  assert b'"deny"' in run(home, PROT, event(cwd, command))


def test_source_patch_passes_silently(home, cwd):
  # The hunk does not fit: had the hook evaluated this file, it would log a row.
  put(cwd, "src/игра.py", "b = 1\n")
  assert protect(home, cwd, *update("src/игра.py", "a = 'Игра'", "a = 'б'")) is None
  assert rows(home) == []


def test_kill_switch_and_edit_path(home, cwd):
  cfg = put(cwd, "ruff.toml", "a = 1\n")
  edit = {"tool_name": "Edit", "tool_input": {
    "file_path": str(cfg), "old_string": "a = 1", "new_string": "a = 2"}}
  assert b'"deny"' in run(home, PROT, edit)
  assert run(home, PROT, {"tool_name": "Read", "tool_input": {}}) == b""
  off = {"CLAUDE_CONFIG_PROTECTION": "0"}
  delete = event(cwd, patch("*** Delete File: ruff.toml"))
  assert run(home, PROT, delete, extra=off) == b""
  assert b'"deny"' in run(home, PROT, delete)


# --- mixed files ---
@pytest.mark.parametrize("bom,crlf", [(False, False), (True, False), (False, True), (True, True)])
def test_mixed(home, cwd, bom, crlf):
  put(cwd, "pyproject.toml", PYPROJECT, bom=bom, crlf=crlf)
  assert protect(home, cwd, *DEP_BUMP) is None
  assert rows(home) == []
  reason = protect(home, cwd, *WEAKEN)
  assert "pyproject.toml" in reason and "tool.ruff" in reason


@pytest.mark.parametrize("lines", [
  ("*** Delete File: pyproject.toml",),
  ("*** Update File: pyproject.toml", "*** Move to: other.toml"),
  ("*** Add File: PyProject.toml", "+[project]"),
  ("*** Add File: tmp.txt", "+[project]", "*** Update File: tmp.txt",
   "*** Move to: pyproject.toml"),
  ("*** Update File: other.txt", "*** Move to: pyproject.toml"),
  (*DEP_BUMP, *WEAKEN),
  ("*** Update File: pyproject.toml", "@@ [tool.ruff]", "+ignore = ['E']"),
  ("*** Update File: pyproject.toml", "-# Игра   ", "-line-length = 80", "+line-length = 9"),
  (*WEAKEN, "*** Update File: pyproject.toml", "@@", " line-length = 80", "-select = 1", "+select = 2"),
  ("*** Delete File: pyproject.toml", *DEP_BUMP),
  (DEP_BUMP[0], "*** Move to: pyproject.toml", *DEP_BUMP[1:]),
  (DEP_BUMP[0], "*** Move to: PyProject.toml", *DEP_BUMP[1:]),
], ids=["delete", "move-away", "add-over", "add-then-move", "move-unprotected", "second-op",
        "insert-only", "no-marker-fuzzy", "unmatched-after-weaken", "delete-then-update",
        "self-move", "case-self-move"])
def test_mixed_denied(home, cwd, lines):
  put(cwd, "pyproject.toml", PYPROJECT.replace("\n\n[project]", "\n[project]"))
  put(cwd, "other.txt", "[project]\n")
  if lines[1:2] == ("@@ [tool.ruff]",):
    put(cwd, "pyproject.toml", "[project]\n[tool.ruff]\n")
  assert "pyproject.toml" in protect(home, cwd, *lines).lower()


@pytest.mark.parametrize("lines", [
  (*WEAKEN, *update("pyproject.toml", "line-length = 200", "line-length = 80")),
  ("*** Update File: pyproject.toml", "@@", "   line-length = 80  ", " ",
   " [project]", '-name = "Игра"', '+name = "б"'),
  ("*** Update File: pyproject.toml", "@@ [project]", "@@ dependencies = [",
   '-  "requests",', '+  "x",'),
  ("*** Update File: pyproject.toml", "@@", ' ]', "+# tail", "*** End of File"),
], ids=["net-zero", "fuzzy-context-in-tool-section", "stacked-ctx", "end-of-file"])
def test_mixed_allowed(home, cwd, lines):
  put(cwd, "pyproject.toml", PYPROJECT)
  assert protect(home, cwd, *lines) is None
  assert rows(home) == []


def test_blank_line_after_end_of_file(home, cwd):
  put(cwd, "pyproject.toml", PYPROJECT)
  assert "tool.ruff" in protect(
    home, cwd, "*** Update File: pyproject.toml", "@@", "+# tail", "*** End of File", "",
    "@@", "-line-length = 80", "+line-length = 200")
  assert rows(home)[-1]["decision"] == "deny"


def test_unicode_punctuation_match(home, cwd):
  put(cwd, "pyproject.toml", "[tool.ruff]\n# a \u2014 \u00abb\u00bb \u201cc\u201d\u00a0d\nx = 1\n")
  assert "tool.ruff" in protect(
    home, cwd, "*** Update File: pyproject.toml", "@@", ' # a - \u00abb\u00bb "c" d', "-x = 1", "+x = 2")


@pytest.mark.parametrize("command", [
  patch(*update("pyproject.toml", "SECRET-old", "SECRET-new")),
  patch("*** Update File: pyproject.toml", "@@", "SECRET-bad-prefix"),
  "*** Begin Patch\nSECRET",
  None,
], ids=["unmatched", "bad-line", "no-end", "not-a-string"])
def test_unparsed_passes_and_logs_without_content(home, cwd, command):
  put(cwd, "pyproject.toml", PYPROJECT)
  assert run(home, PROT, event(cwd, command)) == b""
  assert rows(home)[-1]["decision"] == "allow-unparsed-patch"
  assert "SECRET" not in json.dumps(rows(home))


def test_unmatched_hunk_does_not_hide_other_violation(home, cwd):
  put(cwd, "pyproject.toml", PYPROJECT)
  put(cwd, "ruff.toml", "a = 1\n")
  reason = protect(home, cwd, *update("pyproject.toml", "nope", "x"), "*** Delete File: ruff.toml")
  assert "ruff.toml" in reason
  assert "allow-unparsed-patch" in [r["decision"] for r in rows(home)]


def test_missing_parser_fails_open_but_edit_still_guarded(home, cwd, tmp_path):
  alone = tmp_path / "alone"
  alone.mkdir()
  shutil.copy(HOOKS / PROT, alone / PROT)
  cfg = put(cwd, "ruff.toml", "a = 1\n")
  assert protect(home, cwd, "*** Delete File: ruff.toml", hooks=alone) is None
  assert rows(home)[-1]["decision"] == "allow-on-error"
  edit = {"tool_name": "Write", "tool_input": {"file_path": str(cfg), "content": "a = 2\n"}}
  assert b'"deny"' in run(home, PROT, edit, alone)


# --- docs drift ---
def drift(home, cwd, *lines, session="s-Игра"):
  stdout = run(home, DRIFT, event(cwd, patch(*lines), session))
  return json.loads(stdout.decode("utf-8")) if stdout else None


def test_drift_one_object_for_all_operations(home, cwd):
  agents = home / ".claude" / "agents"
  hooks = home / ".claude" / "hooks"
  res = drift(home, cwd,
              f"*** Add File: {agents / 'Игрок.md'}", "+x",
              f"*** Delete File: {agents / 'b.md'}",
              "*** Update File: ../.claude/hooks/log-subagent.py",
              f"*** Move to: {hooks / 'brief_fields.py'}",
              "*** Add File: src.py", "+*** Delete File: ../.claude/agents/data.md")
  context = res["hookSpecificOutput"]["additionalContext"]
  assert res["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
  assert "systemMessage" in res and "systemMessage" not in res["hookSpecificOutput"]
  expected = [agents / "Игрок.md", agents / "b.md", hooks / "log-subagent.py", hooks / "brief_fields.py"]
  assert all(str(p) in context for p in expected)
  assert "data.md" not in context and "src.py" not in context
  assert [r["file_path"] for r in rows(home, "docs-drift-reminders.jsonl")] == [str(p) for p in expected]


@pytest.mark.skipif(os.name != "nt", reason="Windows path rules")
def test_drift_case_and_slash_insensitive(home, cwd):
  skill = home / ".claude" / "skills" / "task-orchestration" / "SKILL.md"
  assert drift(home, cwd, f"*** Delete File: {str(skill).upper()}")
  assert drift(home, cwd, f"*** Delete File: {skill.as_posix()}") is None
  edit = {"tool_name": "Edit", "session_id": "s-Игра", "tool_input": {"file_path": str(skill).lower()}}
  assert run(home, DRIFT, edit) == b""
  assert len(rows(home, "docs-drift-reminders.jsonl")) == 1


def test_drift_environment_id_line(home, cwd):
  agent = home / ".claude" / "agents" / "a.md"
  res = drift(home, cwd, "*** Environment ID: local", f"*** Delete File: {agent}")
  assert res and str(agent) in res["hookSpecificOutput"]["additionalContext"]


def test_drift_source_patch_silent(home, cwd):
  assert drift(home, cwd, "*** Add File: src.py", "+x") is None
  assert run(home, DRIFT, event(cwd, "garbage")) == b""
