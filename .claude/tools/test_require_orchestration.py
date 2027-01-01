#!/usr/bin/env python3
"""Regression tests for the require-orchestration.py PreToolUse gate.

Loads the hook module directly (no subprocess) so LOG_PATH can be pointed at
a temp file — the hook has no env knob for its log path, and tests must
never write to ~/.claude/logs.
"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "require-orchestration.py"
SECRET_MARKER = "SECRET-MARKER-xyz"


def load_hook() -> ModuleType:
    spec = importlib.util.spec_from_file_location("require_orchestration", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


FULL_CHECKLIST = "invariant_paths: a\ndata_sample: b\nspec_check: c\ndivisible: no \u2014 d\nfails_when: non-zero exit\n"


class SliceGateTests(unittest.TestCase):
    def setUp(self):
        self.hook = load_hook()
        self.tmp = tempfile.NamedTemporaryFile(prefix="orchestration-gate-", suffix=".jsonl", delete=False)
        self.tmp.close()
        self.hook.LOG_PATH = Path(self.tmp.name)
        self.addCleanup(lambda: Path(self.tmp.name).unlink(missing_ok=True))

    def run_hook(self, tool_input, env=None, transcript="/nonexistent/no-such-transcript.jsonl"):
        payload = {
            "tool_name": "Agent",
            "tool_input": tool_input,
            "transcript_path": transcript,
        }
        old_stdin, old_stdout = sys.stdin, sys.stdout
        old_environ = dict(__import__("os").environ)
        try:
            if env:
                __import__("os").environ.update(env)
            sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8")), encoding="utf-8")
            sys.stdout = io.StringIO()
            with self.assertRaises(SystemExit):
                self.hook.main()
            output = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = old_stdin, old_stdout
            __import__("os").environ.clear()
            __import__("os").environ.update(old_environ)
        decision = json.loads(output)["hookSpecificOutput"]
        return decision["permissionDecision"], decision.get("permissionDecisionReason", "")

    def test_deny_code_writer_t1_without_slice_id(self):
        decision, reason = self.run_hook({"subagent_type": "code-writer-t1", "prompt": "do stuff"})
        self.assertEqual(decision, "deny")
        self.assertIn("slice_id", reason)

    def test_deny_test_runner_without_slice_id(self):
        decision, _ = self.run_hook({"subagent_type": "test-runner", "prompt": "do stuff"})
        self.assertEqual(decision, "deny")

    def test_allow_with_slice_id_line(self):
        decision, _ = self.run_hook(
            {"subagent_type": "code-writer-t1", "prompt": "slice_id: foo\ndo stuff"}
        )
        self.assertEqual(decision, "allow")

    def test_allow_with_backticked_list_item_slice_id(self):
        decision, _ = self.run_hook(
            {"subagent_type": "code-writer-t2", "prompt": "- `slice_id`: foo\n" + FULL_CHECKLIST}
        )
        self.assertEqual(decision, "allow")

    def test_allow_reviewer_without_slice_id(self):
        decision, _ = self.run_hook({"subagent_type": "reviewer", "prompt": "review this"})
        self.assertEqual(decision, "allow")

    def test_allow_web_researcher_without_slice_id(self):
        decision, _ = self.run_hook({"subagent_type": "web-researcher", "prompt": "look this up"})
        self.assertEqual(decision, "allow")

    def test_allow_explore_without_slice_id(self):
        decision, _ = self.run_hook({"subagent_type": "Explore", "prompt": "find this"})
        self.assertEqual(decision, "allow")

    def test_allow_bulk_reader_without_the_skill(self):
        # Транскрипт должен существовать: без него гейт доктрины пропускает любого агента
        decision, _ = self.run_hook(
            {"subagent_type": "bulk-reader", "prompt": "read this"}, transcript=self.tmp.name
        )
        self.assertEqual(decision, "allow")

    def test_allow_web_fetch_without_the_skill(self):
        # An existing transcript: without it every agent passes, and the test proves nothing.
        decision, _ = self.run_hook(
            {"subagent_type": "web-fetch", "prompt": "fetch this page"}, transcript=self.tmp.name
        )
        self.assertEqual(decision, "allow")

    def test_bypass_env_var_allows_without_slice_id(self):
        decision, _ = self.run_hook(
            {"subagent_type": "test-runner", "prompt": "do stuff"},
            env={"CLAUDE_SLICE_GATE": "0"},
        )
        self.assertEqual(decision, "allow")

    def test_doctrine_gate_bypass_still_denies_missing_slice_id(self):
        """The two kill switches are independent (CLAUDE_ORCHESTRATION_GATE=0
        must not also silence CLAUDE_SLICE_GATE)."""
        decision, reason = self.run_hook(
            {"subagent_type": "test-runner", "prompt": "do stuff"},
            env={"CLAUDE_ORCHESTRATION_GATE": "0"},
        )
        self.assertEqual(decision, "deny")
        self.assertIn("slice_id", reason)

    def test_checklist_denies_t2_t3_when_lines_missing(self):
        lines = FULL_CHECKLIST.splitlines()
        for agent in ("code-writer-t2", "code-writer-t3"):
            for drop in ([0], [1], [2], [3], [4], [0, 1], [0, 1, 2, 3, 4]):
                kept = [l for i, l in enumerate(lines) if i not in drop]
                prompt = "slice_id: foo\n" + "\n".join(kept)
                decision, reason = self.run_hook({"subagent_type": agent, "prompt": prompt})
                self.assertEqual(decision, "deny", (agent, drop))
                for i in drop:
                    self.assertIn(lines[i].split(":")[0], reason)
                self.assertIn("n/a", reason)
        self.assertIn("deny-checklist", self.tmp_log())

    def tmp_log(self):
        return Path(self.tmp.name).read_text(encoding="utf-8")

    def test_checklist_allows_valid_forms_of_all_fields(self):
        for block in (
            FULL_CHECKLIST,
            "invariant_paths: none \u2014 single file\ndata_sample: n/a\nspec_check: none - no ticket\ndivisible: no - single file\nfails_when: n/a \u2014 no command\n",
            "- invariant_paths: a\n* `data_sample`: b\n  `spec_check` = c\n  divisible: no, d\n  - `fails_when`: \"0 passed\"\n",
            FULL_CHECKLIST.replace("divisible: no \u2014 d", "divisible: no \u2014 one parser"),
            FULL_CHECKLIST.replace("divisible: no \u2014 d", "- `divisible`: yes, three independent modules"),
            FULL_CHECKLIST.replace("divisible: no \u2014 d", "DIVISIBLE = No (shared invariant)"),
            FULL_CHECKLIST.replace("divisible: no \u2014 d", "divisible: yes - two modules"),
            FULL_CHECKLIST.replace("divisible: no \u2014 d", "divisible: no: reason"),
        ):
            decision, _ = self.run_hook(
                {"subagent_type": "code-writer-t3", "prompt": "slice_id: foo\n" + block}
            )
            self.assertEqual(decision, "allow", block)

    def test_divisible_needs_yes_or_no_and_reason(self):
        head = "slice_id: foo\ninvariant_paths: a\ndata_sample: b\nspec_check: c\nfails_when: x\n"
        for value in ("divisible: yes", "divisible: no", "divisible: maybe \u2014 x",
                      "divisible: yesterday \u2014 x", "divisible:", "divisible: none \u2014 x",
                      "divisible: yes \u2014", "divisible: `yes`",
                      "divisible: yes|no \u2014 \u043f\u0440\u0438\u0447\u0438\u043d\u0430", "divisible: yes/no \u2014 x"):
            decision, reason = self.run_hook({"subagent_type": "code-writer-t2", "prompt": head + value + "\n"})
            self.assertEqual(decision, "deny", value)
            self.assertIn("divisible: no \u2014 \u043e\u0434\u0438\u043d \u043f\u0430\u0440\u0441\u0435\u0440", reason)
        decision, _ = self.run_hook({"subagent_type": "code-writer-t2", "prompt": head})
        self.assertEqual(decision, "deny")

    def test_checklist_denies_empty_value_and_prose_mention(self):
        prompt = "slice_id: foo\ninvariant_paths: a\ndata_sample: b\ndivisible: no - x\nfails_when: x\nspec_check:   \n"
        decision, reason = self.run_hook({"subagent_type": "code-writer-t2", "prompt": prompt})
        self.assertEqual(decision, "deny")
        self.assertIn("spec_check", reason)
        for junk in ("`", "``", ":", "-", "`-`"):
            prompt = f"slice_id: foo\ninvariant_paths: a\ndata_sample: b\ndivisible: no - x\nfails_when: x\nspec_check:{junk}\n"
            decision, _ = self.run_hook({"subagent_type": "code-writer-t2", "prompt": prompt})
            self.assertEqual(decision, "deny", junk)
        prose = "slice_id: foo\nFill the spec_check: line, data_sample: and invariant_paths: x here\n"
        decision, _ = self.run_hook({"subagent_type": "code-writer-t2", "prompt": prose})
        self.assertEqual(decision, "deny")

    def test_fails_when_is_required_and_needs_a_value(self):
        old_four = "slice_id: foo\ninvariant_paths: a\ndata_sample: b\nspec_check: c\ndivisible: no \u2014 d\n"
        decision, reason = self.run_hook({"subagent_type": "code-writer-t2", "prompt": old_four})
        self.assertEqual(decision, "deny")
        self.assertIn("fails_when", reason.split("Добавь")[0])
        self.assertIn("n/a \u2014", reason)
        for junk in ("", "   ", "\u2014", "`", "-", "`-`"):
            decision, reason = self.run_hook(
                {"subagent_type": "code-writer-t3", "prompt": old_four + f"fails_when:{junk}\n"}
            )
            self.assertEqual(decision, "deny", junk)
            self.assertIn("fails_when", reason.split("Добавь")[0])
        prose = old_four + "Add a fails_when: line with the failure signal here\n"
        decision, _ = self.run_hook({"subagent_type": "code-writer-t2", "prompt": prose})
        self.assertEqual(decision, "deny")
        decision, _ = self.run_hook(
            {"subagent_type": "code-writer-t2", "prompt": old_four},
            env={"CLAUDE_BRIEF_CHECKLIST_GATE": "0"},
        )
        self.assertEqual(decision, "allow")

    def test_checklist_does_not_gate_t1_or_test_runner(self):
        for agent in ("code-writer-t1", "test-runner"):
            decision, _ = self.run_hook({"subagent_type": agent, "prompt": "slice_id: foo"})
            self.assertEqual(decision, "allow", agent)

    def test_checklist_kill_switch_is_independent(self):
        prompt = "slice_id: foo"
        decision, _ = self.run_hook(
            {"subagent_type": "code-writer-t2", "prompt": prompt},
            env={"CLAUDE_BRIEF_CHECKLIST_GATE": "0"},
        )
        self.assertEqual(decision, "allow")
        decision, reason = self.run_hook(
            {"subagent_type": "code-writer-t2", "prompt": "no slice"},
            env={"CLAUDE_BRIEF_CHECKLIST_GATE": "0"},
        )
        self.assertEqual(decision, "deny")
        self.assertIn("slice_id", reason)
        for env in ({"CLAUDE_SLICE_GATE": "0"}, {"CLAUDE_ORCHESTRATION_GATE": "0"}):
            decision, reason = self.run_hook({"subagent_type": "code-writer-t2", "prompt": prompt}, env=env)
            self.assertEqual(decision, "deny", env)
            self.assertIn("invariant_paths", reason)

    def test_slice_gate_fires_before_checklist(self):
        decision, reason = self.run_hook({"subagent_type": "code-writer-t2", "prompt": "nothing"})
        self.assertEqual(decision, "deny")
        self.assertIn("slice_id", reason)
        self.assertNotIn("invariant_paths", reason)


class MissingBriefFieldsModuleTests(unittest.TestCase):
    """A copy of the hook without brief_fields.py must fail open, not crash."""

    def test_missing_brief_fields_module_allows_and_logs_allow_on_error(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            log_path = tmp_path / "orchestration-gate.jsonl"
            source = HOOK_PATH.read_text(encoding="utf-8")
            # Point the copy's log at the temp dir so this test never writes
            # to ~/.claude/logs; brief_fields.py is deliberately not copied.
            patched = source.replace(
                'LOG_PATH = Path.home() / ".claude" / "logs" / "orchestration-gate.jsonl"',
                f"LOG_PATH = Path({str(log_path)!r})",
            )
            self.assertNotEqual(patched, source, "LOG_PATH assignment not found to patch")
            copy_path = tmp_path / "require-orchestration.py"
            copy_path.write_text(patched, encoding="utf-8")

            payload = {
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "code-writer-t1", "prompt": "slice_id: foo"},
                "transcript_path": "/nonexistent/no-such-transcript.jsonl",
            }
            result = subprocess.run(
                [sys.executable, str(copy_path)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            decision = json.loads(result.stdout)["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "allow")

            entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(
                any(entry["decision"] == "allow-on-error" for entry in entries),
                entries,
            )


class FailOpenLogTests(unittest.TestCase):
    """A fail-open handler logs the exception type, never its text."""

    def test_undecodable_stdin_logs_type_only(self):
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                [sys.executable, str(HOOK_PATH)],
                input=b"\xff " + SECRET_MARKER.encode(),
                capture_output=True,
                env={**os.environ, "HOME": home, "USERPROFILE": home, "PYTHONIOENCODING": "utf-8:strict"},
            )
            log = (Path(home) / ".claude" / "logs" / "orchestration-gate.jsonl").read_text(encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertNotIn(SECRET_MARKER, log)
        self.assertEqual(json.loads(log)["reason"], "UnicodeDecodeError")

    def test_import_error_logs_type_only(self):
        with tempfile.TemporaryDirectory() as home:
            hooks = Path(home) / "hooks"
            hooks.mkdir()
            shutil.copy(HOOK_PATH, hooks / "require-orchestration.py")
            (hooks / "brief_fields.py").write_text(f'b"\\xff {SECRET_MARKER}".decode("utf-8")\n')
            result = subprocess.run(
                [sys.executable, str(hooks / "require-orchestration.py")],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env={**os.environ, "HOME": home, "USERPROFILE": home},
            )
            log = (Path(home) / ".claude" / "logs" / "orchestration-gate.jsonl").read_text(encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertNotIn(SECRET_MARKER, log)
        self.assertEqual(json.loads(log)["reason"], "UnicodeDecodeError")


class Utf8Tests(unittest.TestCase):
    """Хук процессом, как его зовёт Claude Code: сырой UTF-8 на stdin при кодовой странице cp1251."""

    def decide(self, loaded: bool) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as home:
            transcript = Path(home) / "сессия-И.jsonl"
            content = [{"type": "text", "text": "Исправь хуки"}]
            if loaded:
                content.append({"type": "tool_use", "name": "Skill", "input": {"skill": "task-orchestration", "args": "И"}})
            record = {"type": "assistant", "message": {"content": content}}
            transcript.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
            payload = {"tool_name": "Agent", "transcript_path": str(transcript),
                       "tool_input": {"subagent_type": "planner", "prompt": "Изучи код"}}
            env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_")}
            env.update(HOME=home, USERPROFILE=home, PYTHONUTF8="0", PYTHONIOENCODING="cp1251")
            result = subprocess.run(
                [sys.executable, "-B", str(HOOK_PATH)], capture_output=True, env=env,
                input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            log = Path(home) / ".claude" / "logs" / "orchestration-gate.jsonl"
            logged = log.read_text(encoding="utf-8") if log.exists() else ""
            self.assertNotIn("allow-on-error", logged)
            output = json.loads(result.stdout.decode("utf-8"))["hookSpecificOutput"]
            return output["permissionDecision"], logged

    def test_non_ascii_transcript_without_skill_is_denied(self):
        decision, logged = self.decide(loaded=False)
        self.assertEqual(decision, "deny")
        self.assertEqual(json.loads(logged)["decision"], "deny")

    def test_non_ascii_transcript_with_skill_is_allowed(self):
        decision, logged = self.decide(loaded=True)
        self.assertEqual((decision, logged), ("allow", ""))


MALFORMED_ATTACHMENTS = [
    {"type": "attachment", "attachment": "task-orchestration"},
    {"type": "attachment", "attachment": ["task-orchestration"]},
    {"type": "attachment", "attachment": None, "content": "task-orchestration"},
    {"type": "attachment", "attachment": {"type": "invoked_skills", "skills": "task-orchestration"}},
    {"type": "attachment", "attachment": {"type": "invoked_skills", "skills": {"name": "task-orchestration"}}},
    {"type": "attachment", "attachment": {"type": "invoked_skills", "skills": 7, "content": "task-orchestration"}},
    {"type": "attachment", "attachment": {"type": "invoked_skills", "skills": None, "content": "task-orchestration"}},
    {"type": "attachment", "attachment": {"type": "invoked_skills", "skills": [
        "task-orchestration", None, {"name": None}, {"name": 7}, {"name": ["task-orchestration"]}]}},
]


def skill_entry(name: str, content: str = "# body") -> dict:
    return {"name": name, "path": f"userSettings:{name}", "content": content}


def invoked_skills_record(*skills: dict) -> dict:
    return {"type": "attachment", "attachment": {"type": "invoked_skills", "skills": list(skills)}}


class InvokedSkillsTests(unittest.TestCase):
    """Only a skill listed in an `invoked_skills` attachment counts as loaded; a mention does not.

    The hook runs as a process, as Claude Code runs it, so a raised exception
    shows up as allow-on-error in the log.
    """

    def decide(self, records: list[dict]) -> str:
        with tempfile.TemporaryDirectory() as home:
            transcript = Path(home) / "transcript.jsonl"
            transcript.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
            payload = {"tool_name": "Agent", "transcript_path": str(transcript),
                       "tool_input": {"subagent_type": "general-purpose", "prompt": "do stuff"}}
            env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_")}
            env.update(HOME=home, USERPROFILE=home)
            result = subprocess.run(
                [sys.executable, "-B", str(HOOK_PATH)], capture_output=True, env=env,
                input=json.dumps(payload).encode("utf-8"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            log = Path(home) / ".claude" / "logs" / "orchestration-gate.jsonl"
            self.assertFalse(log.exists() and "allow-on-error" in log.read_text(encoding="utf-8"))
            return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_listed_skill_loads_it_bare_or_plugin_qualified(self):
        for name in ("task-orchestration", "plugin:task-orchestration"):
            self.assertEqual(self.decide([invoked_skills_record(skill_entry(name))]), "allow", name)

    def test_mention_and_other_attachment_types_do_not_load_it(self):
        mention = invoked_skills_record(skill_entry("docs-style", "Hand off to task-orchestration first."))
        user_text = {"type": "user", "message": {"content": [
            {"type": "text", "text": json.dumps(invoked_skills_record(skill_entry("task-orchestration")))}]}}
        other_type = {"type": "attachment", "attachment": {
            "type": "other_type", "skills": [skill_entry("task-orchestration")]}}
        for record in (mention, user_text, other_type):
            self.assertEqual(self.decide([record]), "deny", record)

    def test_malformed_attachments_are_skipped_without_failing_open(self):
        self.assertEqual(self.decide(MALFORMED_ATTACHMENTS), "deny")

    def test_valid_load_after_malformed_attachments_still_counts(self):
        valid = invoked_skills_record(skill_entry("task-orchestration"))
        self.assertEqual(self.decide([*MALFORMED_ATTACHMENTS, valid]), "allow")


if __name__ == "__main__":
    unittest.main()
