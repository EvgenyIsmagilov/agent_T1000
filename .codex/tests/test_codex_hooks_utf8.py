"""UTF-8 tests for the Codex hooks. Each hook runs as a subprocess with its own HOME.

Run: uv run --with pytest pytest -p no:cacheprovider .codex/tests -q
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

# Хуки рядом с тестом: так тест проверяет и репозиторий, и установленный ~/.codex.
HOOKS = Path(os.environ.get("CODEX_HOOKS_DIR") or Path(__file__).resolve().parent.parent / "hooks")
SWITCHES = (
  "PYTHONIOENCODING", "CLAUDE_AGENT_MODEL_GATE", "CLAUDE_ORCHESTRATION_GATE",
  "CLAUDE_SLICE_GATE", "CLAUDE_CONFIG_PROTECTION",
)
BAD = b'{"tool_name": "\xff\xfe"}'


@pytest.fixture
def home(tmp_path):
  (tmp_path / ".claude" / "logs").mkdir(parents=True)
  return tmp_path


def run(home, hook, payload, ascii_payload=False):
  env = {k: v for k, v in os.environ.items() if k not in SWITCHES}
  env.update(
    HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="0", PYTHONDONTWRITEBYTECODE="1",
    CLAUDE_SUBAGENT_LOG=str(home / "runs.jsonl"),
    CLAUDE_SUBAGENT_SKIPPED_LOG=str(home / "skipped.jsonl"),
  )
  if isinstance(payload, bytes):
    raw = payload
  else:
    raw = json.dumps(payload, ensure_ascii=ascii_payload).encode("utf-8")
  proc = subprocess.run(
    [sys.executable, str(HOOKS / hook)], input=raw, env=env, capture_output=True, timeout=20
  )
  assert proc.returncode == 0, proc.stderr
  return proc.stdout


def out(stdout):
  return json.loads(stdout.decode("utf-8"))["hookSpecificOutput"]


def rows(path):
  if not path.is_file():
    return []
  return [json.loads(x) for x in path.read_bytes().decode("utf-8").splitlines()]


def log(home, name):
  return rows(home / ".claude" / "logs" / name)


def jsonl(path, *recs):
  path.write_bytes(
    "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs).encode("utf-8")
  )
  return str(path)


def human(text):
  return {"type": "user", "origin": {"kind": "human"}, "message": {"content": text}}


def agent(**kw):
  return {"tool_name": "Agent", "tool_input": kw.pop("tool_input"), **kw}


# --- agent-model-gate ---
GATE = "agent-model-gate.py"


@pytest.mark.parametrize("ascii_payload", [False, True])
def test_gate_russian_opus_approval(home, ascii_payload):
  t = jsonl(home / "Игра.jsonl", human("Игра: да, опус"))
  stdout = run(home, GATE, agent(
    tool_input={"subagent_type": "Игрок", "model": "opus"}, transcript_path=t), ascii_payload)
  assert stdout == b""
  row = log(home, "agent-model-gate.jsonl")[-1]
  assert (row["decision"], row["agent_type"]) == ("allow-user-opus", "Игрок")


def test_gate_opus_denied_output(home):
  t = jsonl(home / "t.jsonl", human("Игра"))
  res = out(run(home, GATE, agent(
    tool_input={"subagent_type": "Игрок", "model": "opus"}, transcript_path=t), True))
  assert res["permissionDecision"] == "deny"
  assert "Игрок" in res["permissionDecisionReason"]
  assert log(home, "agent-model-gate.jsonl")[-1]["decision"] == "deny-opus"


def test_gate_no_model_denied(home):
  res = out(run(home, GATE, agent(tool_input={"prompt": "Игра"})))
  assert res["permissionDecision"] == "deny"
  assert "без model" in res["permissionDecisionReason"]
  assert "без model" in log(home, "agent-model-gate.jsonl")[-1]["reason"]


# --- config-protection ---
@pytest.mark.parametrize("ascii_payload", [False, True])
def test_config_denies_cyrillic_section_edit(home, ascii_payload):
  d = home / "Игра"
  d.mkdir()
  cfg = d / "pyproject.toml"
  cfg.write_bytes('[tool.ruff]\n# Игра\nline-length = 80\n'.encode("utf-8"))
  res = out(run(home, "config-protection.py", {"tool_name": "Edit", "tool_input": {
    "file_path": str(cfg), "old_string": "# Игра\nline-length = 80", "new_string": "line-length = 200",
  }}, ascii_payload))
  assert res["permissionDecision"] == "deny"
  assert log(home, "config-protection.jsonl")[-1]["file_path"] == str(cfg)


# --- docs-drift-reminder ---
@pytest.mark.parametrize("ascii_payload", [False, True])
def test_drift_reminds_and_remembers(home, ascii_payload):
  seen = home / ".claude" / "logs" / "docs-drift-reminders.jsonl"
  jsonl(seen, {"session_id": "Игра", "file_path": "Игра"})
  f = home / ".claude" / "agents" / "Игрок.md"
  payload = {"tool_name": "Edit", "session_id": "s-Игра", "tool_input": {"file_path": str(f)}}
  res = out(run(home, "docs-drift-reminder.py", payload, ascii_payload))
  assert str(f) in res["additionalContext"]
  assert rows(seen)[-1]["file_path"] == str(f)
  assert run(home, "docs-drift-reminder.py", payload, ascii_payload) == b""


# --- log-subagent ---
def transcript(home):
  return jsonl(
    home / "agent-1.jsonl",
    {"message": {"role": "user", "content": "Игра\nslice_id: s-1"}},
    {"message": {"role": "assistant", "id": "m1", "model": "модель-И", "stop_reason": "end_turn",
                 "usage": {"input_tokens": 5, "output_tokens": 7}}},
  )


@pytest.mark.parametrize("ascii_payload", [False, True])
def test_subagent_run_logged(home, ascii_payload):
  run(home, "log-subagent.py", {
    "hook_event_name": "SubagentStop", "agent_type": "Игрок", "cwd": "C:/Игра",
    "agent_transcript_path": transcript(home), "last_assistant_message": "Игра",
  }, ascii_payload)
  row = rows(home / "runs.jsonl")[-1]
  assert (row["cwd"], row["agent_type"]) == ("C:/Игра", "Игрок")
  assert (row["turns"], row["output_tokens"], row["slice_id"], row["model"]) == (1, 7, "s-1", "модель-И")


@pytest.mark.parametrize("ascii_payload", [False, True])
def test_subagent_skipped_logged(home, ascii_payload):
  run(home, "log-subagent.py", {"agent_type": "", "cwd": "C:/Игра"}, ascii_payload)
  assert rows(home / "skipped.jsonl")[-1]["cwd"] == "C:/Игра"


# --- require-orchestration ---
ORCH = "require-orchestration.py"
SKILL = {"message": {"content": [
  {"type": "tool_use", "name": "Skill", "input": {"skill": "task-orchestration", "args": "Игра"}}]}}


@pytest.mark.parametrize("ascii_payload", [False, True])
def test_orch_skill_found(home, ascii_payload):
  t = jsonl(home / "t.jsonl", SKILL)
  res = out(run(home, ORCH, agent(tool_input={"subagent_type": "Игрок"}, transcript_path=t),
                ascii_payload))
  assert res["permissionDecision"] == "allow"
  assert log(home, "orchestration-gate.jsonl") == []


@pytest.mark.parametrize("ascii_payload", [False, True])
def test_orch_no_skill_denied(home, ascii_payload):
  t = jsonl(home / "Игра.jsonl", human("Игра task-orchestration"))
  res = out(run(home, ORCH, agent(tool_input={"subagent_type": "Игрок"}, transcript_path=t),
                ascii_payload))
  assert res["permissionDecision"] == "deny"
  row = log(home, "orchestration-gate.jsonl")[-1]
  assert (row["decision"], row["agent_type"]) == ("deny", "Игрок")


# --- направление отказа: должно совпадать до и после ---
@pytest.mark.parametrize("raw", [BAD, b""], ids=["invalid", "empty"])
@pytest.mark.parametrize("hook,expected", [
  (GATE, None), ("config-protection.py", None), ("docs-drift-reminder.py", None),
  ("log-subagent.py", None), (ORCH, "allow"),
])
def test_fail_direction(home, hook, expected, raw):
  stdout = run(home, hook, raw)
  if expected is None:
    assert stdout == b""
  else:
    assert out(stdout)["permissionDecision"] == expected
