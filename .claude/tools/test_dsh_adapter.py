"""Tests for hooks/dsh_adapter.py and hooks/dsh-hooks.json.

The public surface is the CLI: `python3 dsh_adapter.py <target>` run as a subprocess with a
DSH-shaped payload on stdin. Every run gets its own HOME/USERPROFILE and its own state dir (the
adapter's DSH_ADAPTER_STATE_DIR seam), so the adapter's state and logs and the hooks' own logs land
in tmp, never in ~/.claude or the default state dir, and the caller's CLAUDE_* kill switches are
dropped so the real hooks behave the same everywhere. Only the default-state-dir tests run without
the seam. The POSIX-only tests (Seatbelt, mode bits, foreign uid, a removed working directory) skip
on Windows with an explicit reason; the Windows state dir has its own tests.

dsh-hooks.json, settings.json and trino-guardrail.py differ between macOS and Windows. An installed
tree holds them next to the shared files. The repository holds them in macos/ and windows/: there the
config tests check both systems, and the tests that run a configured command use the current one. The
Trino tests skip only in an installed tree that has no trino-guardrail.py.

Run: cd ~/.claude/tools && uv run --with pytest pytest -p no:cacheprovider test_dsh_adapter.py -q
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from fnmatch import fnmatch
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterator

import pytest

sys.dont_write_bytecode = True

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
ADAPTER = HOOKS / "dsh_adapter.py"
IS_WINDOWS = os.name == "nt"
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

REPO = HOOKS.parent.parent
SYSTEMS = ("macos", "windows")
# Только в репозитории есть оба каталога: в установленном дереве отсутствующий файл должен ронять тест.
IN_REPO = all((REPO / name / ".claude").is_dir() for name in SYSTEMS)
CONFIG_SYSTEMS = SYSTEMS if IN_REPO else ("installed",)
# Конфиг, чьи команды тесты запускают на этой машине.
HERE = ("windows" if IS_WINDOWS else "macos") if IN_REPO else "installed"
PROJECT_ROOT = "/tmp/dsh-trino-root"  # TRINO_GUARDRAIL_PROJECT_ROOT for trino-guardrail.py


def system_file(system: str, relative: str) -> Path:
  """A file under .claude: the installed place first, otherwise the system directory of the repository."""
  installed = HOOKS.parent / relative
  if installed.is_file() or not IN_REPO:
    return installed
  return REPO / system / ".claude" / relative


def hook_script(name: str, system: str = "macos") -> Path:
  """The script of a hook target: shared, or from `system` when only one system has it."""
  return system_file(system, f"hooks/{name}.py")


TRINO_SCRIPT = hook_script("trino-guardrail")
# В репозитории скрипт обязан быть: там пропажа даёт провал, а не пропуск.
needs_trino = pytest.mark.skipif(
  not IN_REPO and not TRINO_SCRIPT.is_file(), reason="no trino-guardrail.py: the Windows setup has no Trino"
)

ROLES = [
  "reviewer", "planner", "finding-verifier", "bug-investigator", "test-runner",
  "web-researcher", "docs-researcher", "code-writer-t1", "code-writer-t2", "code-writer-t3",
]
CLAUDE_ONLY_ROLES = {"bulk-reader"}  # the reader that only the Claude read hook names: DSH has no tool for it
EXEMPT_ROLES = ["reviewer", "web-researcher", "docs-researcher"]  # exempt from the doctrine gate, as in Claude
GATED_ROLES = [role for role in ROLES if role not in EXEMPT_ROLES]
SLICE_ROLES = ["code-writer-t1", "code-writer-t2", "code-writer-t3", "test-runner"]
GENERIC_TOOL = "subagent"  # DSH's delegation tool with no role: Claude runs such an Agent call as general-purpose
SCRIPT_TARGETS = ["trino-guardrail", "check-file-size", "config-protection", "require-orchestration"]
CLOSED_TARGETS = ["trino-guardrail", "config-protection", "require-orchestration"]  # adapter failures exit 2
OPEN_TARGETS = ["check-file-size", "track-skill", "log-run"]
# Команды с оболочечной страховкой в dsh-hooks.json: `|| exit 2` на macOS, try/catch PS 5.1 на Windows.
SHELL_CLOSED_TARGETS = {
  "macos": ["trino-guardrail", "config-protection", "require-orchestration"],
  "windows": ["config-protection", "require-orchestration"],
}

STATE_ENV = "DSH_ADAPTER_STATE_DIR"
GATE_OFF_ENV = "CLAUDE_ORCHESTRATION_GATE"  # the hook's own kill switch

Result = subprocess.CompletedProcess[bytes]
Payload = dict[str, Any]


def state_dir(home: Path) -> Path:
  """Where make_env points the adapter's state: beside HOME, so a test can wreck HOME and leave the state alone."""
  return home.parent / "dsh-state"


def make_dir_link(link: Path, target: Path) -> None:
  """A directory link: a symlink when the OS allows it, a junction on Windows when it does not."""
  try:
    link.symlink_to(target, target_is_directory=True)
  except OSError:
    if not IS_WINDOWS:
      raise
    make_junction(link, target)


def make_junction(link: Path, target: Path) -> None:
  """A Windows junction: a reparse point on a directory, so it needs no symlink privilege."""
  subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def make_env(home: Path, state: Path | None = None) -> dict[str, str]:
  env = {key: value for key, value in os.environ.items() if not key.startswith("CLAUDE_")}
  env.pop("DSH_HOME", None)  # default-state tests use the fake home's .dsh unless they set DSH_HOME
  env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE="1", **{STATE_ENV: str(state or state_dir(home))})
  env["TRINO_GUARDRAIL_PROJECT_ROOT"] = PROJECT_ROOT
  if IS_WINDOWS:  # Path.home() reads USERPROFILE; HOMEDRIVE/HOMEPATH is the fallback other tools use
    drive, rest = os.path.splitdrive(str(home))
    env.update(HOMEDRIVE=drive, HOMEPATH=rest)
  return env


def default_state_env(home: Path) -> dict[str, str]:
  """make_env without the state seam: the adapter picks its own state dir, as it does under DSH."""
  env = make_env(home)
  del env[STATE_ENV]
  if IS_WINDOWS:  # keep any temp fallback out of the real user TEMP: tempfile.gettempdir() reads these
    scratch = home.parent / "temp"
    scratch.mkdir(parents=True, exist_ok=True)
    env.update(TMP=str(scratch), TEMP=str(scratch), TMPDIR=str(scratch))
  return env


def run_adapter(
  target: str, payload: object, home: Path, adapter: Path = ADAPTER, env: dict[str, str] | None = None,
  workdir: Path | None = None,
) -> Result:
  """`workdir` is the directory the adapter starts in, as DSH starts it; the caller's directory when None."""
  stdin = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
  argv = [sys.executable, str(adapter)] + ([target] if target else [])
  return subprocess.run(
    argv, input=stdin, capture_output=True, env=make_env(home) if env is None else env, cwd=workdir, timeout=60
  )


def run_claude_hook(
  name: str, payload: object, home: Path, env: dict[str, str] | None = None, workdir: Path | None = None
) -> Result:
  """The same hook with a Claude payload and no adapter: the reference the adapter must reproduce.

  `workdir` is the directory the hook process starts in; the caller's directory when None.
  """
  stdin = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
  return subprocess.run(
    [sys.executable, str(hook_script(name))], input=stdin,
    capture_output=True, env=make_env(home) if env is None else env, cwd=workdir, timeout=60,
  )


def pre(tool: str, tool_input: Payload, session: str = "sess-1", cwd: str = "/tmp/dsh-project") -> Payload:
  return {
    "session_id": session, "transcript_path": "", "cwd": cwd, "hook_event_name": "PreToolUse",
    "tool_name": tool, "tool_input": tool_input, "tool_use_id": "call-1",
  }


def post(tool: str, tool_input: Payload, response: str, session: str = "sess-1") -> Payload:
  return {**pre(tool, tool_input, session), "hook_event_name": "PostToolUse", "tool_response": response}


def outcome(result: Result) -> str:
  """'exit2', 'silent' (the hook decided nothing) or the permissionDecision it printed."""
  if result.returncode == 2:
    return "exit2"
  assert result.returncode == 0, result.stderr
  if not result.stdout.strip():
    return "silent"
  return str(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"])


def reason(result: Result) -> str:
  return str(json.loads(result.stdout)["hookSpecificOutput"].get("permissionDecisionReason", ""))


def load_hook(filename: str) -> ModuleType:
  spec = importlib.util.spec_from_file_location(filename[:-3].replace("-", "_"), HOOKS / filename)
  assert spec and spec.loader
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


@pytest.fixture
def home(tmp_path: Path) -> Path:
  path = tmp_path / "home"
  path.mkdir()
  return path


@pytest.fixture(params=CONFIG_SYSTEMS)
def system(request: pytest.FixtureRequest) -> str:
  return str(request.param)


@pytest.fixture
def broken_home(tmp_path: Path) -> Path:
  """A HOME that is a file: nothing can be created under it."""
  path = tmp_path / "home-is-a-file"
  path.write_text("x")
  return path


@pytest.fixture
def broken_state(tmp_path: Path) -> Path:
  """A state dir that cannot be created: its parent is a file."""
  blocker = tmp_path / "state-parent-is-a-file"
  blocker.write_text("x")
  return blocker / "state"


@pytest.fixture
def readonly_logs(home: Path) -> Iterator[Path]:
  """HOME/.claude/logs as DSH's hook sandbox leaves it: there, but nothing can be created in it."""
  logs = home / ".claude" / "logs"
  if IS_WINDOWS:
    logs.parent.mkdir(parents=True)
    logs.write_text("blocked")  # a file where the dir must be: creating a log under it fails too
    yield logs
    logs.unlink()
    return
  if IS_ROOT:
    pytest.skip("root ignores directory permissions")
  logs.mkdir(parents=True)
  logs.chmod(0o500)
  yield logs
  logs.chmod(0o700)


def log_entries(logs: Path) -> list[Path]:
  """Files the hook left in the logs path: none when the path is a blocker instead of a directory."""
  return list(logs.iterdir()) if logs.is_dir() else []


@pytest.fixture
def project(tmp_path: Path) -> Path:
  root = tmp_path / "project"
  root.mkdir()
  (root / "big.txt").write_text("line\n" * 400)
  (root / "small.txt").write_text("line\n" * 10)
  (root / "ruff.toml").write_text("line-length = 100\n")
  (root / "pyproject.toml").write_text(
    '[project]\ndependencies = ["requests==2.31.0"]\n\n[tool.ruff.lint]\nselect = ["E", "F"]\n'
  )
  return root


@pytest.fixture
def stub_hooks(tmp_path: Path) -> Path:
  """A copy of the adapter in an otherwise empty hooks dir: the hook scripts are whatever a test puts there."""
  directory = tmp_path / "stub-hooks"
  directory.mkdir()
  shutil.copy(ADAPTER, directory / ADAPTER.name)
  return directory


def put_hook(directory: Path, name: str, source: str) -> None:
  (directory / f"{name}.py").write_text(source, encoding="utf-8")


def run_stub(stub_hooks: Path, target: str, payload: object, home: Path) -> Result:
  return run_adapter(target, payload, home, stub_hooks / ADAPTER.name)


@pytest.fixture
def trino_adapter(tmp_path: Path) -> Path:
  """The adapter with trino-guardrail.py beside it, as installed: the repository keeps them apart."""
  if TRINO_SCRIPT.parent == HOOKS:
    return ADAPTER
  directory = tmp_path / "trino-hooks"
  directory.mkdir()
  shutil.copy(ADAPTER, directory / ADAPTER.name)
  shutil.copy(TRINO_SCRIPT, directory / TRINO_SCRIPT.name)
  return directory / ADAPTER.name


ECHO_HOOK = "import sys\nsys.stdout.write(sys.stdin.read())\n"
READ_CALL = pre("read", {"file_path": "/x"})


# --- the real hooks through the adapter: the same decision and output as the Claude hook ---

@dataclass(frozen=True)
class HookCase:
  name: str
  target: str
  dsh_tool: str
  claude_tool: str
  tool_input: Callable[[Path], Payload]
  expected: str


def read_case(name: str, extra: Payload, expected: str, file: str = "big.txt") -> HookCase:
  return HookCase(name, "check-file-size", "read", "Read", lambda p: {"file_path": str(p / file), **extra}, expected)


def edit_case(name: str, file: str, old: str, new: str, expected: str) -> HookCase:
  edit = {"old_string": old, "new_string": new}
  return HookCase(name, "config-protection", "edit", "Edit", lambda p: {"file_path": str(p / file), **edit}, expected)


def trino_case(name: str, tool: str, query: str) -> Any:  # pytest.param не имеет публичного типа
  case = HookCase(name, "trino-guardrail", tool, tool, lambda p: {"query": query}, "deny")
  return pytest.param(case, marks=needs_trino, id=name)


HOOK_CASES = [
  read_case("read-big", {}, "deny"),
  read_case("read-big-limit", {"limit": 50}, "silent"),
  read_case("read-big-limit-over-threshold", {"limit": 351}, "silent"),
  read_case("read-big-limit-at-threshold", {"limit": 350}, "silent"),
  read_case("read-big-offset", {"offset": 10}, "silent"),
  read_case("read-small", {}, "silent", file="small.txt"),
  edit_case("edit-ruff-toml", "ruff.toml", "100", "200", "deny"),
  edit_case("edit-pyproject-tool-section", "pyproject.toml", '["E", "F"]', '["E"]', "deny"),
  edit_case("edit-pyproject-dependency", "pyproject.toml", "2.31.0", "2.32.0", "allow"),
  edit_case("edit-unprotected-file", "small.txt", "line", "row", "allow"),
  HookCase(
    "write-ruff-toml", "config-protection", "write", "Write",
    lambda p: {"file_path": str(p / "ruff.toml"), "content": "line-length = 200\n"}, "deny",
  ),
  HookCase(
    "write-new-config", "config-protection", "write", "Write",
    lambda p: {"file_path": str(p / "fresh" / "ruff.toml"), "content": "x = 1\n"}, "allow",
  ),
  # The shipped hook only scopes Trino to the configured project (the query-level DDL/DML guard lives in that
  # repo's own hook), so outside it a SELECT is refused as firmly as a DROP.
  trino_case("trino-ddl-outside-project", "mcp__trino__execute_query", "DROP TABLE ic.prod.events"),
  trino_case("trino-select-outside-project", "mcp__trino__explain_query", "SELECT 1"),
]


@pytest.mark.parametrize(
  "case", HOOK_CASES, ids=lambda case: case.name if isinstance(case, HookCase) else None
)
def test_hook_decision_and_output_match_the_claude_hook(
  case: HookCase, home: Path, project: Path, request: pytest.FixtureRequest
) -> None:
  tool_input = case.tool_input(project)
  adapter = request.getfixturevalue("trino_adapter") if case.target == "trino-guardrail" else ADAPTER
  adapted = run_adapter(case.target, pre(case.dsh_tool, tool_input), home, adapter)
  reference = run_claude_hook(case.target, pre(case.claude_tool, tool_input), home)
  assert outcome(adapted) == case.expected, adapted.stdout
  assert adapted.returncode == reference.returncode
  assert adapted.stdout == reference.stdout
  assert adapted.stderr == reference.stderr


def test_deny_reasons_name_what_was_blocked(home: Path, project: Path) -> None:
  big = reason(run_adapter("check-file-size", pre("read", {"file_path": str(project / "big.txt")}), home))
  assert "big.txt" in big and "400" in big
  ruff = {"file_path": str(project / "ruff.toml"), "old_string": "100", "new_string": "9"}
  assert "ruff.toml" in reason(run_adapter("config-protection", pre("edit", ruff), home))
  mixed = {"file_path": str(project / "pyproject.toml"), "old_string": '["E", "F"]', "new_string": '["E"]'}
  assert "tool.ruff.lint" in reason(run_adapter("config-protection", pre("edit", mixed), home))


@needs_trino
@pytest.mark.parametrize("query", ["SELECT 1", "DROP TABLE ic.prod.events"])  # DDL too: see HOOK_CASES comment
@pytest.mark.parametrize("cwd", [PROJECT_ROOT, PROJECT_ROOT + "/.claude/worktrees/some-branch"])
def test_trino_hook_defers_inside_project_root(cwd: str, query: str, home: Path, trino_adapter: Path) -> None:
  call = pre("mcp__trino__execute_query", {"query": query}, cwd=cwd)
  assert outcome(run_adapter("trino-guardrail", call, home, trino_adapter)) == "silent"


@needs_trino
@pytest.mark.parametrize("override", [{}, {"TRINO_GUARDRAIL_PROJECT_ROOT": ""}], ids=["unset", "empty"])
def test_trino_hook_fails_closed_without_a_project_root(
  override: dict[str, str], home: Path, trino_adapter: Path
) -> None:
  env = {key: value for key, value in make_env(home).items() if key != "TRINO_GUARDRAIL_PROJECT_ROOT"}
  call = pre("mcp__trino__execute_query", {"query": "SELECT 1"}, cwd=PROJECT_ROOT)
  result = run_adapter("trino-guardrail", call, home, trino_adapter, env={**env, **override})
  assert outcome(result) == "deny"
  assert "TRINO_GUARDRAIL_PROJECT_ROOT" in reason(result)


# --- check-file-size run directly, as Claude runs it: no decision unless it blocks ---

def read_hook(tool_input: Payload, home: Path, env: dict[str, str] | None = None, cwd: Path | None = None) -> Result:
  """`cwd` is the working directory the payload names; the default of pre() holds none of the test files."""
  payload = pre("Read", tool_input) if cwd is None else pre("Read", tool_input, cwd=str(cwd))
  return run_claude_hook("check-file-size", payload, home, env)


def guardrail_log(home: Path) -> list[Payload]:
  path = home / ".claude" / "logs" / "file-read-guardrail.jsonl"
  return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


SILENT_READS: dict[str, Callable[[Path], Payload]] = {
  "not-a-read-call": lambda p: pre("Write", {"file_path": str(p / "big.txt")}),
  "no-file-path": lambda p: pre("Read", {}),
  "missing-file": lambda p: pre("Read", {"file_path": str(p / "nope.txt")}),
  "directory": lambda p: pre("Read", {"file_path": str(p)}),
  "under-threshold": lambda p: pre("Read", {"file_path": str(p / "small.txt")}),
}


@pytest.mark.parametrize("name", SILENT_READS)
def test_the_read_hook_decides_nothing_when_there_is_nothing_to_block(name: str, home: Path, project: Path) -> None:
  result = run_claude_hook("check-file-size", SILENT_READS[name](project), home)
  assert (result.returncode, result.stdout) == (0, b"")


@pytest.mark.parametrize("name,extra", [("scan.png", {}), ("doc.pdf", {"pages": "1-3"})])
def test_the_read_hook_ignores_opaque_formats(name: str, extra: Payload, home: Path, tmp_path: Path) -> None:
  opaque = tmp_path / name
  opaque.write_text("line\n" * 400)
  assert read_hook({"file_path": str(opaque), **extra}, home).stdout == b""


@pytest.mark.parametrize("fields,expected", [
  ({"agent_id": "a-1", "agent_type": "code-writer-t2"}, "silent"),
  ({"agent_type": "reviewer"}, "deny"),  # a main session started with --agent has agent_type too
  ({"agent_id": ""}, "deny"),
], ids=["subagent", "agent-type-only", "empty-agent-id"])
def test_the_read_hook_blocks_only_the_main_agent(
  fields: Payload, expected: str, home: Path, project: Path
) -> None:
  payload = {**pre("Read", {"file_path": str(project / "big.txt")}), **fields}
  assert outcome(run_claude_hook("check-file-size", payload, home)) == expected


# Claude sends UTF-8 with the characters unescaped; Python on Windows reads text stdin in the ANSI code page
def test_the_read_hook_denies_a_non_ascii_path_sent_as_utf_8(home: Path, tmp_path: Path) -> None:
  file = tmp_path / "Проект" / "отчёт.txt"
  file.parent.mkdir()
  file.write_text("line\n" * 400)
  stdin = json.dumps(pre("Read", {"file_path": str(file)}), ensure_ascii=False).encode("utf-8")
  env = {**make_env(home), "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1251"}  # the same trap on any OS
  result = run_claude_hook("check-file-size", stdin, home, env)
  assert outcome(result) == "deny"
  assert str(file) in reason(result)
  assert guardrail_log(home)[-1]["file_path"] == str(file)


# big.txt has 400 lines and the threshold is 350: a positive offset or limit is a range, and a range always passes
@pytest.mark.parametrize("extra,expected", [
  ({"limit": 99999}, "silent"), ({"limit": 351}, "silent"),
  ({"offset": 10}, "silent"), ({"offset": 50}, "silent"), ({"offset": 5000}, "silent"),
  ({"offset": 100, "limit": 300}, "silent"),
  ({"pages": "1-3"}, "deny"),  # pages is for PDFs: it does not exempt a text file
  # a limit or offset that is not a positive integer counts as not set; a bool is not an integer here
  ({"limit": 0}, "deny"), ({"limit": -1}, "deny"), ({"limit": "50"}, "deny"), ({"limit": 50.5}, "deny"),
  ({"limit": True}, "deny"), ({"offset": 0}, "deny"), ({"offset": -5}, "deny"), ({"offset": True}, "deny"),
  ({"limit": 50, "offset": 0}, "silent"),  # a bad offset does not cancel a good limit
  ({"offset": 100, "limit": 0}, "silent"),  # and a bad limit does not cancel a good offset
])
def test_the_read_hook_lets_every_read_of_a_range_pass(
  extra: Payload, expected: str, home: Path, project: Path
) -> None:
  assert outcome(read_hook({"file_path": str(project / "big.txt"), **extra}, home)) == expected


def test_the_read_hook_takes_the_threshold_from_the_environment(home: Path, project: Path) -> None:
  env = {**make_env(home), "CLAUDE_READ_LINE_LIMIT": "5"}  # small.txt has 10 lines
  small = str(project / "small.txt")
  extras: list[Payload] = [{}, {"limit": 6}]
  results = [read_hook({"file_path": small, **extra}, home, env) for extra in extras]
  assert [outcome(result) for result in results] == ["deny", "silent"]
  assert "порог 5" in reason(results[0])


# The whole file counts, even over the 2000 lines that one Read call returns; a file at the threshold passes
@pytest.mark.parametrize("lines,threshold,expected", [
  (2500, "2200", "deny"), (350, "350", "silent"), (351, "350", "deny"),
], ids=["over-the-read-cap", "at-threshold", "one-over"])
def test_the_read_hook_compares_the_whole_file_with_the_threshold(
  lines: int, threshold: str, expected: str, home: Path, tmp_path: Path
) -> None:
  file = tmp_path / "sized.txt"
  file.write_text("line\n" * lines)
  env = {**make_env(home), "CLAUDE_READ_LINE_LIMIT": threshold}
  assert outcome(read_hook({"file_path": str(file)}, home, env)) == expected


# 150 lines: a threshold the hook accepts denies it, a rejected one falls back to 350 and lets it pass.
@pytest.mark.parametrize("value,expected", [
  ("100", "порог 100"), (" 100 ", "порог 100"), ("0", "порог 0"),
  ("+100", None), ("1_000", None), ("-5", None), ("abc", None), ("", None), ("1e2", None),
  ("١٠٠", None),  # Arabic-Indic digits: int() takes them, the JS port does not
])
def test_the_read_threshold_is_ascii_digits_with_optional_whitespace(
  value: str, expected: str | None, home: Path, tmp_path: Path
) -> None:
  file = tmp_path / "s150.txt"
  file.write_text("line\n" * 150)
  result = read_hook({"file_path": str(file)}, home, {**make_env(home), "CLAUDE_READ_LINE_LIMIT": value})
  if expected is None:
    assert outcome(result) == "silent"
  else:
    assert expected in reason(result)


def test_the_read_hook_denial_says_what_was_blocked_and_who_reads_it_instead(home: Path, project: Path) -> None:
  path = str(project / "big.txt")
  text = reason(read_hook({"file_path": path}, home))
  assert path in text and "400 строк" in text and "порог 350" in text
  assert "Agent" in text and "subagent_type=bulk-reader" in text and "вопрос" in text
  assert "Read с offset/limit" in text
  assert "частями" not in text


def outline_of(text: str) -> list[str]:
  """The outline part of a denial: its `L<n>: ...` entries and the marker of the cut ones."""
  return [line for line in text.splitlines() if re.match(r"L\d+: |… ещё ", line)]


def outline_after_deny(name: str, content: str | bytes, home: Path, tmp_path: Path) -> list[str]:
  """The outline of a file in `tmp_path`, read in a session whose working directory is `tmp_path`."""
  file = tmp_path / name
  file.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
  return outline_of(reason(read_hook({"file_path": str(file)}, home, cwd=tmp_path)))


def over_threshold(lines: list[str]) -> str:
  """The lines, then enough filler for the file to pass the 350-line threshold."""
  return "\n".join(lines + ["filler"] * 400) + "\n"


MD_DOC = [
  "# Title", "", "intro", "```bash", "# a comment in a fence, not a heading", "```",  # 1-6
  "## Section", "#hashtag is not a heading", "    # indented code, not a heading",  # 7-9
  "~~~", "### inside a tilde fence", "~~~", "### Subsection",  # 10-13
  "````markdown", "```", "# inside a nested fence", "```", "# still inside the outer fence", "````",  # 14-19
  "## After the fences",  # 20
]
PY_SRC = [
  "import os", "", "class Foo:", "  def bar(self):", "    return 1", "",  # 1-6
  "async def fetch(url):", "  return url", "# def commented():", "x = 'class Z'", "definitely = 1",  # 7-11
]
GD_SRC = [
  "extends Node", "class_name Player", "signal died(reason)", "var hp := 10", "",  # 1-5
  "func _ready() -> void:", '\tprint("func in a string")', "static func make() -> Player:",  # 6-8
  "\treturn Player.new()", "class Inner:", "\tfunc nested():", "\t\tpass", "# func commented()", "funcy = 1",  # 9-14
]
CS_SRC = [
  "using System;", "namespace Demo", "{", "    public class Player : MonoBehaviour", "    {",  # 1-5
  "        private int hp = Compute(1);", "        public int Hp { get; set; }",  # 6-7
  "        [SerializeField] private float speed;", "        public Player(int hp)", "        {",  # 8-10
  "            Init(hp);", "        }", "        public static async Task<int> LoadAsync(string path)",  # 11-13
  "        {", "            var x = new Foo(path);", "            return await Task.Run(() => 1);",  # 14-16
  "        }",  # 17
  "        private void Tick();", "        protected override void Update() { Run(); }",  # 18-19
  "        public T Get<T>(int id) where T : class", "        internal enum State { Idle }",  # 20-21
  "        public record Point(int X, int Y);", "        public int Twice(int x) => x * 2;",  # 22-23
  "        if (hp > 0)", "    }", "    interface IThing { void Do(); }", "    struct Pair", "}",  # 24-28
]
JS_SRC = [
  'import x from "y";', "export const a = 1;", "export default function main() {}",  # 1-3
  "function helper() {}", "async function load() {}", "class Foo {}",  # 4-6
  'describe("suite", () => {', '  it("works", () => {});', '  test.only("focus", () => {});',  # 7-9
  '  it.skip("later", () => {});', "  const item = it(1);", "  items(1);",  # 10-12
  "  // function commented() {}", "  functional();", "export interface Opts {}",  # 13-15
  "exports.x = 1;", "abstract class Base {}",  # 16-17
  "  class: failureClass,", "  function: { name },", "  export: true,",  # 18-20: object keys, not declarations
]
JS_OUTLINE = [
  "L2: export const a = 1;", "L3: export default function main() {}", "L4: function helper() {}",
  "L5: async function load() {}", "L6: class Foo {}", 'L7: describe("suite", () => {',
  'L8: it("works", () => {});', 'L9: test.only("focus", () => {});', 'L10: it.skip("later", () => {});',
  "L15: export interface Opts {}", "L17: abstract class Base {}",
]
OUTLINE_CASES = [
  pytest.param("doc.md", MD_DOC, [
    "L1: # Title", "L7: ## Section", "L13: ### Subsection", "L20: ## After the fences",
  ], id="markdown"),
  pytest.param("app.py", PY_SRC, ["L3: class Foo:", "L4: def bar(self):", "L7: async def fetch(url):"], id="python"),
  pytest.param("player.gd", GD_SRC, [
    "L2: class_name Player", "L3: signal died(reason)", "L6: func _ready() -> void:",
    "L8: static func make() -> Player:", "L10: class Inner:", "L11: func nested():",
  ], id="gdscript"),
  pytest.param("Player.cs", CS_SRC, [
    "L4: public class Player : MonoBehaviour", "L9: public Player(int hp)",
    "L13: public static async Task<int> LoadAsync(string path)", "L19: protected override void Update() { Run(); }",
    "L20: public T Get<T>(int id) where T : class", "L21: internal enum State { Idle }",
    "L22: public record Point(int X, int Y);", "L26: interface IThing { void Do(); }", "L27: struct Pair",
  ], id="csharp"),
  *[pytest.param(f"app{e}", JS_SRC, JS_OUTLINE, id=e[1:]) for e in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")],
]


@pytest.mark.parametrize("name,source,expected", OUTLINE_CASES)
def test_the_denial_outlines_the_symbols_of_the_file_by_line_number(
  name: str, source: list[str], expected: list[str], home: Path, tmp_path: Path
) -> None:
  assert outline_after_deny(name, over_threshold(source), home, tmp_path) == expected


def test_an_outline_entry_is_cut_to_120_characters(home: Path, tmp_path: Path) -> None:
  assert outline_after_deny("long.md", over_threshold(["# " + "x" * 200]), home, tmp_path) == ["L1: # " + "x" * 118]


def test_the_outline_stops_at_sixty_entries_and_counts_the_rest(home: Path, tmp_path: Path) -> None:
  sixty = outline_after_deny("sixty.md", over_threshold([f"# h{n}" for n in range(1, 61)]), home, tmp_path)
  assert len(sixty) == 60 and sixty[-1] == "L60: # h60"
  seventy = outline_after_deny("seventy.md", over_threshold([f"# h{n}" for n in range(1, 71)]), home, tmp_path)
  assert len(seventy) == 61 and seventy[0] == "L1: # h1" and seventy[59] == "L60: # h60"
  assert seventy[60] == "… ещё 10 символов не показано"


@pytest.mark.parametrize("name,source", [("notes.txt", ["def foo():"]), ("plain.md", ["just text"])])
def test_the_denial_has_no_outline_when_there_is_nothing_to_list(
  name: str, source: list[str], home: Path, tmp_path: Path
) -> None:
  file = tmp_path / name
  file.write_text(over_threshold(source))
  text = reason(read_hook({"file_path": str(file)}, home, cwd=tmp_path))
  assert "Структура" not in text and outline_of(text) == []


# One sample path for each rule that the hook mirrors. The coverage test below checks that each rule has one.
SAMPLE_PATH_BY_RULE = {
  "Read(.env)": ".env",
  "Read(.env.*)": ".env.py",
  "Read(**/secrets/**)": "secrets/keys.py",
}


# The hook runs before the permission rules, so its outline must not quote a file those rules close to Read.
@pytest.mark.parametrize("name", [
  *SAMPLE_PATH_BY_RULE.values(), "Secrets/keys.py", "a/secrets/b/keys.py", ".ENV.py",  # case and depth variants
])
def test_the_denial_has_no_outline_for_paths_the_settings_close_to_read(name: str, home: Path, tmp_path: Path) -> None:
  file = tmp_path / name
  file.parent.mkdir(parents=True, exist_ok=True)
  file.write_text(over_threshold(["def leak():", "# not for the model"]))
  text = reason(read_hook({"file_path": str(file)}, home, cwd=tmp_path))
  assert "402 строк" in text and "Структура" not in text and outline_of(text) == []  # still denied, no outline


# The hook's outline exclusion is a hand-made copy of the global Read deny rules: a new rule there must fail here.
def test_the_outline_exclusion_mirrors_every_read_deny_rule_of_the_global_settings(system: str) -> None:
  deny = json.loads(system_file(system, "settings.json").read_text(encoding="utf-8"))["permissions"]["deny"]
  mirrored = load_hook("check-file-size.py").MIRRORED_READ_DENY_RULES
  assert [rule for rule in deny if rule.partition("(")[0] == "Read" and rule not in mirrored] == []


# Fails when a mirrored rule has no sample path, or a sample path has no mirrored rule.
def test_the_sample_paths_cover_exactly_the_rules_the_settings_close_to_read() -> None:
  assert set(SAMPLE_PATH_BY_RULE) == set(load_hook("check-file-size.py").MIRRORED_READ_DENY_RULES)


# A sample that its own rule does not match would let the outline test pass without testing that rule.
@pytest.mark.parametrize("rule,sample", SAMPLE_PATH_BY_RULE.items())
def test_each_sample_path_matches_the_glob_of_its_rule(rule: str, sample: str) -> None:
  glob = rule.removeprefix("Read(").removesuffix(")")
  assert fnmatch(sample, glob) or fnmatch("/" + sample, glob)


# The OpenCode port keeps its own copy of the rules as an object: it must say the same as the Python tuple.
# Read guard есть только в плагине macOS: в репозитории берётся он, на любой машине.
OPENCODE_PLUGIN = (REPO / "macos" if IN_REPO else REPO) / ".config" / "opencode" / "plugins" / "claude-hooks.js"


def test_the_opencode_port_mirrors_the_same_read_deny_rules_as_the_hook() -> None:
  text = OPENCODE_PLUGIN.read_text(encoding="utf-8") if IN_REPO or OPENCODE_PLUGIN.is_file() else ""
  if not IN_REPO and "MIRRORED_READ_DENY_RULES" not in text:
    pytest.skip("no installed OpenCode plugin with a read guard: the Windows plugin has none")
  found = re.search(r"MIRRORED_READ_DENY_RULES\s*=\s*\{([^}]*)\}", text)
  assert found, "MIRRORED_READ_DENY_RULES object not found in claude-hooks.js"
  fields = dict(re.findall(r'(\w+)\s*:\s*"([^"]*)"', found.group(1)))
  assert set(fields) == {"fileName", "fileNamePrefix", "dirName"}
  js_rules = {f"Read({fields['fileName']})", f"Read({fields['fileNamePrefix']}*)", f"Read(**/{fields['dirName']}/**)"}
  assert js_rules == set(load_hook("check-file-size.py").MIRRORED_READ_DENY_RULES)


HINT = "Оглавления нет: файл вне рабочей папки сессии."


def test_the_denial_says_why_a_file_outside_the_working_directory_has_no_outline(home: Path, tmp_path: Path) -> None:
  session = tmp_path / "session"
  session.mkdir()
  text = denial(doc_at(tmp_path / "elsewhere" / "doc.py"), home, session)
  assert "402 строк" in text and outline_of(text) == [] and text.endswith("\n\n" + HINT)


def test_the_denial_has_no_hint_inside_the_working_directory(home: Path, tmp_path: Path) -> None:
  text = denial(doc_at(tmp_path / "doc.md"), home, tmp_path)
  assert outline_of(text) == DOC_OUTLINE and HINT not in text
  bare = tmp_path / "bare.py"  # inside, but no symbols: no outline for another reason, so no hint
  bare.write_text("x = 1\n" * 400)
  assert HINT not in denial(bare, home, tmp_path)


@pytest.mark.parametrize("name", [*SAMPLE_PATH_BY_RULE.values(), "Secrets/keys.py"])
def test_the_denial_has_no_hint_outside_the_working_directory_for_a_closed_path(
  name: str, home: Path, tmp_path: Path
) -> None:
  session = tmp_path / "session"
  session.mkdir()
  file = tmp_path / "elsewhere" / name
  file.parent.mkdir(parents=True)
  file.write_text(DOC)
  assert HINT not in denial(file, home, session)


def test_the_denial_has_no_hint_for_an_extension_without_an_outline(home: Path, tmp_path: Path) -> None:
  session = tmp_path / "session"
  session.mkdir()
  file = tmp_path / "elsewhere" / "data.txt"
  file.parent.mkdir()
  file.write_text(DOC)
  assert HINT not in denial(file, home, session)


def test_the_denial_has_no_hint_when_the_working_directory_cannot_be_found(home: Path, tmp_path: Path) -> None:
  # Not a path: the outline fails, it is not "outside", so the hint would be a wrong reason.
  assert HINT not in denial_from(tmp_path, doc_at(tmp_path / "doc.py"), home, {"cwd": 5})


def test_the_denial_has_no_outline_behind_a_link_into_a_closed_path(home: Path, tmp_path: Path) -> None:
  target = tmp_path / "secrets" / "keys.py"
  target.parent.mkdir()
  target.write_text(over_threshold(["def leak():"]))
  link = tmp_path / "docs.py"
  link.symlink_to(target)
  text = reason(read_hook({"file_path": str(link)}, home, cwd=tmp_path))
  assert "Структура" not in text and outline_of(text) == []


@pytest.mark.parametrize("name,content,expected", [
  pytest.param("blob.py", b"def ok():\n" + b"\xff\xfe\x00\x01\n" * 400, ["L1: def ok():"], id="not-utf8-with-nul"),
  pytest.param("huge.md", b"# " + b"x" * 5_000_000 + b"\n" + b"filler\n" * 400, ["L1: # " + "x" * 118], id="5mb-line"),
  pytest.param("bom.md", b"\xef\xbb\xbf# Title\r\n" + b"filler\r\n" * 400, ["L1: # Title"], id="bom-and-crlf"),
])
def test_the_outline_survives_binary_huge_line_and_bom_files(
  name: str, content: bytes, expected: list[str], home: Path, tmp_path: Path
) -> None:
  assert outline_after_deny(name, content, home, tmp_path) == expected


DOC = over_threshold(["# Title", "## Section"])  # 402 lines
DOC_OUTLINE = ["L1: # Title", "L2: ## Section"]


def doc_at(path: Path) -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(DOC)
  return path


def test_a_failing_outline_is_empty_so_the_denial_still_happens(tmp_path: Path) -> None:
  # The CLI has no way to make the outline read fail after the line count worked, so this one goes in-process.
  hook = load_hook("check-file-size.py")
  folder = tmp_path / "notes.md"
  folder.mkdir()
  # The control: a readable file in the same working directory has an outline, so the empty one below comes from the read.
  assert hook.build_outline(doc_at(tmp_path / "doc.md"), str(tmp_path)) == "\n".join(DOC_OUTLINE)
  assert hook.build_outline(folder, str(tmp_path)) == ""


# --- the outline only for a file inside the working directory of the session ---
# The hook runs before the permission prompt, and the prompt is how the user opens a file outside the working directory.
# An outline there would show the structure of the file before the user answers. Only the outline goes: the denial stays.

def denial(file: Path, home: Path, cwd: Path) -> str:
  return reason(read_hook({"file_path": str(file)}, home, cwd=cwd))


def test_the_denial_outlines_a_file_deep_inside_the_working_directory(home: Path, tmp_path: Path) -> None:
  session = tmp_path / "session"
  assert outline_of(denial(doc_at(session / "docs" / "deep" / "doc.md"), home, session)) == DOC_OUTLINE


@pytest.mark.parametrize("where", [
  pytest.param("elsewhere/doc.md", id="other-directory"),
  pytest.param("doc.md", id="parent-directory"),
  pytest.param("session-extra/doc.md", id="sibling-with-the-same-name-prefix"),  # not inside: /a/bc is not in /a/b
  pytest.param("session/../elsewhere/doc.md", id="dot-dot-out-of-the-directory"),  # starts with the directory, leaves it
])
def test_the_denial_has_no_outline_for_a_file_outside_the_working_directory(
  where: str, home: Path, tmp_path: Path
) -> None:
  session = tmp_path / "session"
  session.mkdir()
  text = denial(doc_at(tmp_path / where), home, session)
  assert "402 строк" in text and "порог 350" in text  # still denied
  assert "Структура" not in text and outline_of(text) == []
  assert guardrail_log(home)[-1]["decision"] == "deny"


@pytest.mark.parametrize("link", ["file-link.md", "dir-link/doc.md"], ids=["file-link", "dir-link"])
def test_a_link_in_the_working_directory_to_a_file_outside_it_gets_no_outline(
  link: str, home: Path, tmp_path: Path
) -> None:
  session = tmp_path / "session"
  session.mkdir()
  doc = doc_at(tmp_path / "elsewhere" / "doc.md")
  (session / "file-link.md").symlink_to(doc)
  (session / "dir-link").symlink_to(doc.parent)
  text = denial(session / link, home, session)
  assert "402 строк" in text and outline_of(text) == []


def test_a_link_outside_the_working_directory_to_a_file_inside_it_is_judged_by_the_real_path(
  home: Path, tmp_path: Path
) -> None:
  # The file is in the working directory, where the session reads without a prompt: its outline gives nothing away.
  session = tmp_path / "session"
  link = tmp_path / "elsewhere" / "link.md"
  link.parent.mkdir()
  link.symlink_to(doc_at(session / "doc.md"))
  assert outline_of(denial(link, home, session)) == DOC_OUTLINE


def test_the_working_directory_and_the_file_are_compared_by_their_real_paths(home: Path, tmp_path: Path) -> None:
  session = tmp_path / "session"
  doc = doc_at(session / "doc.md")
  alias = tmp_path / "alias"
  alias.symlink_to(session)
  assert outline_of(denial(doc, home, alias)) == DOC_OUTLINE  # the directory is named through a link
  assert outline_of(denial(alias / "doc.md", home, session)) == DOC_OUTLINE  # the file is named through a link


def swapped_case(path: Path) -> Path:
  return Path(str(path).swapcase())


@pytest.mark.skipif(sys.platform != "darwin", reason="letter case is ignored only on macOS (APFS)")
def test_a_file_named_in_another_letter_case_is_inside_the_working_directory_on_macos(
  home: Path, tmp_path: Path
) -> None:
  session = tmp_path / "session"
  doc = doc_at(session / "doc.md")
  if not swapped_case(doc).exists():
    pytest.skip("the temporary directory is case-sensitive")
  text = denial(swapped_case(doc), home, session)
  assert outline_of(text) == DOC_OUTLINE and HINT not in text
  assert outline_of(denial(doc, home, swapped_case(session))) == DOC_OUTLINE


# ß must not fold to ss, as casefold() would; the JS port uses toLowerCase()
@pytest.mark.parametrize("path,base,inside", [
  (Path("/a/Straße/doc.md"), Path("/a/STRASSE"), False),
  (Path("/a/Session/doc.md"), Path("/a/SESSION"), True),
])
def test_on_macos_letter_case_is_folded_without_expanding_sharp_s(
  monkeypatch: pytest.MonkeyPatch, path: Path, base: Path, inside: bool
) -> None:
  monkeypatch.setattr(sys, "platform", "darwin")
  assert load_hook("check-file-size.py").is_inside(path, base) == inside


def test_a_sibling_that_differs_from_the_working_directory_by_letters_and_a_suffix_stays_outside(
  home: Path, tmp_path: Path
) -> None:
  session = tmp_path / "session"
  session.mkdir()
  text = denial(doc_at(tmp_path / "SESSIONX" / "doc.md"), home, session)
  assert outline_of(text) == [] and text.endswith("\n\n" + HINT)


def test_the_filesystem_root_as_the_working_directory_holds_every_file(home: Path, tmp_path: Path) -> None:
  assert outline_of(denial(doc_at(tmp_path / "doc.md"), home, Path("/"))) == DOC_OUTLINE


def denial_from(workdir: Path, doc: Path, home: Path, cwd_field: Payload) -> str:
  """The denial of a read whose payload has no `cwd` but `cwd_field`, run by a hook process that starts in `workdir`."""
  payload = pre("Read", {"file_path": str(doc)})
  del payload["cwd"]
  payload.update(cwd_field)
  return reason(run_claude_hook("check-file-size", payload, home, workdir=workdir))


@pytest.mark.parametrize("cwd_field", [{}, {"cwd": None}, {"cwd": ""}], ids=["absent", "null", "empty"])
def test_without_a_cwd_in_the_payload_the_working_directory_is_the_one_of_the_hook_process(
  cwd_field: Payload, home: Path, tmp_path: Path
) -> None:
  session = tmp_path / "session"
  doc = doc_at(session / "doc.md")
  elsewhere = tmp_path / "elsewhere"
  elsewhere.mkdir()
  assert outline_of(denial_from(session, doc, home, cwd_field)) == DOC_OUTLINE
  text = denial_from(elsewhere, doc, home, cwd_field)
  assert "402 строк" in text and outline_of(text) == []


@pytest.mark.parametrize("junk", [5, ["/"]], ids=["number", "list"])
def test_a_cwd_that_is_not_a_path_costs_the_outline_not_the_denial(junk: object, home: Path, tmp_path: Path) -> None:
  doc = doc_at(tmp_path / "doc.md")  # inside the directory the hook process starts in, so a fallback would outline it
  text = denial_from(tmp_path, doc, home, {"cwd": junk})
  assert "402 строк" in text and outline_of(text) == []


@pytest.mark.skipif(IS_WINDOWS, reason="Windows locks a process working directory, so it cannot be removed")
def test_a_working_directory_that_cannot_be_found_costs_the_outline_not_the_denial(home: Path, tmp_path: Path) -> None:
  doc = doc_at(tmp_path / "doc.md")
  gone = tmp_path / "gone"
  gone.mkdir()
  payload = pre("Read", {"file_path": str(doc)})
  del payload["cwd"]
  # The hook process starts in `gone`, and the shell removes it first: os.getcwd() fails, as for a deleted session dir.
  script = 'cd "$1" && rmdir "$1" && exec "$2" "$3"'
  argv = ["sh", "-c", script, "sh", str(gone), sys.executable, str(HOOKS / "check-file-size.py")]
  result = subprocess.run(argv, input=json.dumps(payload).encode(), capture_output=True, env=make_env(home), timeout=60)
  text = reason(result)
  assert "402 строк" in text and outline_of(text) == []


def test_through_the_adapter_the_working_directory_is_the_payload_cwd_else_the_one_the_adapter_starts_in(
  home: Path, tmp_path: Path
) -> None:
  # DSH sends the session directory as `cwd` and starts the hook in it. The adapter has to leave both as they are.
  session = tmp_path / "session"
  doc = doc_at(session / "doc.md")
  elsewhere = tmp_path / "elsewhere"
  elsewhere.mkdir()
  payload = pre("read", {"file_path": str(doc)}, cwd=str(session))
  assert outline_of(reason(run_adapter("check-file-size", payload, home, workdir=elsewhere))) == DOC_OUTLINE
  del payload["cwd"]
  assert outline_of(reason(run_adapter("check-file-size", payload, home, workdir=session))) == DOC_OUTLINE


@pytest.mark.parametrize("stdin", [
  pytest.param(b"", id="empty"), pytest.param(b"not json", id="not-json"), pytest.param(b"[]", id="not-an-object"),
  pytest.param(json.dumps(pre("Read", {"file_path": 5})).encode(), id="file-path-is-not-a-string"),
])
def test_the_read_hook_fails_open_without_a_decision(stdin: bytes, home: Path) -> None:
  result = run_claude_hook("check-file-size", stdin, home)
  assert (result.returncode, result.stdout) == (0, b"")
  assert guardrail_log(home)[-1]["decision"] == "allow-on-error"


# --- payload translation, seen by a hook that echoes what it received ---

@pytest.mark.parametrize("dsh_tool,claude_tool", [
  ("read", "Read"), ("write", "Write"), ("edit", "Edit"), ("bash", "Bash"), ("grep", "Grep"),
  ("glob", "Glob"), ("skill", "Skill"), ("web_fetch", "WebFetch"), ("web_search", "WebSearch"),
  ("mcp__warehouse__execute_query", "mcp__warehouse__execute_query"), ("mcp__other__tool", "mcp__other__tool"),
])
def test_tool_names_are_translated_and_the_rest_of_the_payload_is_kept(
  dsh_tool: str, claude_tool: str, stub_hooks: Path, home: Path
) -> None:
  put_hook(stub_hooks, "check-file-size", ECHO_HOOK)
  payload = pre(dsh_tool, {"file_path": "/x", "offset": 3}, session="s-7", cwd="/work")
  result = run_stub(stub_hooks, "check-file-size", payload, home)
  assert result.returncode == 0, result.stderr
  assert json.loads(result.stdout) == {**payload, "tool_name": claude_tool}


@pytest.mark.parametrize("target", ["config-protection", "check-file-size"])
def test_an_unmapped_tool_is_an_adapter_failure_not_a_silent_allow(target: str, home: Path) -> None:
  result = run_adapter(target, pre("multi_edit", {"file_path": "/x"}), home)
  assert result.returncode == (2 if target in CLOSED_TARGETS else 0)
  assert b"multi_edit" in result.stderr and result.stdout == b""


@pytest.mark.parametrize("role", ROLES)
def test_a_role_tool_reaches_the_hook_as_an_agent_call(role: str, stub_hooks: Path, home: Path) -> None:
  put_hook(stub_hooks, "require-orchestration", ECHO_HOOK)
  tool_input = {"description": "short title", "prompt": "slice_id: s1\nbody", "run_in_background": True}
  result = run_stub(stub_hooks, "require-orchestration", pre(role, tool_input, session="sess-9"), home)
  seen = json.loads(result.stdout)
  transcript = state_dir(home) / "sess-9.jsonl"
  assert seen["tool_name"] == "Agent"
  assert seen["tool_input"] == {**tool_input, "subagent_type": role}
  assert seen["transcript_path"] == str(transcript)
  assert transcript.is_file() and transcript.read_text() == ""  # exists but empty: no doctrine yet


def test_the_generic_subagent_tool_reaches_the_hook_as_a_general_purpose_agent_call(
  stub_hooks: Path, home: Path
) -> None:
  put_hook(stub_hooks, "require-orchestration", ECHO_HOOK)
  tool_input = {
    "description": "short title", "prompt": "body", "provider": "p", "model": "m",
    "reasoning_effort": "high", "run_in_background": True,
  }
  result = run_stub(stub_hooks, "require-orchestration", pre(GENERIC_TOOL, tool_input, session="sess-9"), home)
  seen = json.loads(result.stdout)
  transcript = state_dir(home) / "sess-9.jsonl"
  assert seen["tool_name"] == "Agent"
  assert seen["tool_input"] == {**tool_input, "subagent_type": "general-purpose"}
  assert seen["transcript_path"] == str(transcript)
  assert transcript.is_file() and transcript.read_text() == ""


# --- require-orchestration over the synthetic per-session transcript ---

def role_call(role: str, prompt: str = "slice_id: dsh-hooks\ninvariant_paths: none - test\ndata_sample: n/a\nspec_check: n/a\ndivisible: no - test\nfails_when: n/a - test\ndo the work", session: str = "sess-1") -> Payload:
  return pre(role, {"description": "work", "prompt": prompt}, session=session)


def gate(home: Path, role: str, env: dict[str, str] | None = None, **kwargs: str) -> Result:
  return run_adapter("require-orchestration", role_call(role, **kwargs), home, env=env)


def load_doctrine(home: Path, session: str = "sess-1", skill: str = "task-orchestration") -> None:
  result = run_adapter("track-skill", pre("skill", {"name": skill}, session=session), home)
  assert (result.returncode, result.stdout) == (0, b"")


@pytest.mark.parametrize("role", GATED_ROLES)
def test_a_gated_role_is_denied_before_the_doctrine_is_loaded(role: str, home: Path) -> None:
  result = gate(home, role)
  assert outcome(result) == "deny"
  assert "task-orchestration" in reason(result)


@pytest.mark.parametrize("role", EXEMPT_ROLES)
def test_lookup_roles_and_reviewer_need_no_doctrine(role: str, home: Path) -> None:
  assert outcome(gate(home, role, prompt="look this up")) == "allow"


@pytest.mark.parametrize("role", GATED_ROLES)
def test_a_gated_role_passes_after_track_skill(role: str, home: Path) -> None:
  load_doctrine(home)
  assert outcome(gate(home, role)) == "allow"


@pytest.mark.parametrize("role", ["code-writer-t2", "code-writer-t3"])
def test_t2_t3_are_denied_without_the_brief_checklist(role: str, home: Path) -> None:
  load_doctrine(home)
  result = gate(home, role, prompt="slice_id: dsh-hooks\ndo the work")
  assert outcome(result) == "deny" and "invariant_paths" in reason(result)


@pytest.mark.parametrize("role", ["code-writer-t2", "code-writer-t3"])
def test_t2_t3_are_denied_without_fails_when(role: str, home: Path) -> None:
  load_doctrine(home)
  old_four = "slice_id: dsh-hooks\ninvariant_paths: none - test\ndata_sample: n/a\nspec_check: n/a\ndivisible: no - test\ndo the work"
  result = gate(home, role, prompt=old_four)
  assert outcome(result) == "deny" and "fails_when" in reason(result).split("Добавь")[0]


@pytest.mark.parametrize("role", ROLES)
def test_slice_id_is_required_only_from_the_slice_roles(role: str, home: Path) -> None:
  load_doctrine(home)
  result = gate(home, role, prompt="no slice line here")
  if role in SLICE_ROLES:
    assert outcome(result) == "deny" and "slice_id" in reason(result)
  else:
    assert outcome(result) == "allow"


def test_the_doctrine_is_per_session(home: Path) -> None:
  load_doctrine(home, session="parent")
  assert outcome(gate(home, "planner", session="parent")) == "allow"
  assert outcome(gate(home, "planner", session="child")) == "deny"


@pytest.mark.parametrize("skill,unlocks", [
  ("task-orchestration", True), ("plugin:task-orchestration", True),
  ("code-tier-assessment", False), ("task-orchestration-lite", False), ("", False),
])
def test_only_the_doctrine_skill_unlocks_delegation(skill: str, unlocks: bool, home: Path) -> None:
  load_doctrine(home, skill=skill)
  assert outcome(gate(home, "planner")) == ("allow" if unlocks else "deny")


def test_the_transcript_line_is_one_skill_loaded_recognizes(home: Path) -> None:
  hook = load_hook("require-orchestration.py")
  transcript = state_dir(home) / "sess-1.jsonl"
  gate(home, "planner")  # creates the empty file
  assert transcript.is_file() and hook.skill_loaded(transcript) is False
  load_doctrine(home)
  assert hook.skill_loaded(transcript) is True


def test_a_session_id_cannot_escape_the_state_dir(home: Path) -> None:
  load_doctrine(home, session="../../../../outside /x")
  created = [path for path in home.parent.rglob("*") if path.is_file()]
  assert [path.parent for path in created] == [state_dir(home)]


def test_an_empty_session_id_still_gets_a_state_file(home: Path) -> None:
  load_doctrine(home, session="")
  assert [path.name for path in state_dir(home).iterdir()] == ["no-session.jsonl"]


# --- where the state lives: POSIX /tmp or the temp dir; on Windows the DSH home's .dsh/hooks-state ---

def test_the_gate_still_decides_while_the_logs_dir_is_unwritable(home: Path, readonly_logs: Path) -> None:
  assert outcome(gate(home, "planner")) == "deny"
  load_doctrine(home)
  assert outcome(gate(home, "planner")) == "allow"
  assert (state_dir(home) / "sess-1.jsonl").is_file()
  assert log_entries(readonly_logs) == []  # neither the state nor the transcript went under ~/.claude/logs


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX /tmp state dir; Windows uses the DSH home")
def test_the_default_state_dir_is_a_private_dir_under_tmp(home: Path) -> None:
  """No seam: /tmp/dsh-claude-state-<uid>, or the temp dir's twin of it when /tmp is closed to the process."""
  name = f"dsh-claude-state-{os.getuid()}"
  candidates = [Path("/tmp") / name, Path(tempfile.gettempdir()) / name]
  session = f"default-root-{uuid.uuid4().hex}"
  try:
    skill = pre("skill", {"name": "task-orchestration"}, session=session)
    result = run_adapter("track-skill", skill, home, env=default_state_env(home))
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    [directory] = {path for path in candidates if (path / f"{session}.jsonl").is_file()}
    info = directory.stat()
    assert info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700
    assert not (home / ".claude").exists()
  finally:
    for path in candidates:
      (path / f"{session}.jsonl").unlink(missing_ok=True)


@pytest.mark.skipif(not IS_WINDOWS, reason="the Windows state dir is under the user DSH home")
def test_the_default_state_dir_is_a_private_dir_under_the_dsh_home(home: Path) -> None:
  """No seam: ~/.dsh/hooks-state/dsh-claude-state-v2-<user>-<hash>, a real directory, not a link or a junction."""
  (home / ".dsh").mkdir()  # the DSH home exists in deployment; hooks-state below it does not yet
  session = f"default-root-{uuid.uuid4().hex}"
  skill = pre("skill", {"name": "task-orchestration"}, session=session)
  result = run_adapter("track-skill", skill, home, env=default_state_env(home))
  assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
  [state] = list((home / ".dsh" / "hooks-state").glob(f"dsh-claude-state-v2-*/{session}.jsonl"))
  info = state.parent.lstat()
  assert state.parent.name.startswith("dsh-claude-state-v2-") and len(state.parent.name) > len("dsh-claude-state-v2-")
  assert stat.S_ISDIR(info.st_mode) and not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
  assert not (home / ".claude").exists()


def icacls_sddl(path: Path, scratch: Path) -> str:
  """The DACL SDDL icacls writes to its UTF-16 /save file: locale-independent, with inherited ACE flags."""
  save = scratch / f"{uuid.uuid4().hex}.acl"
  subprocess.run(["icacls", str(path), "/save", str(save)], check=True, capture_output=True)
  lines = save.read_text(encoding="utf-16-le").lstrip("\ufeff").splitlines()
  return next(line for line in lines if line.startswith("D:"))


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows DACL inheritance")
def test_a_windows_state_dir_inherits_the_parent_acl(home: Path, tmp_path: Path) -> None:
  """0o700 on Windows makes os.mkdir set a protected DACL without the workspace SID; the state dir must inherit."""
  dsh_home = home / ".dsh"
  dsh_home.mkdir()
  grant = subprocess.run(["icacls", str(dsh_home), "/grant", "*S-1-1-0:(OI)(CI)F"], capture_output=True)
  assert grant.returncode == 0, grant.stdout + grant.stderr
  session = f"acl-{uuid.uuid4().hex}"
  skill = pre("skill", {"name": "task-orchestration"}, session=session)
  result = run_adapter("track-skill", skill, home, env=default_state_env(home))
  assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
  [state] = list((dsh_home / "hooks-state").glob(f"dsh-claude-state-v2-*/{session}.jsonl"))
  reference = dsh_home / "reference"
  reference.mkdir()
  state_sddl = icacls_sddl(state.parent, tmp_path)
  reference_sddl = icacls_sddl(reference, tmp_path)
  assert not state_sddl.startswith("D:P"), state_sddl  # auto-inherited, not a protected DACL
  assert ";;;WD)" in state_sddl, state_sddl  # inherited the Everyone ACE granted on .dsh
  assert state_sddl == reference_sddl


def old_windows_state_name(env: dict[str, str]) -> str:
  """The unversioned state dir name of the previous Windows build: its dirs may keep a protected DACL."""
  user = env.get("USERNAME") or env.get("USER") or ""
  safe = re.sub(r"[^A-Za-z0-9._-]", "_", user)[:32] or "user"
  seed = user or env.get("USERPROFILE") or env.get("HOME") or "user"
  return f"dsh-claude-state-{safe}-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows state dir migration")
def test_the_windows_state_dir_ignores_a_protected_unversioned_dir(home: Path, tmp_path: Path) -> None:
  env = default_state_env(home)
  hooks_state = home / ".dsh" / "hooks-state"
  hooks_state.mkdir(parents=True)
  stale = hooks_state / old_windows_state_name(env)
  os.mkdir(stale, 0o700)  # what the previous build created: protected DACL, no inherited ACEs
  stale_sddl = icacls_sddl(stale, tmp_path)
  assert stale_sddl.startswith("D:P"), stale_sddl
  session = f"migrate-{uuid.uuid4().hex}"
  result = run_adapter("track-skill", pre("skill", {"name": "task-orchestration"}, session=session), home, env=env)
  assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
  [state] = list(hooks_state.glob(f"dsh-claude-state-v2-*/{session}.jsonl"))
  fresh = state.parent
  assert fresh.name.startswith("dsh-claude-state-v2-") and fresh.name != stale.name
  reference = hooks_state / "reference"
  reference.mkdir()
  fresh_sddl = icacls_sddl(fresh, tmp_path)
  assert not fresh_sddl.startswith("D:P"), fresh_sddl
  assert fresh_sddl == icacls_sddl(reference, tmp_path)
  assert stale.exists() and list(stale.iterdir()) == []  # the old dir is neither reused nor silently deleted


@pytest.mark.skipif(not IS_WINDOWS, reason="the Windows state dir prefers DSH_HOME")
def test_the_windows_state_dir_prefers_dsh_home(home: Path, tmp_path: Path) -> None:
  dsh_home = tmp_path / "dsh-home"
  dsh_home.mkdir()
  env = default_state_env(home)
  env["DSH_HOME"] = str(dsh_home)
  session = f"dsh-home-{uuid.uuid4().hex}"
  result = run_adapter("track-skill", pre("skill", {"name": "task-orchestration"}, session=session), home, env=env)
  assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
  [state] = list((dsh_home / "hooks-state").glob(f"dsh-claude-state-v2-*/{session}.jsonl"))
  assert state.is_file()
  assert not (home / ".dsh").exists()


@pytest.mark.skipif(not IS_WINDOWS, reason="a junction exists only on Windows")
@pytest.mark.parametrize("junction_at", ["dsh", "hooks-state", "dsh-home"], ids=["dsh-dir", "hooks-state", "DSH_HOME"])
def test_a_windows_state_dir_rejects_a_junction_ancestor(
  junction_at: str, home: Path, tmp_path: Path
) -> None:
  elsewhere = tmp_path / "elsewhere"
  elsewhere.mkdir(mode=0o700)
  env = default_state_env(home)
  if junction_at == "dsh-home":
    dsh_home = tmp_path / "dsh-home-is-a-junction"
    env["DSH_HOME"] = str(dsh_home)
  else:
    dsh_home = home / ".dsh"
  if junction_at == "hooks-state":
    dsh_home.mkdir()
    junction = dsh_home / "hooks-state"
  else:
    junction = dsh_home
  make_junction(junction, elsewhere)
  result = run_adapter("require-orchestration", role_call("planner"), home, env=env)
  assert (result.returncode, result.stdout) == (2, b"")
  assert str(junction) in result.stderr.decode()
  assert list(elsewhere.iterdir()) == []  # nothing was created or written through the junction


@pytest.mark.skipif(not IS_WINDOWS, reason="a junction exists only on Windows")
def test_a_windows_state_dir_rejects_a_junction_in_the_home_path(home: Path, tmp_path: Path) -> None:
  alias = tmp_path / "home-is-a-junction"
  make_junction(alias, home)
  env = default_state_env(alias)
  result = run_adapter("require-orchestration", role_call("planner"), alias, env=env)
  assert (result.returncode, result.stdout) == (2, b"")
  assert str(alias) in result.stderr.decode()
  assert not (home / ".dsh").exists()


@pytest.mark.skipif(not IS_WINDOWS, reason="a junction exists only on Windows")
def test_a_junction_above_the_profile_does_not_block_the_gate(tmp_path: Path) -> None:
  real_users = tmp_path / "real-users"
  real_profile = real_users / "profile"
  real_profile.mkdir(parents=True)
  users = tmp_path / "users-is-a-junction"
  make_junction(users, real_users)
  profile = users / "profile"
  env = default_state_env(profile)
  session = f"above-home-{uuid.uuid4().hex}"
  denied = run_adapter("require-orchestration", role_call("planner", session=session), profile, env=env)
  assert outcome(denied) == "deny" and "task-orchestration" in reason(denied)
  loaded = run_adapter("track-skill", pre("skill", {"name": "task-orchestration"}, session=session), profile, env=env)
  assert (loaded.returncode, loaded.stdout, loaded.stderr) == (0, b"", b"")
  allowed = run_adapter("require-orchestration", role_call("planner", session=session), profile, env=env)
  assert outcome(allowed) == "allow"
  [state] = list((real_profile / ".dsh" / "hooks-state").glob(f"dsh-claude-state-v2-*/{session}.jsonl"))
  assert state.is_file()


@pytest.mark.skipif(not IS_WINDOWS, reason="the Windows state dir is under the user DSH home")
def test_the_windows_state_dir_name_separates_users(home: Path) -> None:
  for user in ("alice", "bob"):
    env = default_state_env(home)
    env["USERNAME"] = user
    skill = pre("skill", {"name": "task-orchestration"}, session=f"user-{user}")
    result = run_adapter("track-skill", skill, home, env=env)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
  assert len({path.parent.name for path in (home / ".dsh" / "hooks-state").glob("dsh-claude-state-v2-*/*.jsonl")}) == 2


@pytest.mark.skipif(not IS_WINDOWS, reason="the Windows state dir is under the user DSH home")
def test_the_windows_gate_denies_before_track_skill_and_allows_after(home: Path) -> None:
  env = default_state_env(home)
  session = f"windows-gate-{uuid.uuid4().hex}"
  denied = run_adapter("require-orchestration", role_call("planner", session=session), home, env=env)
  assert outcome(denied) == "deny" and "task-orchestration" in reason(denied)
  loaded = run_adapter("track-skill", pre("skill", {"name": "task-orchestration"}, session=session), home, env=env)
  assert (loaded.returncode, loaded.stdout, loaded.stderr) == (0, b"", b"")
  allowed = run_adapter("require-orchestration", role_call("planner", session=session), home, env=env)
  assert outcome(allowed) == "allow"
  [state] = list((home / ".dsh" / "hooks-state").glob(f"dsh-claude-state-v2-*/{session}.jsonl"))
  assert state.is_file()


@pytest.mark.skipif(not IS_WINDOWS, reason="the Windows state dir is under the user DSH home")
def test_the_windows_gate_denies_when_the_dsh_home_cannot_hold_state(home: Path) -> None:
  (home / ".dsh").write_text("blocked")
  result = run_adapter("require-orchestration", role_call("planner"), home, env=default_state_env(home))
  assert (result.returncode, result.stdout) == (2, b"")
  assert str(home / ".dsh") in result.stderr.decode()


def test_a_state_path_that_is_a_file_is_not_trusted(home: Path) -> None:
  state_dir(home).write_text("x")
  result = gate(home, "planner")
  assert (result.returncode, result.stdout) == (2, b"")
  assert str(state_dir(home)) in result.stderr.decode()


@pytest.mark.parametrize("role", GATED_ROLES + [GENERIC_TOOL])
def test_the_gate_denies_when_the_state_dir_cannot_be_created(role: str, home: Path, broken_state: Path) -> None:
  result = gate(home, role, env=make_env(home, broken_state))
  assert (result.returncode, result.stdout) == (2, b"")
  assert str(broken_state) in result.stderr.decode()


@pytest.mark.parametrize("role", EXEMPT_ROLES)
def test_roles_exempt_from_the_doctrine_still_pass_when_the_state_dir_cannot_be_created(
  role: str, home: Path, broken_state: Path
) -> None:
  assert outcome(gate(home, role, env=make_env(home, broken_state), prompt="look this up")) == "allow"


def test_the_kill_switch_lifts_the_denial_but_not_the_slice_gate(home: Path, broken_state: Path) -> None:
  env = {**make_env(home, broken_state), GATE_OFF_ENV: "0"}
  assert outcome(gate(home, "planner", env=env)) == "allow"
  no_slice = gate(home, "code-writer-t2", env=env, prompt="no slice line here")
  assert outcome(no_slice) == "deny" and "slice_id" in reason(no_slice)


def test_loading_the_skill_is_not_blocked_when_the_state_dir_cannot_be_created(home: Path, broken_state: Path) -> None:
  skill = pre("skill", {"name": "task-orchestration"})
  result = run_adapter("track-skill", skill, home, env=make_env(home, broken_state))
  assert (result.returncode, result.stdout) == (0, b"")
  assert str(broken_state) in result.stderr.decode()


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX mode bits and ownership are not Windows ACL checks")
def test_a_state_dir_open_to_others_is_not_trusted(home: Path) -> None:
  state_dir(home).mkdir()
  state_dir(home).chmod(0o755)
  result = gate(home, "planner")
  assert (result.returncode, result.stdout) == (2, b"")
  assert str(state_dir(home)) in result.stderr.decode()


def test_a_state_dir_that_is_a_symlink_is_not_followed(home: Path, tmp_path: Path) -> None:
  elsewhere = tmp_path / "elsewhere"
  elsewhere.mkdir(mode=0o700)
  make_dir_link(state_dir(home), elsewhere)
  assert gate(home, "planner").returncode == 2
  load_doctrine(home)  # not blocked, and writes nothing through the link
  assert list(elsewhere.iterdir()) == []


@pytest.mark.skipif(not IS_WINDOWS, reason="a junction exists only on Windows")
def test_a_windows_state_dir_that_is_a_junction_is_not_followed(home: Path, tmp_path: Path) -> None:
  elsewhere = tmp_path / "elsewhere"
  elsewhere.mkdir(mode=0o700)
  make_junction(state_dir(home), elsewhere)
  result = gate(home, "planner")
  assert (result.returncode, result.stdout) == (2, b"")
  assert str(state_dir(home)) in result.stderr.decode()
  load_doctrine(home)  # not blocked, and writes nothing through the junction
  assert list(elsewhere.iterdir()) == []


@pytest.mark.skipif(IS_ROOT, reason="root reads any file")
def test_an_unreadable_state_file_denies_instead_of_letting_the_hook_fail_open(home: Path) -> None:
  load_doctrine(home)
  transcript = state_dir(home) / "sess-1.jsonl"
  transcript.chmod(0)
  try:
    result = gate(home, "planner")
  finally:
    transcript.chmod(0o600)
  assert (result.returncode, result.stdout) == (2, b"")
  assert "sess-1.jsonl" in result.stderr.decode()


@pytest.mark.skipif(IS_WINDOWS, reason="the Windows state dir checks links and the user profile ACL, not st_uid")
def test_a_state_dir_of_another_user_is_not_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  # Through the CLI this needs a second account, so only the uid is faked; a root process would trust the dir otherwise.
  adapter = load_hook("dsh_adapter.py")
  directory = tmp_path / "state"
  adapter.private_dir(directory)
  stranger = os.getuid() + 1
  monkeypatch.setattr(adapter.os, "getuid", lambda: stranger)
  with pytest.raises(PermissionError, match="private directory"):
    adapter.private_dir(directory)


# DSH confines a hook with a Seatbelt profile: workspace-write mode denies every file write except under the project
# root, /tmp and the temp dir, read-only mode opens nothing (dsh-sandbox-local, dsh-sandbox writableRoots). The same
# profiles, applied here. They need a working sandbox-exec, which a process that is already sandboxed does not get.
SANDBOX_EXEC = shutil.which("sandbox-exec")


def seatbelt_usable() -> bool:
  if not SANDBOX_EXEC:
    return False
  probe = subprocess.run([SANDBOX_EXEC, "-p", "(version 1) (allow default)", "true"], capture_output=True)
  return probe.returncode == 0


needs_seatbelt = pytest.mark.skipif(not seatbelt_usable(), reason="sandbox-exec is missing or refuses to run")


def confine(*writable: Path) -> list[str]:
  """argv prefix that denies every file write but /dev/null and `writable`, spelled canonically as DSH grants them."""
  assert SANDBOX_EXEC
  grants = "".join(f' (subpath "{os.path.realpath(root)}")' for root in writable)
  profile = f'(version 1) (allow default) (deny file-write*) (allow file-write* (literal "/dev/null"){grants})'
  return [SANDBOX_EXEC, "-p", profile]


def run_confined(sandbox: list[str], target: str, payload: Payload, env: dict[str, str], cwd: Path) -> Result:
  argv = [*sandbox, sys.executable, str(ADAPTER), target]
  stdin = json.dumps(payload).encode("utf-8")
  return subprocess.run(argv, input=stdin, capture_output=True, env=env, cwd=cwd, timeout=60)


@needs_seatbelt
@pytest.mark.parametrize("open_dir", ["/tmp", "temp-dir"])
def test_the_gate_decides_under_the_dsh_hook_sandbox(open_dir: str, home: Path, tmp_path: Path) -> None:
  """HOME, hence ~/.claude/logs, is closed; the state must land in the one dir the profile opens besides the project."""
  workspace, temp_dir = tmp_path / "workspace", tmp_path / "temp-dir"
  workspace.mkdir()
  temp_dir.mkdir()
  name = f"dsh-claude-state-{os.getuid()}"
  env = default_state_env(home)
  if open_dir == "/tmp":
    sandbox, state = confine(workspace, Path("/tmp")), Path("/tmp") / name
  else:  # /tmp closed: the fallback is the temp dir of the process
    sandbox, state = confine(workspace, temp_dir), temp_dir / name
    env["TMPDIR"] = str(temp_dir)
  if subprocess.run([*sandbox, "mkdir", str(home / ".claude")], capture_output=True).returncode == 0:
    pytest.skip("the profile leaves HOME writable: the test tmp dir lies under /tmp")
  session = f"seatbelt-{uuid.uuid4().hex}"
  try:
    denied = run_confined(sandbox, "require-orchestration", role_call("planner", session=session), env, workspace)
    assert outcome(denied) == "deny" and "task-orchestration" in reason(denied)
    skill = pre("skill", {"name": "task-orchestration"}, session=session)
    loaded = run_confined(sandbox, "track-skill", skill, env, workspace)
    assert (loaded.returncode, loaded.stdout, loaded.stderr) == (0, b"", b"")
    allowed = run_confined(sandbox, "require-orchestration", role_call("planner", session=session), env, workspace)
    assert outcome(allowed) == "allow"
    assert (state / f"{session}.jsonl").is_file()
  finally:
    (state / f"{session}.jsonl").unlink(missing_ok=True)


@needs_seatbelt
def test_a_gated_role_is_denied_in_the_read_only_hook_sandbox_and_an_exempt_one_passes(
  home: Path, tmp_path: Path
) -> None:
  """Read-only mode opens no dir at all, not even a temp dir: the gate cannot keep state, and says where."""
  sandbox, env, session = confine(), default_state_env(home), f"seatbelt-{uuid.uuid4().hex}"
  gated = run_confined(sandbox, "require-orchestration", role_call("planner", session=session), env, tmp_path)
  assert (gated.returncode, gated.stdout) == (2, b"")
  assert f"/tmp/dsh-claude-state-{os.getuid()}" in gated.stderr.decode()
  exempt = role_call("reviewer", prompt="look this up", session=session)
  assert outcome(run_confined(sandbox, "require-orchestration", exempt, env, tmp_path)) == "allow"
  report = post("planner", {"prompt": "x"}, VALID_REPORT, session=session)
  logged_run = run_confined(sandbox, "log-run", report, env, tmp_path)  # nowhere to write: it must not block
  assert (logged_run.returncode, logged_run.stdout) == (0, b"")


# --- the role-less `subagent` tool: gated like a Claude Agent call with no subagent_type ---

CLAUDE_DOCTRINE_LOAD = json.dumps({
  "type": "assistant",
  "message": {"role": "assistant", "content": [
    {"type": "tool_use", "name": "Skill", "input": {"skill": "task-orchestration"}},
  ]},
}) + "\n"


def claude_agent_call(tool_input: Payload, transcript: Path, home: Path) -> Result:
  """A Claude `Agent` call straight into the hook, no adapter: the reference for `subagent`."""
  payload = {**pre("Agent", tool_input), "transcript_path": str(transcript)}
  return run_claude_hook("require-orchestration", payload, home)


@pytest.mark.parametrize("loaded,expected", [(False, "deny"), (True, "allow")])
def test_the_generic_subagent_tool_is_gated_like_an_untyped_claude_agent_call(
  loaded: bool, expected: str, home: Path, tmp_path: Path
) -> None:
  # No slice_id line: the Claude gate asks for one only from the slice roles, and general-purpose is not one.
  tool_input = {"description": "work", "prompt": "no slice line here"}
  transcript = tmp_path / "claude-transcript.jsonl"
  transcript.write_text(CLAUDE_DOCTRINE_LOAD if loaded else "")
  if loaded:
    load_doctrine(home)
  adapted = run_adapter("require-orchestration", pre(GENERIC_TOOL, tool_input), home)
  reference = claude_agent_call(tool_input, transcript, home)
  assert outcome(adapted) == expected, adapted.stdout
  assert adapted.returncode == reference.returncode
  assert adapted.stdout == reference.stdout
  assert adapted.stderr == reference.stderr


def test_the_generic_subagent_denial_names_general_purpose_and_the_doctrine(home: Path) -> None:
  text = reason(gate(home, GENERIC_TOOL))
  assert "subagent_type=general-purpose" in text and "task-orchestration" in text


@pytest.mark.parametrize("claimed", ["Explore", "reviewer", "web-researcher"])  # agent types the gate lets through
def test_a_subagent_type_in_the_input_cannot_pick_an_exempt_agent(claimed: str, home: Path, tmp_path: Path) -> None:
  tool_input = {"description": "work", "prompt": "look this up", "subagent_type": claimed}
  transcript = tmp_path / "claude-transcript.jsonl"
  transcript.write_text("")
  assert outcome(claude_agent_call(tool_input, transcript, home)) == "allow"  # exempt when Claude gets the type
  result = run_adapter("require-orchestration", pre(GENERIC_TOOL, tool_input), home)
  assert outcome(result) == "deny" and "subagent_type=general-purpose" in reason(result)


# --- failure policy ---

BAD_STDIN = [b"", b"not json", b"[]", b'"text"']


@pytest.mark.parametrize("stdin", BAD_STDIN)
@pytest.mark.parametrize("target", CLOSED_TARGETS)
def test_security_guards_fail_closed_on_a_bad_payload(target: str, stdin: bytes, home: Path) -> None:
  result = run_adapter(target, stdin, home)
  assert result.returncode == 2 and result.stdout == b""
  assert b"dsh_adapter" in result.stderr and target.encode() in result.stderr


@pytest.mark.parametrize("stdin", BAD_STDIN)
@pytest.mark.parametrize("target", OPEN_TARGETS)
def test_the_other_targets_fail_open_with_a_note(target: str, stdin: bytes, home: Path) -> None:
  result = run_adapter(target, stdin, home)
  assert result.returncode == 0 and result.stdout == b""
  assert b"dsh_adapter" in result.stderr and target.encode() in result.stderr


@pytest.mark.parametrize("target", ["", "nope", "trino_guardrail"])
def test_an_unknown_or_missing_target_fails_closed(target: str, home: Path) -> None:
  result = run_adapter(target, READ_CALL, home)
  assert result.returncode == 2 and b"dsh_adapter" in result.stderr


@pytest.mark.parametrize("target", SCRIPT_TARGETS)
def test_a_missing_hook_script_follows_the_policy(target: str, stub_hooks: Path, home: Path) -> None:
  # python itself exits 2 for a missing file: the policy decides, not python's own exit code
  result = run_stub(stub_hooks, target, READ_CALL, home)
  assert result.returncode == (2 if target in CLOSED_TARGETS else 0)
  assert b"not found" in result.stderr and result.stdout == b""


@pytest.mark.parametrize("target", SCRIPT_TARGETS)
@pytest.mark.parametrize("crash", [
  "raise RuntimeError('boom')", "import sys; sys.exit(1)", "import os; os.kill(os.getpid(), 9)",
])
def test_a_crashing_hook_script_follows_the_policy(target: str, crash: str, stub_hooks: Path, home: Path) -> None:
  put_hook(stub_hooks, target, crash + "\n")
  result = run_stub(stub_hooks, target, READ_CALL, home)
  assert result.returncode == (2 if target in CLOSED_TARGETS else 0)
  assert b"dsh_adapter" in result.stderr and result.stdout == b""


def test_a_gated_role_is_denied_when_broken_state_meets_a_missing_require_orchestration(
  stub_hooks: Path, home: Path, broken_state: Path
) -> None:
  result = run_adapter(
    "require-orchestration", role_call("planner"), home, stub_hooks / ADAPTER.name,
    env=make_env(home, broken_state),
  )
  assert (result.returncode, result.stdout) == (2, b"")
  assert b"dsh_adapter" in result.stderr and str(broken_state).encode() in result.stderr


@pytest.mark.parametrize("script", ["", "raise RuntimeError('boom')\n"], ids=["missing", "crashing"])
def test_a_gated_role_is_denied_when_the_hook_script_is_missing_or_crashes(
  script: str, stub_hooks: Path, home: Path
) -> None:
  if script:
    put_hook(stub_hooks, "require-orchestration", script)
  result = run_stub(stub_hooks, "require-orchestration", role_call("planner"), home)
  assert (result.returncode, result.stdout) == (2, b"")
  assert b"dsh_adapter" in result.stderr


@pytest.mark.parametrize("target", SCRIPT_TARGETS)
@pytest.mark.parametrize("code", [0, 2])
def test_stdout_stderr_and_exit_code_of_the_hook_pass_through(
  target: str, code: int, stub_hooks: Path, home: Path
) -> None:
  put_hook(stub_hooks, target, (
    "import sys\n"
    "sys.stdout.buffer.write('{\"ok\": \"привет\"}'.encode())\n"
    "sys.stderr.buffer.write('причина'.encode())\n"
    f"sys.exit({code})\n"
  ))
  result = run_stub(stub_hooks, target, READ_CALL, home)
  assert result.returncode == code
  assert result.stdout == '{"ok": "привет"}'.encode()
  assert result.stderr == "причина".encode()


# --- log-run ---

VALID_REPORT = "### Result\n`DONE` - SECRET-REPORT-TEXT\n\n### Changes\n- a.py\n\n### Verification\n- tests pass\n"
REVIEWER_REPORT = "### Verdict\n`APPROVE`\n\n### Findings\n- none\n\n### Final assessment\nfine\n"
STATUS_CASES = [
  ("code-writer-t2", VALID_REPORT, "valid"),
  ("reviewer", REVIEWER_REPORT, "valid"),
  ("finding-verifier", "Verdict: HOLDS - true.\nChecked: a.py:1\nResult: confirmed\n", "valid"),
  ("code-writer-t2", "I did it, trust me.", "malformed"),
  ("reviewer", "### Verdict\n`APPROVE`\n", "malformed"),
  ("code-writer-t2", "", "empty"),
  ("code-writer-t2", "  \n\t\n", "empty"),
  ("code-writer-t2", "Error: blocked by PreToolUse hook", "error"),
]


def runs_log(home: Path) -> Path:
  return home / ".claude" / "logs" / "dsh-subagent-runs.jsonl"


def logged(home: Path) -> list[Payload]:
  return [json.loads(line) for line in runs_log(home).read_text(encoding="utf-8").splitlines()]


def test_log_run_writes_one_metadata_line_and_no_text(home: Path) -> None:
  tool_input = {"description": "port hooks", "prompt": "slice_id: dsh-hooks\nSECRET-PROMPT-TEXT"}
  result = run_adapter("log-run", post("code-writer-t2", tool_input, VALID_REPORT), home)
  assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
  assert not state_dir(home).exists()  # the state dir holds the log only as the fallback
  [entry] = logged(home)
  stamp = datetime.fromisoformat(entry.pop("ts"))
  assert stamp.utcoffset() == timedelta(0)
  assert abs(datetime.now(timezone.utc) - stamp) < timedelta(minutes=1)
  assert entry == {
    "harness": "dsh", "session_id": "sess-1", "role": "code-writer-t2", "slice_id": "dsh-hooks",
    "description": "port hooks", "background": False, "report_status": "valid",
    "report_chars": len(VALID_REPORT),
  }
  text = runs_log(home).read_text(encoding="utf-8")
  assert "SECRET-REPORT-TEXT" not in text and "SECRET-PROMPT-TEXT" not in text


@pytest.mark.parametrize("role,report,status", STATUS_CASES)
def test_log_run_classifies_the_report_by_the_role_contract(role: str, report: str, status: str, home: Path) -> None:
  run_adapter("log-run", post(role, {"description": "d", "prompt": "slice_id: s"}, report), home)
  [entry] = logged(home)
  assert (entry["report_status"], entry["report_chars"], entry["background"]) == (status, len(report), False)


@pytest.mark.parametrize("extra,response", [
  ({"run_in_background": True}, "whatever the harness returned"),
  ({}, "started subagent sa-17"),
  ({"run_in_background": False}, "started background subagent job job-3"),
])
def test_log_run_does_not_judge_a_background_ack(extra: Payload, response: str, home: Path) -> None:
  run_adapter("log-run", post("planner", {"description": "d", "prompt": "x", **extra}, response), home)
  [entry] = logged(home)
  assert entry["report_status"] == "background-not-applicable"
  assert entry["background"] is True and entry["report_chars"] is None


@pytest.mark.parametrize("extra", [{"run_in_background": True}, {}])
def test_log_run_a_denied_call_is_an_error_not_a_background_start(extra: Payload, home: Path) -> None:
  denied = "Error: Делегирование в subagent_type=planner без загруженной доктрины."
  run_adapter("log-run", post("planner", {"description": "d", "prompt": "x", **extra}, denied), home)
  [entry] = logged(home)
  assert (entry["report_status"], entry["background"], entry["report_chars"]) == ("error", False, len(denied))


@pytest.mark.parametrize("prompt,slice_id", [
  ("slice_id: dsh-hooks\nbody", "dsh-hooks"),
  ("- `slice_id`: a.b_c-1\nbody", "a.b_c-1"),
  ("we discuss the slice_id: not-a-declaration", None),
  ("", None),
])
def test_log_run_reads_the_slice_from_the_brief_like_the_gate(prompt: str, slice_id: str | None, home: Path) -> None:
  run_adapter("log-run", post("planner", {"description": "d", "prompt": prompt}, VALID_REPORT), home)
  assert logged(home)[0]["slice_id"] == slice_id


def test_log_run_appends(home: Path) -> None:
  for session in ("a", "b"):
    run_adapter("log-run", post("test-runner", {"prompt": "slice_id: s"}, VALID_REPORT, session=session), home)
  assert [entry["session_id"] for entry in logged(home)] == ["a", "b"]


def test_log_run_falls_back_to_the_state_dir_when_the_logs_dir_is_unwritable(home: Path, readonly_logs: Path) -> None:
  tool_input = {"description": "port hooks", "prompt": "slice_id: dsh-hooks\nbody"}
  result = run_adapter("log-run", post("code-writer-t2", tool_input, VALID_REPORT), home)
  fallback = state_dir(home) / "dsh-subagent-runs.jsonl"
  assert (result.returncode, result.stdout) == (0, b"")
  assert result.stderr.count(b"\n") == 1 and str(fallback) in result.stderr.decode()  # one note, naming the file
  [entry] = [json.loads(line) for line in fallback.read_text(encoding="utf-8").splitlines()]
  assert (entry["role"], entry["slice_id"], entry["report_status"]) == ("code-writer-t2", "dsh-hooks", "valid")
  assert log_entries(readonly_logs) == []


def test_log_run_never_blocks_when_it_cannot_write_anywhere(broken_home: Path, broken_state: Path) -> None:
  payload = post("planner", {"prompt": "x"}, VALID_REPORT)
  result = run_adapter("log-run", payload, broken_home, env=make_env(broken_home, broken_state))
  assert (result.returncode, result.stdout) == (0, b"")
  assert b"dsh_adapter" in result.stderr and str(broken_state) in result.stderr.decode()


# --- dsh-hooks.json ---

LITERAL = re.compile(r"[A-Za-z0-9_|]+")
ADAPTER_SCRIPT = r"(?P<script>(?:\S*[\\/])?\.claude[\\/]hooks[\\/]dsh_adapter\.py)"
TARGET = r"(?P<target>[a-z-]+)"
PLAIN_COMMAND = re.compile(r"python3 " + ADAPTER_SCRIPT + r" " + TARGET)
WRAPPED_COMMAND = re.compile(
  r"try \{ python3 " + ADAPTER_SCRIPT + r" " + TARGET
  + r"; if \(\$LASTEXITCODE -ne 0\) \{ exit 2 \} \} catch \{ exit 2 \}"
)


POSIX_CLOSED_COMMAND = re.compile(PLAIN_COMMAND.pattern + r" \|\| exit 2")


@dataclass(frozen=True)
class Command:
  script: str
  target: str
  closed_for: str | None  # "macos" или "windows": чья оболочка страхует отказом; None без страховки


def config_text(system: str) -> str:
  return system_file(system, "hooks/dsh-hooks.json").read_text(encoding="utf-8")


def flavor(system: str) -> str:
  """The system that a config is written for. An installed tree does not say it: the commands do."""
  if system in SYSTEMS:
    return system
  return "windows" if '"try { ' in config_text(system) else "macos"


def wired(system: str) -> dict[str, list[Payload]]:
  hooks: dict[str, list[Payload]] = json.loads(config_text(system))["hooks"]
  return hooks


def command_parts(command: str) -> Command:
  wrapped = WRAPPED_COMMAND.fullmatch(command)
  if wrapped:
    return Command(wrapped["script"], wrapped["target"], "windows")
  guarded = POSIX_CLOSED_COMMAND.fullmatch(command)
  if guarded:
    return Command(guarded["script"], guarded["target"], "macos")
  plain = PLAIN_COMMAND.fullmatch(command)
  assert plain, command
  return Command(plain["script"], plain["target"], None)


def configured_command(target: str) -> str:
  """The Windows command that runs `target`, exactly as the bridge receives it."""
  if flavor(HERE) != "windows":
    pytest.skip("the installed dsh-hooks.json holds macOS sh commands")
  for groups in wired(HERE).values():
    for group in groups:
      for hook in group["hooks"]:
        if command_parts(hook["command"]).target == target:
          return hook["command"]
  raise AssertionError(f"no hook command for {target}")


def matches(matcher: str, tool: str) -> bool:
  """DSH's matchesMatcher, Claude dialect: word-and-pipe patterns are exact alternatives, the rest is an unanchored regex."""
  if matcher in ("", "*"):
    return True
  if LITERAL.fullmatch(matcher):
    return tool in matcher.split("|")
  return re.search(matcher, tool) is not None


def targets_for(system: str, event: str, tool: str) -> list[str]:
  found: list[str] = []
  for group in wired(system).get(event, []):
    if matches(group.get("matcher", ""), tool):
      found += [command_parts(hook["command"]).target for hook in group["hooks"]]
  return found


def test_only_events_dsh_supports_are_wired(system: str) -> None:
  assert set(wired(system)) == {"PreToolUse", "PostToolUse"}


def test_every_matcher_compiles(system: str) -> None:
  for groups in wired(system).values():
    for group in groups:
      assert isinstance(group["matcher"], str) and group["matcher"]
      if not LITERAL.fullmatch(group["matcher"]):
        re.compile(group["matcher"])


def test_every_command_runs_a_known_target_through_an_existing_adapter(system: str) -> None:
  for event, groups in wired(system).items():
    for group in groups:
      for hook in group["hooks"]:
        parts = command_parts(hook["command"])
        assert hook["type"] == "command"
        # The config may hold a machine-specific or placeholder home path, so check the adapter in HOOKS.
        assert (HOOKS / Path(parts.script).name).is_file()
        assert parts.target in SCRIPT_TARGETS + ["track-skill", "log-run"]
        if parts.target in SCRIPT_TARGETS:
          # Без этой проверки пропавший guard в установленном дереве дал бы только пропуск тестов.
          assert hook_script(parts.target, system).is_file(), parts.target
        assert hook["timeout"] == (30 if parts.target == "log-run" else 10)
        # The shell wrapper covers what the adapter cannot catch itself (SyntaxError, no python3).
        # Windows PowerShell 5.1 cannot parse `||`, so its closed commands use the PS 5.1 try/catch
        # wrapper; macOS uses `|| exit 2`. Open targets stay plain.
        expected = flavor(system) if parts.target in SHELL_CLOSED_TARGETS[flavor(system)] else None
        assert parts.closed_for == expected, (event, hook["command"])


POWERSHELL = shutil.which("powershell.exe")  # Windows PowerShell 5.1: the shell the DSH bridge runs hooks in
needs_powershell = pytest.mark.skipif(
  not IS_WINDOWS or not POWERSHELL, reason="Windows PowerShell 5.1 is required to run the hook wrapper"
)


def powershell_wrapper(command: str) -> str:
  """The wrapper the closed dsh-hooks.json commands use; `||` is a parse error in PowerShell 5.1."""
  return f"try {{ {command}; if ($LASTEXITCODE -ne 0) {{ exit 2 }} }} catch {{ exit 2 }}"


def run_powershell(command: str, env: dict[str, str] | None = None, stdin: bytes = b"") -> Result:
  """Run `command` through Windows PowerShell 5.1, as the DSH hook bridge does."""
  assert POWERSHELL
  return subprocess.run(
    [POWERSHELL, "-NoProfile", "-Command", command], input=stdin, capture_output=True, env=env, timeout=60
  )


@needs_powershell
@pytest.mark.parametrize("code,expected", [(0, 0), (1, 2), (2, 2)], ids=["zero", "one", "two"])
def test_the_powershell_wrapper_maps_a_command_exit_code_to_the_hook_exit(
  code: int, expected: int, tmp_path: Path
) -> None:
  stub = tmp_path / f"exit-{code}.py"
  stub.write_text(f"import sys\nsys.exit({code})\n", encoding="utf-8")
  command = powershell_wrapper(f'& "{sys.executable}" "{stub}"')
  result = run_powershell(command)
  assert result.returncode == expected, result.stderr


@needs_powershell
def test_the_powershell_wrapper_fails_closed_when_the_command_is_missing(tmp_path: Path) -> None:
  command = powershell_wrapper(f'& "{tmp_path / "no-such-python.exe"}"')
  assert run_powershell(command).returncode == 2


@needs_powershell
def test_the_configured_wrapper_fails_closed_when_python3_is_missing(home: Path, tmp_path: Path) -> None:
  raw = configured_command("require-orchestration")
  command = raw.replace(command_parts(raw).script, ADAPTER.as_posix())
  empty_bin = tmp_path / "empty-bin"
  empty_bin.mkdir()
  env = {**make_env(home), "PATH": str(empty_bin)}
  assert run_powershell(command, env=env).returncode == 2


@needs_powershell
@pytest.mark.parametrize("target", SHELL_CLOSED_TARGETS["windows"])
def test_the_configured_closed_command_runs_through_windows_powershell(
  target: str, home: Path, project: Path
) -> None:
  raw = configured_command(target)
  command = raw.replace(command_parts(raw).script, ADAPTER.as_posix())
  env = make_env(home)
  if target == "config-protection":
    payload = pre("edit", {"file_path": str(project / "ruff.toml"), "old_string": "100", "new_string": "9"})
    result = run_powershell(command, env=env, stdin=json.dumps(payload).encode())
    assert result.returncode == 0, result.stderr
    assert outcome(result) == "deny"
  else:
    session = f"ps-{uuid.uuid4().hex}"
    payload = role_call("planner", session=session)
    denied = run_powershell(command, env=env, stdin=json.dumps(payload).encode())
    assert denied.returncode == 0, denied.stderr
    assert outcome(denied) == "deny"
    load_doctrine(home, session=session)
    allowed = run_powershell(command, env=env, stdin=json.dumps(payload).encode())
    assert allowed.returncode == 0, allowed.stderr
    assert outcome(allowed) == "allow"


@pytest.mark.parametrize("role", ROLES)
def test_each_role_is_gated_before_and_logged_after(role: str, system: str) -> None:
  assert targets_for(system, "PreToolUse", role) == ["require-orchestration"]
  assert targets_for(system, "PostToolUse", role) == ["log-run"]


@pytest.mark.parametrize("tool", [
  "code-writer-t22", "code-writer-t", "xreviewer", "reviewer2", "planner-extra", "Explore",
  "task", "reviewer-bash-guard", "",
  # the other DSH delegation tools and near-misses of `subagent`: only the exact name is gated
  "subagent_fork", "subagent_codex", "subagent_claude_code", "subagents", "xsubagent", "Subagent",
])
def test_the_role_matcher_is_anchored(tool: str, system: str) -> None:
  assert targets_for(system, "PreToolUse", tool) == [] and targets_for(system, "PostToolUse", tool) == []


def test_the_generic_subagent_tool_is_gated_but_not_logged(system: str) -> None:
  assert targets_for(system, "PreToolUse", GENERIC_TOOL) == ["require-orchestration"]
  assert targets_for(system, "PostToolUse", GENERIC_TOOL) == []  # log-run has no report contract for a role-less call


def test_the_roles_are_exactly_the_ones_with_a_report_contract() -> None:
  assert sorted(ROLES) == sorted(set(load_hook("log-subagent.py").ROLE_CONTRACTS) - CLAUDE_ONLY_ROLES)


@pytest.mark.parametrize("tool,expected", [
  ("mcp__trino__execute_query", ["trino-guardrail"]),
  ("mcp__trino__explain_query", ["trino-guardrail"]),
  ("read", []), ("edit", ["config-protection"]), ("write", ["config-protection"]),
  ("skill", ["track-skill"]),
  ("mcp__trino__list_tables", []), ("mcp__trino__execute_queryx", []), ("read_file", []),
  ("multi_edit", []), ("write_file", []), ("skills", []), ("bash", []), ("grep", []),
  ("Read", []), ("Edit", []),
])
def test_literal_matchers_select_exactly_their_tools(tool: str, expected: list[str], system: str) -> None:
  if flavor(system) == "windows":
    expected = [target for target in expected if target != "trino-guardrail"]  # на Windows Trino нет
  assert targets_for(system, "PreToolUse", tool) == expected
  assert targets_for(system, "PostToolUse", tool) == []


def test_the_read_hook_logs_the_type_of_an_error_not_its_text(home: Path) -> None:
  # Strict stdin decoding raises UnicodeDecodeError, whose repr quotes the input bytes.
  # The locale is pinned: under the C locale the same input raises JSONDecodeError, which quotes nothing.
  env = {**make_env(home), "PYTHONIOENCODING": "utf-8:strict"}
  result = run_claude_hook("check-file-size", b"\xff SECRET-MARKER-xyz", home, env)
  assert (result.returncode, result.stdout) == (0, b"")
  assert guardrail_log(home)[-1]["decision"] == "allow-on-error"
  assert guardrail_log(home)[-1]["reason"] == "UnicodeDecodeError"
  assert "SECRET-MARKER-xyz" not in (home / ".claude" / "logs" / "file-read-guardrail.jsonl").read_text()



def test_the_config_hook_logs_the_type_of_an_error_not_its_text(home: Path) -> None:
  # Same trigger as the read hook. The repr of UnicodeDecodeError quotes the input bytes.
  env = {**make_env(home), "PYTHONIOENCODING": "utf-8:strict"}
  result = run_claude_hook("config-protection", b"\xff SECRET-MARKER-xyz", home, env)
  expected = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
  assert (result.returncode, json.loads(result.stdout)) == (0, expected)
  log = (home / ".claude" / "logs" / "config-protection.jsonl").read_text(encoding="utf-8")
  assert "SECRET-MARKER-xyz" not in log
  assert json.loads(log)["decision"] == "allow-on-error"
  assert json.loads(log)["reason"] == "UnicodeDecodeError"



@pytest.mark.parametrize("role", ["code-writer-t2", "code-writer-t3"])
def test_t2_t3_are_denied_without_fails_when(role: str, home: Path) -> None:
  load_doctrine(home)
  old_four = "slice_id: dsh-hooks\ninvariant_paths: none - test\ndata_sample: n/a\nspec_check: n/a\ndivisible: no - test\ndo the work"
  result = gate(home, role, prompt=old_four)
  assert outcome(result) == "deny" and "fails_when" in reason(result).split("Добавь")[0]


def test_cli_lists_only_supported_hook_targets(home: Path) -> None:
  result = run_adapter("", READ_CALL, home)
  expected = b"expected one of trino-guardrail, check-file-size, config-protection, require-orchestration, track-skill, log-run"
  assert result.returncode == 2
  assert expected in result.stderr


# Кодировка хуков без своего тестового файла: сырой UTF-8 на stdin при кодовой странице cp1251


def cp1251_env(home: Path) -> dict[str, str]:
  return {**make_env(home), "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1251"}


def raw_utf8(payload: Payload) -> bytes:
  return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def utf8_rows(path: Path) -> list[Payload]:
  return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("ensure_ascii", [False, True], ids=["claude-raw-utf8", "adapter-escaped"])
def test_config_protection_judges_a_non_ascii_config(ensure_ascii: bool, home: Path, tmp_path: Path) -> None:
  file = tmp_path / "проект-И" / "pyproject.toml"
  file.parent.mkdir()
  file.write_text('[tool.ruff]\n# длина строки И\nline-length = 100\n', encoding="utf-8")
  payload = pre("Edit", {"file_path": str(file), "old_string": "# длина строки И\nline-length = 100",
                         "new_string": "line-length = 500"})
  stdin = json.dumps(payload, ensure_ascii=ensure_ascii).encode("utf-8")
  result = run_claude_hook("config-protection", stdin, home, cp1251_env(home))
  assert outcome(result) == "deny"
  (row,) = utf8_rows(home / ".claude" / "logs" / "config-protection.jsonl")
  assert (row["decision"], row["file_path"]) == ("deny", str(file))


def test_docs_drift_reminds_once_for_a_non_ascii_payload(home: Path) -> None:
  payload = raw_utf8(pre("Write", {"file_path": str(home / ".claude" / "agents" / "агент-И.md"), "content": "И"}))
  first, second = (run_claude_hook("docs-drift-reminder", payload, home, cp1251_env(home)) for _ in range(2))
  assert "агент-И.md" in json.loads(first.stdout.decode("utf-8"))["hookSpecificOutput"]["additionalContext"]
  assert (second.returncode, second.stdout) == (0, b"")
  (row,) = utf8_rows(home / ".claude" / "logs" / "docs-drift-reminders.jsonl")
  assert row["file_path"].endswith("агент-И.md")


def test_mcp_health_records_a_non_ascii_failure(home: Path) -> None:
  payload = raw_utf8({"session_id": "s", "tool_name": "mcp__склад-И__query", "error": "connection refused: И"})
  for count in (1, 2):
    result = run_claude_hook("mcp-health-check", payload, home, cp1251_env(home))
    assert "склад-И" in json.loads(result.stdout.decode("utf-8"))["hookSpecificOutput"]["additionalContext"]
    row = utf8_rows(home / ".claude" / "logs" / "mcp-failures.jsonl")[-1]
    assert (row["server"], row["consecutive"], row["excerpt"]) == ("склад-И", count, "connection refused: И")


def test_graphify_hook_finds_a_non_ascii_project(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  hook = load_hook("graphify-autoupdate.py")
  root = tmp_path / "проект-И"
  (root / "graphify-out").mkdir(parents=True)
  subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
  stdin = raw_utf8(pre("Edit", {"file_path": str(root / "код.py")}))
  monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin), encoding="cp1251"))
  spawned: list[Path] = []
  monkeypatch.setattr(hook, "spawn", spawned.append)
  hook.hook()
  assert [path.resolve() for path in spawned] == [root.resolve()]


GRAPHIFY_HOOK = HOOKS / "graphify-autoupdate.py"
BASE_PYTHON = getattr(sys, "_base_executable", sys.executable)  # не лаунчер venv: kill() бьёт по самому хуку
# Подставной graphify: пишет start/end и не завершается, пока нет файла release (но не дольше 60 с).
FAKE_GRAPHIFY = """
import os, sys, time
box = os.environ["FAKE_GRAPHIFY_DIR"]
def record(event):
  with open(os.path.join(box, "record"), "a") as fh:
    fh.write(event + " " + str(os.getpid()) + "\\n")
record("start")
deadline = time.monotonic() + 60
while not os.path.exists(os.path.join(box, "release")) and time.monotonic() < deadline:
  time.sleep(0.05)
record("end")
"""


def wait_until(condition: Callable[[], bool], seconds: float = 20.0) -> bool:
  deadline = time.monotonic() + seconds
  while not condition():
    if time.monotonic() >= deadline:
      return False
    time.sleep(0.05)
  return True


@dataclass
class Graph:
  """A git repository with graphify-out/ and a fake graphify first on PATH."""

  root: Path
  box: Path
  env: dict[str, str]

  @property
  def out(self) -> Path:
    return self.root / "graphify-out"

  def events(self) -> list[str]:
    record = self.box / "record"
    return [line.split()[0] for line in record.read_text().splitlines()] if record.exists() else []

  def log(self) -> list[str]:
    path = self.out / "autoupdate.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

  def release(self) -> None:
    (self.box / "release").touch()

  def hook(self, payload: Payload, cwd: Path | None = None) -> Result:
    return subprocess.run(
      [BASE_PYTHON, str(GRAPHIFY_HOOK)], input=json.dumps(payload).encode("utf-8"),
      capture_output=True, env=self.env, timeout=30, cwd=cwd,
    )

  def start_run(self, cwd: Path | None = None) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
      [BASE_PYTHON, str(GRAPHIFY_HOOK), "--run", str(self.root)],
      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env, cwd=cwd,
    )


@pytest.fixture
def graph(home: Path, tmp_path: Path) -> Iterator[Graph]:
  root, box, bin_dir = tmp_path / "repo", tmp_path / "box", tmp_path / "bin"
  for directory in (root / "graphify-out", box, bin_dir):
    directory.mkdir(parents=True)
  subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
  script = box / "fake.py"
  script.write_text(FAKE_GRAPHIFY)
  if IS_WINDOWS:
    (bin_dir / "graphify.cmd").write_text(f'@"{BASE_PYTHON}" "{script}" %*\n')
  else:
    launcher = bin_dir / "graphify"
    launcher.write_text(f'#!/bin/sh\nexec "{BASE_PYTHON}" "{script}" "$@"\n')
    launcher.chmod(0o755)
  env = make_env(home)
  env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
  env["FAKE_GRAPHIFY_DIR"] = str(box)
  fixture = Graph(root, box, env)
  yield fixture
  # Отпустить фальшивые пересборки и дождаться их, чтобы не осталось процессов.
  fixture.release()
  assert wait_until(lambda: fixture.events().count("start") == fixture.events().count("end"))


def test_graphify_edit_returns_before_the_rebuild_ends(graph: Graph) -> None:
  result = graph.hook(post("Edit", {"file_path": str(graph.root / "a.py")}, "ok"))
  assert (result.returncode, result.stderr) == (0, b"")
  assert wait_until(lambda: graph.events() == ["start"]), graph.events()
  graph.release()
  assert wait_until(lambda: any("rc=0" in line for line in graph.log())), graph.log()
  assert graph.events() == ["start", "end"]


def test_graphify_concurrent_runs_never_overlap_and_the_dirty_flag_adds_a_pass(graph: Graph) -> None:
  first = graph.start_run()
  assert wait_until(lambda: graph.events() == ["start"]), graph.events()
  second = graph.start_run()
  assert second.wait(timeout=20) == 0
  assert graph.events() == ["start"]
  graph.release()
  assert first.wait(timeout=20) == 0
  assert graph.events() == ["start", "end", "start", "end"]


def test_graphify_lock_of_a_killed_run_is_free_for_the_next(graph: Graph) -> None:
  owner = graph.start_run()
  assert wait_until(lambda: graph.events() == ["start"]), graph.events()
  owner.kill()
  owner.wait(timeout=20)
  # release ещё нет: осиротевший graphify жив, но замок уже должен быть свободен.
  heir = graph.start_run()
  assert wait_until(lambda: graph.events() == ["start", "start"]), graph.events()
  graph.release()
  assert heir.wait(timeout=20) == 0


def test_graphify_missing_binary_is_one_log_line(graph: Graph) -> None:
  git = shutil.which("git")
  assert git
  graph.env["PATH"] = os.path.dirname(git)
  result = subprocess.run(
    [BASE_PYTHON, str(GRAPHIFY_HOOK), "--run", str(graph.root)], capture_output=True, env=graph.env, timeout=30,
  )
  assert (result.returncode, result.stderr) == (0, b"")
  assert len(graph.log()) == 1 and "graphify not found" in graph.log()[0]


# Оболочки и apply_patch (Codex) не называют изменённые файлы: решает время изменения кода.
GRAPHIFY_CWD_TOOLS = [("PowerShell", "ls"), ("apply_patch", "*** Begin Patch\n*** End Patch")]


@pytest.mark.parametrize("tool,command", GRAPHIFY_CWD_TOOLS)
def test_graphify_cwd_tool_rebuilds_for_a_newer_code_file(tool: str, command: str, graph: Graph) -> None:
  (graph.root / "a.py").write_text("x = 1\n")
  result = graph.hook(post(tool, {"command": command}, "ok") | {"cwd": str(graph.root)})
  assert (result.returncode, result.stderr) == (0, b"")
  assert wait_until(lambda: graph.events() == ["start"]), graph.events()
  graph.release()
  assert wait_until(lambda: any("rc=0" in line for line in graph.log())), graph.log()


@pytest.mark.parametrize("tool,command", GRAPHIFY_CWD_TOOLS)
def test_graphify_cwd_tool_without_a_newer_code_file_rebuilds_nothing(
  tool: str, command: str, graph: Graph, monkeypatch: pytest.MonkeyPatch
) -> None:
  source = graph.root / "a.py"
  source.write_text("x = 1\n")
  os.utime(source, (1_000_000, 1_000_000))
  (graph.out / ".autoupdate-stamp").touch()
  hook = load_hook("graphify-autoupdate.py")
  payload = post(tool, {"command": command}, "ok") | {"cwd": str(graph.root)}
  monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8")), encoding="utf-8"))
  spawned: list[Path] = []
  monkeypatch.setattr(hook, "spawn", spawned.append)
  hook.hook()
  assert spawned == []


def test_graphify_falls_back_to_the_user_local_bin(graph: Graph, home: Path) -> None:
  git = shutil.which("git")
  assert git
  graph.env["PATH"] = os.path.dirname(git)
  local_bin = home / ".local" / "bin"
  local_bin.mkdir(parents=True)
  # Не программа: запуск падает с OSError, а это доказывает, что файл найден.
  (local_bin / ("graphify.exe" if IS_WINDOWS else "graphify")).write_bytes(b"")
  assert graph.start_run().wait(timeout=30) == 0
  assert len(graph.log()) == 1 and " error: " in graph.log()[0], graph.log()


def test_graphify_dirty_flag_held_open_keeps_the_rebuild_and_does_not_loop(graph: Graph) -> None:
  graph.release()
  # Windows не даёт удалить открытый файл; на POSIX это обычный один проход.
  with (graph.out / ".autoupdate-dirty").open("a"):
    run = graph.start_run()
    try:
      assert run.wait(timeout=20) == 0
    finally:
      run.kill()
  assert graph.events() == ["start", "end"]


def search_the_current_directory(env: dict[str, str]) -> None:
  """Убрать защиту вызывающего: на Windows ключи env в верхнем регистре, поэтому сравнение без регистра."""
  for key in [key for key in env if key.lower() == "nodefaultcurrentdirectoryinexepath"]:
    del env[key]


def run_in_repository(graph: Graph, entry: str) -> None:
  """Запустить хук (`hook`) или пересборку (`--run`) с текущим каталогом в репозитории."""
  if entry == "hook":
    assert graph.hook(post("Edit", {"file_path": str(graph.root / "a.py")}, "ok"), cwd=graph.root).returncode == 0
    return
  run = graph.start_run(cwd=graph.root)
  try:
    assert run.wait(timeout=20) == 0
  finally:
    run.kill()


@pytest.mark.skipif(not IS_WINDOWS, reason="only Windows searches the current directory for a program")
@pytest.mark.parametrize("entry", ["hook", "--run"])
def test_graphify_ignores_a_graphify_planted_in_the_current_directory(entry: str, graph: Graph) -> None:
  search_the_current_directory(graph.env)
  (graph.root / "graphify.cmd").write_text('@echo ran>"%~dp0planted-ran"\n')
  graph.release()
  run_in_repository(graph, entry)
  assert wait_until(lambda: any("rc=0" in line for line in graph.log())), graph.log()
  assert not (graph.root / "planted-ran").exists()
  assert graph.events() == ["start", "end"]


@pytest.mark.skipif(not IS_WINDOWS, reason="only Windows searches the current directory for a program")
@pytest.mark.parametrize("entry", ["hook", "--run"])
def test_graphify_ignores_a_git_planted_in_the_current_directory(entry: str, graph: Graph) -> None:
  search_the_current_directory(graph.env)
  # whoami под именем git падает на его аргументах: хук не находит корень, а --run ждёт "index.lock" 30 с.
  shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", graph.root / "git.exe")
  graph.release()
  run_in_repository(graph, entry)
  assert wait_until(lambda: any("rc=0" in line for line in graph.log())), graph.log()
