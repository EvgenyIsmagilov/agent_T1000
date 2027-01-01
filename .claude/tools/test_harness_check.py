#!/usr/bin/env python3
"""Regression tests for harness-check.py. Each test runs the script against a temporary ROOT.

The ROOT holds symlinks to the real config entries. Only a directory that a test changes is a copy.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from traceback import walk_tb
import unittest
from collections.abc import Callable
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent / "harness-check.py"
HOME = Path.home()
# OpenCode V2 держит агентов в agents/, V1 в agent/.
OPENCODE_AGENTS = "agents" if (HOME / ".config/opencode/agents").is_dir() else "agent"


def mirror(real: Path, link: Path, copies: set[Path]) -> None:
    """Make `link` a directory of symlinks to the entries of `real`. An entry in `copies` is copied."""
    link.mkdir(parents=True)
    for entry in real.iterdir():
        if entry in copies:
            shutil.copytree(entry, link / entry.name)
        else:
            (link / entry.name).symlink_to(entry)


def make_root(root: Path, copies: set[Path]) -> Path:
    for rel in (".claude", ".codex", ".config/opencode"):
        mirror(HOME / rel, root / rel, copies)
    return root


def copy_jsonc(root: Path) -> Path:
    """Replace the opencode.jsonc link under `root` with a copy and return the copy."""
    jsonc = root / ".config/opencode/opencode.jsonc"
    real = jsonc.resolve()
    jsonc.unlink()  # ссылка ведёт в настоящий конфиг, поэтому заменяем её копией в ROOT
    shutil.copyfile(real, jsonc)  # текст не держим в локальной переменной: pytest -l напечатал бы его вместе с ключом
    return jsonc


def text_digest(path: Path) -> str:
    """Return the sha256 of the text of the file, so that two versions compare without being printed."""
    return hashlib.sha256(path.read_text().encode()).hexdigest()


def problem_lines(stdout: str) -> list[str]:
    """Return the problem lines that the script prints as " - <text>"."""
    return [line[3:] for line in stdout.splitlines() if line.startswith(" - ")]


def leaks_file_text(error: BaseException, path: Path) -> bool:
    """Return True if a message, or a local of a traceback frame, in the chain of `error` repeats a run of 20 characters from the file at `path`.

    The chain is followed as the standard renderers do: `__cause__` always, `__context__` unless `__suppress_context__`.
    pytest -l and unittest --locals print these locals.
    The path itself is cut out of the text and the parts first: repr() of a Path local holds it, and a config may name its own path.
    The check lives here, not in an assert: a failing assert prints its operands, and the text must not reach the output.
    """
    own_path = str(path)
    text = path.read_text().replace(own_path, "\0")
    shown: list[str] = []
    pending: list[BaseException | None] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        shown.append(str(current))
        shown += [repr(value) for frame, _ in traceback.walk_tb(current.__traceback__) for value in frame.f_locals.values()]
        pending.append(current.__cause__)
        if not current.__suppress_context__:
            pending.append(current.__context__)
    parts = [part.replace(own_path, "\0") for part in shown]
    return any(part[i:i + 20] in text for part in parts for i in range(len(part) - 19))


def change_first_line(text: str, heading: str) -> str:
    """Append a word to the first non-blank line under `heading`."""
    lines = text.splitlines(keepends=True)
    start = lines.index(heading + "\n")
    first = next(i for i in range(start + 1, len(lines)) if lines[i].strip())
    lines[first] = lines[first].rstrip("\n") + " (changed)\n"
    return "".join(lines)


def drop_section(text: str, heading: str) -> str:
    lines = text.splitlines(keepends=True)
    start = lines.index(heading + "\n")
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("## "))
    return "".join(lines[:start] + lines[end:])


def replace_persona_forms(text: str) -> str:
    """Replace the absolute, resolved, and ~/ persona paths with a path that the check must reject."""
    persona = HOME / ".claude/persona.md"
    foreign = "/elsewhere/.claude/persona.md"  # хвост как у относительного пути ROOT: без .absolute() проверка его примет
    for form in (str(persona), str(persona.resolve()), "~/.claude/persona.md"):
        text = text.replace(form, foreign)
    return text


class HarnessCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def edit(self, path: Path, change: Callable[[str], str]) -> None:
        # Писать можно только в копию под ROOT, а не в файл по ссылке из реального конфига.
        self.assertTrue(path.resolve().is_relative_to(self.root.resolve()), str(path))
        before = text_digest(path)
        try:
            path.write_text(change(path.read_text()))
        except OSError as error:
            # В кадре write_text лежит весь новый текст (`data`): pytest -l и unittest --locals напечатали бы его вместе с ключом API.
            raise RuntimeError(f"edit could not rewrite {path.name}: {type(error).__name__}") from None
        # Хеши вместо текстов: провал assertNotEqual напечатал бы оба текста, а в opencode.jsonc лежит ключ API.
        self.assertTrue(text_digest(path) != before, f"edit changed nothing in {path}")  # иначе тест ничего не проверяет

    def check(self, root: Path, code: int) -> list[str]:
        """Run the script on `root`, assert the exit code, and return the problem lines."""
        done = subprocess.run([sys.executable, str(SCRIPT_PATH), str(root)], capture_output=True, text=True)
        self.assertEqual(done.returncode, code, done.stdout)
        return problem_lines(done.stdout)

    def test_real_configs_have_no_problems(self) -> None:
        self.assertEqual(self.check(make_root(self.root, set()), 0), [])

    def test_edit_that_changes_nothing_fails_without_file_text(self) -> None:
        jsonc = copy_jsonc(make_root(self.root, set()))
        with self.assertRaises(AssertionError) as caught:
            self.edit(jsonc, lambda t: t)
        # Порядок важен: assertTrue с `in` напечатал бы сообщение, если бы в нём был текст конфига.
        self.assertFalse(leaks_file_text(caught.exception, jsonc), f"the message repeats text of {jsonc.name}")
        self.assertTrue(jsonc.name in str(caught.exception), "the message does not name the file")

    def test_write_error_in_edit_keeps_file_text_out_of_traceback(self) -> None:
        jsonc = copy_jsonc(make_root(self.root, set()))
        jsonc.chmod(0o444)
        # Возвращаем права: на Windows rmtree не удалит файл только для чтения, а ignore_errors=True в setUp скрыл бы сбой,
        # и копия конфига с ключом осталась бы во временном каталоге. На macOS rmtree справляется и так.
        self.addCleanup(jsonc.chmod, 0o644)
        try:
            self.edit(jsonc, lambda t: t + " ")
        except Exception as error:  # assertRaises очищает кадры traceback, а проверка читает их локальные переменные
            leaked = leaks_file_text(error, jsonc)
            diagnosed = jsonc.name in str(error) and "PermissionError" in str(error)
        else:
            self.fail(f"edit did not fail on the read-only {jsonc.name}")
        # Проверки стоят вне except: иначе упавший assert потянул бы за собой цепочку с текстом конфига.
        self.assertFalse(leaked, f"the error repeats text of {jsonc.name}")
        self.assertTrue(diagnosed, f"the error does not name {jsonc.name} and the error type")

    def test_changed_line_in_constraints_names_the_section(self) -> None:
        root = make_root(self.root, {HOME / ".claude/agents"})
        self.edit(root / ".claude/agents/code-writer-t2.md", lambda t: change_first_line(t, "## Constraints"))
        self.assertEqual(self.check(root, 1), ["claude: section `Constraints` of code-writer-t2 differs from code-writer-t1"])

    def test_changed_line_in_workflow_is_not_a_problem(self) -> None:
        root = make_root(self.root, {HOME / ".claude/agents"})
        self.edit(root / ".claude/agents/code-writer-t2.md", lambda t: change_first_line(t, "## Workflow"))
        self.assertEqual(self.check(root, 0), [])

    def test_removed_verification_heading_in_codex_t1_is_a_contract_problem(self) -> None:
        root = make_root(self.root, {HOME / ".codex/agents"})
        self.edit(root / ".codex/agents/code-writer-t1.toml", lambda t: t.replace("### Verification\n", "", 1))
        self.assertEqual(self.check(root, 1), ["codex: code-writer-t1 report contract ### headings differ from claude"])

    def test_removed_bug_fixes_section_in_opencode_t3_is_a_problem(self) -> None:
        root = make_root(self.root, {HOME / ".config/opencode" / OPENCODE_AGENTS})
        self.edit(root / ".config/opencode" / OPENCODE_AGENTS / "code-writer-t3.md", lambda t: drop_section(t, "## Bug fixes"))
        self.assertIn("opencode: section `Bug fixes` missing in code-writer-t3", self.check(root, 1))

    def test_heading_inside_a_code_fence_is_not_a_section(self) -> None:
        root = make_root(self.root, {HOME / ".claude/agents"})
        fenced = "## Workflow\n\n```\n## Constraints\n```\n"
        self.edit(root / ".claude/agents/code-writer-t1.md", lambda t: t.replace("## Workflow\n", fenced, 1))
        self.assertEqual(self.check(root, 0), [])

    def test_logical_persona_path_in_jsonc_is_accepted(self) -> None:
        root = make_root(self.root, set())
        jsonc = copy_jsonc(root)
        self.edit(jsonc, lambda t: t.replace(str(HOME / ".claude/persona.md"), str(root / ".claude/persona.md")))
        self.assertEqual(self.check(root, 0), [])

    def root_without_persona(self) -> Path:
        """Return a ROOT whose opencode.jsonc names neither the logical nor the resolved persona path."""
        root = make_root(self.root, set())
        self.edit(copy_jsonc(root), replace_persona_forms)
        return root

    def test_persona_path_missing_from_jsonc_is_a_problem(self) -> None:
        root = self.root_without_persona()
        self.assertEqual(self.check(root, 1), ["opencode instructions do not include persona.md"])

    def test_relative_root_dot_reports_missing_persona_path(self) -> None:
        root = self.root_without_persona()
        # В check() нет cwd, поэтому скрипт запускается здесь напрямую.
        done = subprocess.run([sys.executable, str(SCRIPT_PATH), "."], cwd=root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertEqual(problem_lines(done.stdout), ["opencode instructions do not include persona.md"])

    def test_backup_copy_of_persona_path_in_instructions_is_a_problem(self) -> None:
        root = make_root(self.root, set())
        backup = str(root / ".claude/persona.md") + ".bak"
        self.edit(copy_jsonc(root), lambda t: t.replace(str(HOME / ".claude/persona.md"), backup))
        self.assertEqual(self.check(root, 1), ["opencode instructions do not include persona.md"])

    def test_prefixed_persona_path_in_instructions_is_a_problem(self) -> None:
        root = make_root(self.root, set())
        prefixed = "/backup" + str(root / ".claude/persona.md")
        self.edit(copy_jsonc(root), lambda t: t.replace(str(HOME / ".claude/persona.md"), prefixed))
        self.assertEqual(self.check(root, 1), ["opencode instructions do not include persona.md"])

    def test_persona_path_outside_instructions_is_a_problem(self) -> None:
        root = self.root_without_persona()
        note = str(root / ".claude/persona.md")
        jsonc = root / ".config/opencode/opencode.jsonc"
        self.edit(jsonc, lambda t: t.replace('"instructions"', f'"note": "{note}", "instructions"', 1))
        self.assertEqual(self.check(root, 1), ["opencode instructions do not include persona.md"])

    def test_unparsable_jsonc_is_a_problem(self) -> None:
        root = make_root(self.root, set())
        self.edit(copy_jsonc(root), lambda t: t.rstrip()[:-1])  # без закрывающей скобки верхнего уровня
        # Пустой allowlist добавляет строки `not available`, как и при отсутствии блока skill; здесь важны строки о jsonc.
        config_lines = [p for p in self.check(root, 1) if p.startswith(("opencode.jsonc", "opencode instructions"))]
        self.assertEqual(config_lines, ["opencode.jsonc does not parse as JSON"])

    def test_jsonc_without_instructions_list_is_a_problem(self) -> None:
        root = make_root(self.root, set())
        self.edit(copy_jsonc(root), lambda t: t.replace('"instructions"', '"instruction"', 1))
        self.assertEqual(self.check(root, 1), ["opencode.jsonc has no instructions list"])

    def test_jsonc_without_skill_block_is_a_problem(self) -> None:
        root = make_root(self.root, set())
        self.edit(copy_jsonc(root), lambda _: "[]")
        done = subprocess.run([sys.executable, str(SCRIPT_PATH), str(root)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertEqual(done.stderr, "")  # Падение скрипта дало бы Traceback в stderr.
        problems = problem_lines(done.stdout)
        self.assertIn("opencode.jsonc has no skill allowlist", problems)
        self.assertIn("opencode.jsonc has no instructions list", problems)

    def test_skill_block_without_space_after_colon_is_accepted(self) -> None:
        root = make_root(self.root, set())
        # Пробел после двоеточия не значим для JSON: блок должен находиться и без него.
        self.edit(copy_jsonc(root), lambda t: t.replace('"skill": {', '"skill":{', 1))
        self.assertEqual(self.check(root, 0), [])

    def test_skill_text_in_comment_is_not_an_allowlist(self) -> None:
        root = make_root(self.root, set())
        # Текст в комментарии не должен заменять настоящий блок; настоящий блок переименован.
        self.edit(copy_jsonc(root), lambda t: '// "skill": {\n' + t.replace('"skill": {', '"skill_renamed": {', 1))
        self.assertIn("opencode.jsonc has no skill allowlist", self.check(root, 1))

    def test_edit_that_changes_the_file_passes(self) -> None:
        path = self.root / "config.txt"
        path.write_text("a\n")
        self.edit(path, lambda t: t.replace("a", "b"))
        self.assertEqual(path.read_text(), "b\n")


    def test_edit_that_changes_nothing_fails_without_the_file_text(self) -> None:
        marker = "marker-8c1f"  # стоит вместо ключа: сообщение об ошибке не должно его печатать
        path = self.root / "config.txt"
        path.write_text(f"{marker}\n")
        try:
            self.edit(path, lambda t: t.replace("absent", "x"))
        except AssertionError as error:  # не assertRaises: он очищает переменные кадров и обрезает traceback
            message = str(error)
            frames = [frame for frame, _ in walk_tb(error.__traceback__) if frame.f_code.co_name == "edit"]
        else:
            self.fail("edit() accepted an edit that changed nothing")
        self.assertIn(str(path), message)
        self.assertNotIn(marker, message)
        # --locals и pytest -l печатают переменные кадра edit: текст файла в них попал бы в вывод.
        self.assertEqual(len(frames), 1)
        self.assertEqual([name for name, value in frames[0].f_locals.items() if marker in repr(value)], [])


    def test_forward_slash_persona_path_in_jsonc_is_accepted(self) -> None:
        root = make_root(self.root, set())
        # jsonc хранит путь через "/": обратный слеш внутри строки JSON читается как escape.
        entry = (root / ".claude/persona.md").as_posix()
        self.edit(copy_jsonc(root), lambda t: t.replace((HOME / ".claude/persona.md").as_posix(), entry))
        self.assertEqual(self.check(root, 0), [])



# Синтетический ROOT: раскладка macOS и Windows проверяется без настоящего домашнего каталога.
WRITERS = ("code-writer-t1", "code-writer-t2", "code-writer-t3")
AGENT_SECTIONS = ("Minimize before writing", "Constraints", "Final output contract", "Noise limits",
                  "Scope and isolation", "Bug fixes", "Turn budget")
AGENT_BODY = "".join(f"## {name}\n\nИгра, Анна.\n\n" for name in AGENT_SECTIONS)
SHARED_SKILLS = ("code-review", "sql", "sql-review", "debugging", "appsec-review")
TRINO_PROBLEM = "shared skill not identical in claude/codex: trino-execution"


def put(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class SyntheticRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def build(self, agent_dir: str = "agents") -> None:
        for name in WRITERS:
            put(self.root / ".claude/agents" / f"{name}.md", AGENT_BODY)
            put(self.root / ".config/opencode" / agent_dir / f"{name}.md", AGENT_BODY)
            put(self.root / ".codex/agents" / f"{name}.toml", f'name = "{name}"\ndeveloper_instructions = "Игра"\n')
        for name in SHARED_SKILLS:
            self.skill(".claude", name)
            self.skill(".codex", name)
        jsonc = {"permission": {"skill": {}}, "instructions": [(self.root / ".claude/persona.md").as_posix()]}
        put(self.root / ".config/opencode/opencode.jsonc", json.dumps(jsonc))

    def skill(self, harness: str, name: str, text: str = "Игра, Анна.\n") -> None:
        put(self.root / harness / "skills" / name / "SKILL.md", text)

    def problems(self) -> list[str]:
        """Run the script with the locale encoding, as on a Windows console: UTF-8 must not depend on it."""
        env = {key: value for key, value in os.environ.items() if key != "PYTHONIOENCODING"}
        env.update(PYTHONUTF8="0", PYTHONDONTWRITEBYTECODE="1")
        done = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), str(self.root)], capture_output=True, env=env, encoding="utf-8",
            errors="replace",
        )
        found = problem_lines(done.stdout)
        self.assertEqual(done.returncode, 1 if found else 0, done.stderr[-600:])
        return found

    def test_opencode_agents_dir_v2_is_read(self) -> None:
        self.build("agents")
        self.assertEqual(self.problems(), [])

    def test_opencode_agent_dir_v1_is_read(self) -> None:
        self.build("agent")
        self.assertEqual(self.problems(), [])

    def test_trino_skill_in_neither_harness_is_not_a_problem(self) -> None:
        self.build()
        self.assertEqual(self.problems(), [])

    def test_trino_skill_identical_in_both_is_not_a_problem(self) -> None:
        self.build()
        self.skill(".claude", "trino-execution")
        self.skill(".codex", "trino-execution")
        self.assertEqual(self.problems(), [])

    def test_trino_skill_only_in_claude_is_a_problem(self) -> None:
        self.build()
        self.skill(".claude", "trino-execution")
        self.assertEqual(self.problems(), [TRINO_PROBLEM])

    def test_trino_skill_only_in_codex_is_a_problem(self) -> None:
        self.build()
        self.skill(".codex", "trino-execution")
        self.assertIn(TRINO_PROBLEM, self.problems())

    def test_trino_skill_that_differs_is_a_problem(self) -> None:
        self.build()
        self.skill(".claude", "trino-execution")
        self.skill(".codex", "trino-execution", "другой текст\n")
        self.assertEqual(self.problems(), [TRINO_PROBLEM])


if __name__ == "__main__":
    unittest.main()
