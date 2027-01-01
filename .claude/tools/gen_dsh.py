# /// script
# requires-python = ">=3.11"
# dependencies = ["ruamel.yaml>=0.17.21"]
# ///
"""Port the Claude Code subagents into the DeepSeek Harness (DSH) desktop profile patch.

Each named subagent uses a registered Agent Preset and a `@deepseek-ai/dsh-tool-subagent` row inside the
`delegation` group of a preset. The tool owns the `cc-agent-<name>` rows, the skills dir of the
`skill-filesystem` row and `disabled: true` of the shipped `tool-subagent-fork` row (it lets the
orchestrator fork itself with its whole context, past the delegation gate) in the `preset-standard`
entry of the profile patch. Without such an entry it writes the shipped standard preset plus those
rows; with one it keeps every other row as it is (the Web editor saves its edits there) and warns
where the entry differs from the shipped preset, not for that `disabled`. A fork row the preset lacks
is reported, not added. The tool also merges the `dspark` route and missing OpenRouter models into
the existing `llm-pi-ai` entry. Every other entry, the header comments and the order stay byte for
byte as they were.

Role presets are root-level `insert` entries with the generator marker. Their plugin lists set
each role's persona, instructions and exact tool access. A colliding user-owned preset stops the
run before any write. MCP tools are omitted from every role; a global MCP client stops the run
because its tools would be inherited by all agents. The filesystem search plugin always exposes
both grep and glob, so a role requesting only one is rejected instead of receiving extra tools.
The shared working-directory tool moves into every shipped or user-defined non-role preset.
Their existing plugin lists stay intact; an explicit user-disabled global tool stays disabled.

Three more outputs, all written by --write only and shown by --dry-run:
- the `hooks-claude-code` row: a root-level `insert` entry that mounts the Claude Code hooks bridge
  with `configPath` (a missing config file is a warning, the bridge then runs no hooks);
- the skills farm (`customSkillDirs` of the skill-filesystem row): one symlink per skill dir of
  ~/.claude/skills and ~/.dsh/skills-local (local wins on a name clash). Only links this tool made
  are replaced or removed; any other file, directory or link in the farm stays and is reported;
- ~/.dsh/AGENTS.md (the user-global instructions DSH loads): ~/.claude/CLAUDE.md with every line that
  is exactly `@<path>` replaced by that file's text, mode 600, never printed.

The dry-run diff is an allowlist: the values of a few known-safe keys are shown, every other
scalar and every comment is hidden.

Usage: uv run gen_dsh.py [--dry-run | --write] [--patch-file P] [--asar P] [--agents-dir P]
         [--claude-md P] [--agents-md P] [--claude-skills P] [--dsh-skills-local P] [--skills-farm P]
         [--hooks-config P] [--backup-dir P]
"""
import argparse
import copy
import difflib
import hashlib
import io
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq, TaggedScalar
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import (
  AliasEvent, MappingEndEvent, MappingStartEvent, ScalarEvent, SequenceEndEvent, SequenceStartEvent,
)
from ruamel.yaml.representer import RoundTripRepresenter
from ruamel.yaml.scalarstring import LiteralScalarString

APP_PROCESS = "DeepSeek Harness"
PRESET_PATH = "/dsh/node_modules/@deepseek-ai/dsh-web-app/presets/standard.patch.yml"
CATALOG_PATH = "/dsh/node_modules/@earendil-works/pi-ai/dist/providers/data/openrouter.json"
PRESET_ROW_ID = "preset-standard"
PRESET_ROW_NAME = "@deepseek-ai/dsh-agent-preset"
SUBAGENT_PLUGIN = "@deepseek-ai/dsh-tool-subagent"
MCP_PLUGIN = "@deepseek-ai/dsh-mcp-client"
LLM_ROW_ID = "llm-pi-ai"
AGENT_ROW_PREFIX = "cc-agent-"
ROLE_PRESET_ROW_PREFIX = "preset-cc-agent-"
WORKING_DIRECTORY_ROW = "tool-working-directory"
WORKING_DIRECTORY_PLUGIN = "@deepseek-ai/dsh-tool-working-directory"
WEB_PACKAGE_PATH = "/dsh/node_modules/@deepseek-ai/dsh-web-app/package.json"
BASE_PATCH_PATH = "/dsh/node_modules/@deepseek-ai/dsh-base/cordis.patch.yml"
# Эти плагины публикуют сервисы, а не инструменты для модели.
# Исполнитель native тоже сервис: он выбирает, как выполняются видимые инструменты, и инструмент для модели не регистрирует.
# Исполнитель ptc регистрирует run_code, поэтому в этот набор его добавлять нельзя: проверка должна его отклонять.
NON_MODEL_TOOL_PLUGINS = frozenset({
  "@deepseek-ai/dsh-tool-call-timeout-policy", "@deepseek-ai/dsh-tool-cordis/host",
  "@deepseek-ai/dsh-tool-subagent/model-selection-settings",
  "@deepseek-ai/dsh-tool-executor-native",
})
FORK_ROW_ID = "tool-subagent-fork"  # через неё оркестратор форкает сам себя в обход шлюза делегирования
MARKER = "generated by ~/.claude/tools/gen_dsh.py, do not edit: rerun the tool"
# Подмена тега `!!js` на время разбора: старые ruamel портят его при записи (`!%21js`).
STAND_IN = "!gen-dsh-js"

# Мост хуков монтируется строкой в корневой `insert`, не обычной записью и не внутри пресета.
# Доказательства (app.asar, dsh 0.2.0-rc.2):
# - dsh-app-boot, applyEntryPatches: запись без `insert` лишь переопределяет уже объявленную строку
#   по id, а если такой строки нет в бандлах, предупреждает ("patch: entry %C not found") и пропускается;
#   `insert` без id дописывает строки в корень композиции.
# - README dsh-hooks-claude-code: "One config applies to the whole process"; слушатели событий агента
#   (agent/pre-step, tools/pre-execute, subagent/start, ...) вешаются на контекст самого плагина.
#   По README dsh-scope слушатель корня не помечен ключом агента и получает события каждого агента,
#   субагентов тоже; строка внутри пресета была бы дочерним плагином одного агента.
# - Бандл dsh-base монтирует перехватчики цепочки инструментов (repeat-tool-reminder, timeout-policy)
#   строками корня, а корневая строка `permission` берёт те же сервисы, что нужны мосту
#   (shell, sessionProjections): в корне он активируется.
HOOKS_ROW_ID = "hooks-claude-code"
HOOKS_PLUGIN = "@deepseek-ai/dsh-hooks-claude-code"
# Не линкуются из ~/.claude/skills (список задан владельцем); первые два приходят из skills-local.
SKIPPED_SKILLS = frozenset({
  "task-orchestration", "code-tier-assessment", "mcp-servers", "magi", "writing-great-agents",
  "writing-great-skills", "synced",
})
INSTRUCTIONS_HEADER = (
  "<!-- generated by ~/.claude/tools/gen_dsh.py from ~/.claude/CLAUDE.md, do not edit: rerun the tool -->\n\n"
)
PRIVATE_MODE = 0o600  # в AGENTS.md лежит личная персона

# Порядок = порядок строк в таблице и порядок рядов в группе delegation.
LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")  # от слабого к сильному


@dataclass(frozen=True)
class Role:
  route: str  # имя маршрута в llm-pi-ai
  model: str
  effort: str | None  # запрошенный reasoningEffort; None = не задавать


ROLES: dict[str, Role] = {
  "reviewer": Role("openrouter", "google/gemini-4-argon", "xhigh"),
  "planner": Role("openrouter", "~google/gemini-pro-latest", "high"),
  "finding-verifier": Role("openrouter", "~z-ai/glm-latest", "low"),
  "bug-investigator": Role("openrouter", "~google/gemini-pro-latest", "high"),
  "test-runner": Role("dspark", "deepseek-v4-flash", None),
  "web-researcher": Role("dspark", "deepseek-v4-flash", None),
  "docs-researcher": Role("openrouter", "~google/gemini-pro-latest", "high"),
  "code-writer-t1": Role("dspark", "deepseek-v4-flash", None),
  "code-writer-t2": Role("openrouter", "deepseek/deepseek-v4.1-flash-1017", "medium"),
  "code-writer-t3": Role("openrouter", "moonshotai/kimi-k3.1-pro", "high"),
}

TOOL_MAP = {
  "Read": "read", "Write": "write", "Edit": "edit", "Bash": "bash", "Grep": "grep",
  "Glob": "glob", "WebSearch": "web_search", "WebFetch": "web_fetch", "Skill": "skill",
}

PERSONA_HEADER = """\
You run inside DeepSeek Harness (DSH), not Claude Code. The role text below was written for Claude Code.
Tool names in it follow Claude Code: Read=read, Write=write, Edit=edit, Bash=bash, Grep=grep, Glob=glob, WebSearch=web_search, WebFetch=web_fetch, Skill=skill; mcp__* names are unchanged.
"The parent" and "the main agent" mean the DSH orchestrator that delegated this task to you.
There is no maxTurns limit here: stay within the intent of the role.
No Claude Code frontmatter hooks or permission modes apply in DSH: a read-only, allowlist or guard rule in the role text below is your own discipline here, the harness does not enforce it."""

DSPARK_ROUTE: dict[str, Any] = {
  "displayName": "Local Spark",
  "apiKeyEnv": "DSPARK_API_KEY",
  "api": "openai-completions",
  "baseURL": "http://192.168.108.187:8000/v1",
  "models": [{
    "id": "deepseek-v4-flash", "name": "DeepSeek V4 Flash",
    "contextWindow": 65536, "maxTokens": 8192, "input": ["text"],
  }],
}


class GeneratorError(Exception):
  """A condition that must stop the run before anything is written."""


def reason(e: Exception) -> str:
  """Short cause of an OSError or UnicodeDecodeError; either may lack strerror or reason."""
  return str(getattr(e, "strerror", None) or getattr(e, "reason", None) or type(e).__name__)


@dataclass(frozen=True)
class RoleLine:
  name: str
  route: str
  model: str
  requested: str | None
  effort: str | None
  tools: list[str]
  body: str  # текст роли из файла агента, без шапки DSH
  omitted: tuple[str, ...] = ()  # MCP-инструменты, убранные из пресета: текст роли может их упоминать


@dataclass(frozen=True)
class Paths:
  patch_file: Path
  asar: Path
  agents_dir: Path
  claude_md: Path
  agents_md: Path
  claude_skills: Path
  local_skills: Path
  farm: Path
  hooks_config: Path
  backup_dir: Path  # сюда уходят копии заменяемых файлов, не рядом с ними


@dataclass(frozen=True)
class Inputs:
  preset: Any  # строка preset-standard из asar, без правок (узлы ruamel не типизированы)
  roles: list[RoleLine]
  skills_dir: str
  hooks_config: str
  other_presets: list[Any] = field(default_factory=list)  # остальные поставляемые пресеты
  global_working_directory: bool = True
  global_entries: list[Any] = field(default_factory=list)  # действующее дерево base + Web, без пользовательского патча


@dataclass
class Result:
  text: str
  roles: list[RoleLine]  # роли как записаны: без MCP-инструментов
  changes: list[tuple[str, str]] = field(default_factory=list)
  warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FarmPlan:
  path: Path
  roots: tuple[Path, Path]  # каталоги навыков Claude Code и skills-local: ссылки на них делает этот инструмент
  wanted: dict[str, Path]  # имя ссылки -> каталог навыка
  ops: list[tuple[str, str]]  # (add | update | remove, имя ссылки)
  unchanged: int


@dataclass(frozen=True)
class InstructionsPlan:
  path: Path
  old: bytes | None  # None = файла нет
  old_mode: int | None
  new: bytes

  @property
  def state(self) -> str:
    if self.old is None:
      return "add"
    return "unchanged" if self.old == self.new and self.old_mode == PRIVATE_MODE else "update"


@dataclass
class Plan:
  old_text: str
  result: Result
  warnings: list[str]
  farm: FarmPlan
  instructions: InstructionsPlan


# --- asar и каталог моделей ------------------------------------------------------------------

def read_asar(asar: Path, inner: str) -> bytes:
  """Read one file out of an asar archive (Chromium-pickle header, see the module notes)."""
  try:
    with asar.open("rb") as f:
      head = f.read(16)
      data_base = 8 + struct.unpack_from("<I", head, 4)[0]
      node: Any = json.loads(f.read(struct.unpack_from("<I", head, 12)[0]))  # JSON без схемы
      for part in inner.strip("/").split("/"):
        node = node["files"][part]
      if node.get("unpacked"):
        content = Path(f"{asar}.unpacked", inner.strip("/")).read_bytes()
      else:
        f.seek(data_base + int(node["offset"]))
        content = f.read(int(node["size"]))
  except (OSError, ValueError, KeyError, TypeError, struct.error) as e:
    raise GeneratorError(f"cannot read {inner} from {asar}: {type(e).__name__}: {e}") from None
  expected = (node.get("integrity") or {}).get("hash")
  if expected and not node.get("unpacked") and hashlib.sha256(content).hexdigest() != expected:
    raise GeneratorError(f"{inner} in {asar} does not match its integrity hash")
  return content


def load_catalog(asar: Path) -> dict[str, Any]:
  """OpenRouter models by id, merged over all api types of the catalog.

  Keys may carry a record-type prefix (DSH 0.2.1-rc.2): 'chat:' is stripped, 'image:' is skipped.
  """
  try:
    raw = json.loads(read_asar(asar, CATALOG_PATH))
  except ValueError:
    raise GeneratorError(f"{CATALOG_PATH} in {asar} is not valid JSON") from None
  if not isinstance(raw, dict) or not all(isinstance(v, dict) for v in raw.values()):
    raise GeneratorError(f"{CATALOG_PATH} has an unexpected shape")
  return {
    key.removeprefix("chat:"): model
    for models in raw.values()
    for key, model in models.items()
    if not key.startswith("image:")
  }


def supported_levels(model: dict[str, Any]) -> list[str]:
  """Thinking levels the model offers; mirrors getSupportedThinkingLevels of dsh-llm-pi-ai."""
  if not model.get("reasoning"):
    return ["off"]
  level_map = model.get("thinkingLevelMap") or {}
  return [
    level for level in LEVELS
    if (level_map[level] is not None if level in level_map else level not in ("xhigh", "max"))
  ]


def clamp_effort(model: dict[str, Any], requested: str) -> str | None:
  """Nearest supported level to `requested` (a tie goes up); None if the model has none."""
  if requested not in LEVELS:
    raise GeneratorError(f"unknown reasoning effort '{requested}'")
  candidates = [l for l in supported_levels(model) if l != "off" or requested == "off"]
  if not candidates:
    return None
  at = LEVELS.index(requested)
  return min(candidates, key=lambda l: (abs(LEVELS.index(l) - at), -LEVELS.index(l)))


# --- файлы агентов ---------------------------------------------------------------------------

def map_tools(agent: str, names: list[str]) -> list[str]:
  out = []
  for name in names:
    if name in TOOL_MAP:
      out.append(TOOL_MAP[name])
    elif name.startswith("mcp__"):
      out.append(name)
    else:
      raise GeneratorError(f"{agent}: unknown tool '{name}' (not in the Claude -> DSH map)")
  return out


def parse_agent(path: Path) -> tuple[list[str], str, bool]:
  """(DSH tool names, body, has frontmatter hooks) of a Claude Code agent file; the rest is ignored."""
  try:
    text = path.read_text(encoding="utf-8")
  except OSError as e:
    raise GeneratorError(f"cannot read agent file {path}: {reason(e)}") from None
  m = re.fullmatch(r"---\n(.*?)\n---\n(.*)", text, re.S)
  if m is None:
    raise GeneratorError(f"{path}: no frontmatter")
  # Только поля верхнего уровня: description бывает не валидным YAML, hooks вложен.
  fields = dict(re.findall(r"^([A-Za-z][\w-]*):[ \t]*(.*)$", m[1], re.M))
  if fields.get("name") != path.stem:
    raise GeneratorError(f"{path}: frontmatter name '{fields.get('name')}' differs from file name")
  names = [t.strip() for t in fields.get("tools", "").split(",") if t.strip()]
  body = m[2].strip("\n")
  if not names or not body:
    raise GeneratorError(f"{path}: empty `tools` or body")
  return map_tools(path.stem, names), body, "hooks" in fields


def build_roles(agents_dir: Path, catalog: dict[str, Any]) -> tuple[list[RoleLine], list[str]]:
  lines: list[RoleLine] = []
  warnings: list[str] = []
  for name, role in ROLES.items():
    tools, body, hooks = parse_agent(agents_dir / f"{name}.md")
    if hooks:
      warnings.append(
        f"{name}: frontmatter hooks are not ported (DSH has none); its tools run without those guards"
      )
    effort = role.effort
    if role.route == "openrouter":
      model = catalog.get(role.model)
      if model is None:
        # Уровни неизвестны, неподдержанный уровень мог бы упасть на запуске: effort не задаём.
        effort = None
        warnings.append(
          f"{name}: model '{role.model}' is not in the DSH catalog; effort omitted, supported levels unknown"
        )
      elif role.effort is not None:
        effort = clamp_effort(model, role.effort)
        if effort != role.effort:
          use = f"using '{effort}'" if effort else "no reasoning levels, effort omitted"
          warnings.append(f"{name}: effort '{role.effort}' is not supported by {role.model}; {use}")
    lines.append(RoleLine(name, role.route, role.model, role.effort, effort, tools, body))
  return lines, warnings


def persona_text(line: RoleLine) -> str:
  """DSH header, the tools the role text may still mention but cannot call, then the role text."""
  head = PERSONA_HEADER
  if line.omitted:
    head += f"\nNot available to you here, even if the role text below mentions them: {', '.join(line.omitted)}."
  return f"{head}\n\n{line.body}\n"


def agent_row(line: RoleLine) -> dict[str, Any]:
  options = {"provider": line.route, "model": line.model}
  if line.effort:
    options["reasoningEffort"] = line.effort
  return {
    "id": AGENT_ROW_PREFIX + line.name,
    "name": SUBAGENT_PLUGIN,
    "config": {
      "provider": "spawn",
      "toolName": line.name,
      "agentPreset": AGENT_ROW_PREFIX + line.name,
      "agentOptions": options,
      "backgroundMode": "continuable",
    },
  }


def role_preset_entry(line: RoleLine, skills_dir: str) -> dict[str, Any]:
  """Register one role's exact capabilities without inheriting the parent's preset."""
  tools = set(line.tools)
  if ("grep" in tools) != ("glob" in tools):
    raise GeneratorError(f"{line.name}: grep and glob must be enabled together; the DSH plugin registers both")
  plugins: list[dict[str, Any]] = [
    {"id": "persona", "name": "@deepseek-ai/dsh-persona",
     "config": {"prefix": LiteralScalarString(persona_text(line))}},
    {"id": "agent-instructions", "name": "@deepseek-ai/dsh-agent-instructions",
     "config": {"maxBytes": 65536}},
  ]
  if tools & {"read", "write", "edit"}:
    plugins.append({
      "id": "tool-fs", "name": "@deepseek-ai/dsh-tool-fs",
      "config": {"read": "read" in tools, "readImage": False, "write": "write" in tools, "edit": "edit" in tools},
    })
  if "bash" in tools:
    plugins.append({"id": "tool-bash", "name": "@deepseek-ai/dsh-tool-bash"})
  if "grep" in tools:
    plugins.append({
      "id": "tool-fs-search", "name": "@deepseek-ai/dsh-tool-fs-search",
      "config": {"sampleOverCapGlobResults": False},
    })
  if "skill" in tools:
    plugins.extend([
      {"id": "skill-filesystem", "name": "@deepseek-ai/dsh-skill-filesystem",
       "config": {"customSkillDirs": [skills_dir]}},
      {"id": "tool-skill", "name": "@deepseek-ai/dsh-tool-skill"},
    ])
  if tools & {"web_search", "web_fetch"}:
    plugins.append({
      "id": "tool-web", "name": "@deepseek-ai/dsh-tool-web",
      "config": {"search": "web_search" in tools, "fetch": "web_fetch" in tools},
    })
  return {"insert": [{
    "id": ROLE_PRESET_ROW_PREFIX + line.name, "name": PRESET_ROW_NAME,
    "config": {"id": AGENT_ROW_PREFIX + line.name, "plugins": plugins},
  }]}


# --- YAML ------------------------------------------------------------------------------------

class _Representer(RoundTripRepresenter):
  pass


# Приложение пишет `null`, ruamel по умолчанию пустое значение.
_Representer.add_representer(
  type(None), lambda self, data: self.represent_scalar("tag:yaml.org,2002:null", "null")
)


def _yaml() -> YAML:
  yaml = YAML(typ="rt")
  yaml.Representer = _Representer
  yaml.preserve_quotes = True
  yaml.width = 4096  # не переносить длинные строки
  yaml.indent(mapping=2, sequence=4, offset=2)  # стиль записи самого приложения
  return yaml


def load(text: str, what: str) -> Any:
  try:
    return _yaml().load(text.replace("!!js", STAND_IN))
  except YAMLError as e:
    # Только класс ошибки и строка: problem/context у ruamel цитируют значения из файла
    # (DuplicateKeyError печатает оба значения ключа), а среди них бывают секреты.
    mark = getattr(e, "problem_mark", None)
    where = f" at line {mark.line + 1}" if mark is not None else ""
    raise GeneratorError(f"cannot parse {what}: {type(e).__name__}{where}") from None


def _plain(node: Any) -> Any:
  if isinstance(node, dict):
    return {str(k): _plain(v) for k, v in node.items()}
  if isinstance(node, list):
    return [_plain(v) for v in node]
  if isinstance(node, TaggedScalar):
    return ["tag", str(node.tag).replace(STAND_IN, "!!js"), _plain(node.value)]
  if isinstance(node, str):
    return str(node).replace(STAND_IN, "!!js")
  return node


def canon(node: Any) -> str:
  """Comparable form of a node: values and order, no comments or formatting."""
  return json.dumps(_plain(node), ensure_ascii=False, default=str)


def render_entry(entry: Any, marker: str | None = None) -> str:
  """Text of one root-sequence entry in the style the app writes (dash at column 0)."""
  buf = io.StringIO()
  _yaml().dump(entry, buf)  # корень отдельной записи = mapping; корень-список ruamel отступает
  lines = buf.getvalue().replace(STAND_IN, "!!js").splitlines()
  first = f"- {lines[0]}" + (f"  # {marker}" if marker else "")
  return "\n".join([first, *(f"  {l}" if l.strip() else l for l in lines[1:])]) + "\n"


# --- текст патч-файла ------------------------------------------------------------------------

def split_entries(text: str) -> tuple[str, list[str], list[int]]:
  """Header, one chunk per root-level `- ` entry, and the first line of each chunk."""
  lines = text.splitlines(keepends=True)
  starts = [i for i, line in enumerate(lines) if re.match(r"-([ \t]|$)", line)]
  bounds = [*starts, len(lines)]
  header = "".join(lines[: starts[0]]) if starts else text
  chunks = ["".join(lines[a:b]) for a, b in zip(bounds, bounds[1:])]
  return header, chunks, starts


def split_gap(chunk: str) -> tuple[str, str]:
  """Entry body and its trailing blank / column-0 comment lines (kept verbatim)."""
  lines = chunk.splitlines(keepends=True)
  end = len(lines)
  while end > 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
    end -= 1
  return "".join(lines[:end]), "".join(lines[end:])


def has_marker(chunk: str) -> bool:
  """Marker on the first line of the entry, or on an indented comment-only line right under `- insert:`."""
  lines = chunk.splitlines()
  first = lines[0] if lines else ""
  second = lines[1] if len(lines) > 1 else ""
  return _MARKER_COMMENT.search(first) is not None or (
    first.rstrip() == "- insert:" and second[:1] in (" ", "\t") and _MARKER_COMMENT.fullmatch(second) is not None
  )


def last_index(entries: Sequence[Any], row_id: str) -> int | None:
  found = [
    i for i, e in enumerate(entries)
    if isinstance(e, dict) and e.get("id") == row_id and "insert" not in e
  ]
  return found[-1] if found else None


def is_model_tool_plugin(name: str) -> bool:
  """Recognize DSH tool providers, keeping known host-only service entry points."""
  return name not in NON_MODEL_TOOL_PLUGINS and (
    name == MCP_PLUGIN or name.startswith(("@deepseek-ai/dsh-tool-", "@deepseek-ai/dsh-experimental-tool-"))
    or name.endswith("/tools")
  )


def effective_global_entries(patches: Sequence[Any], initial: Sequence[Any] = ()) -> list[Any]:
  """Resolve root/group insertions and whole-field overrides in DSH patch order."""
  tree = copy.deepcopy(list(initial))
  by_id: dict[str, Any] = {}

  def index(rows: Sequence[Any]) -> None:
    for row in rows:
      if not isinstance(row, dict):
        raise GeneratorError("global composition contains a non-mapping entry")
      if isinstance(row.get("id"), str):
        by_id[row["id"]] = row
      if row.get("group") is True:
        if not isinstance(row.get("config"), list):
          raise GeneratorError("global group has no child list; cannot verify tool inheritance")
        index(row["config"])

  index(tree)
  for patch in copy.deepcopy(list(patches)):
    if not isinstance(patch, dict):
      raise GeneratorError("global patch contains a non-mapping entry")
    row_id = patch.get("id")
    if row_id is not None and not isinstance(row_id, str):
      raise GeneratorError("global row has a non-string id; cannot verify tool inheritance")
    if "insert" in patch:
      inserted = patch["insert"]
      if not isinstance(inserted, list):
        raise GeneratorError("global insert has no child list; cannot verify tool inheritance")
      if row_id:
        target = by_id.get(row_id)
        if target is None or target.get("group") is not True:
          raise GeneratorError("cannot resolve global insert target; cannot verify tool inheritance")
        target.setdefault("config", []).extend(inserted)
      else:
        tree.extend(inserted)
      index(inserted)
      continue
    target = by_id.get(row_id)
    if target is None:
      # Отдельная именованная строка может ссылаться на внешний бандл: считаем её потенциально действующей.
      if isinstance(patch.get("name"), str):
        tree.append(patch)
        index([patch])
      elif patch.get("disabled") is False:
        raise GeneratorError("cannot resolve enabled global row; cannot verify tool inheritance")
      continue
    if patch.get("name") and patch["name"] != target.get("name"):
      continue  # DSH пропускает патч, если имя плагина не совпадает.
    target.update({k: v for k, v in patch.items() if k not in {"id", "name"}})
  return tree


def active_global_rows(entries: Sequence[Any], depth: int = 0) -> list[tuple[Any, int]]:
  """Walk active host groups; Agent Preset child lists belong to their own scopes."""
  found: list[tuple[Any, int]] = []
  for row in entries:
    if not isinstance(row, dict):
      raise GeneratorError("global composition contains a non-mapping entry")
    if row.get("disabled") is True:
      continue
    found.append((row, depth))
    if row.get("group") is True:
      if not isinstance(row.get("config"), list):
        raise GeneratorError("global group has no child list; cannot verify tool inheritance")
      found.extend(active_global_rows(row["config"], depth + 1))
  return found


def reject_global_tools(entries: Sequence[Any], *, allow_working_directory: bool = False) -> None:
  """Refuse inherited model tools; conditional enablement is potentially active."""
  for row, _ in active_global_rows(entries):
    name = row.get("name", "")
    if not isinstance(name, str):
      raise GeneratorError("global plugin has no name; cannot verify tool inheritance")
    if allow_working_directory and name == WORKING_DIRECTORY_PLUGIN:
      continue
    if name == MCP_PLUGIN:
      raise GeneratorError("global MCP tools would be inherited by every role; move the client into a non-role preset")
    if is_model_tool_plugin(name):
      raise GeneratorError("global model-facing tools would be inherited by every role; move them into a non-role preset")


def omit_mcp(roles: list[RoleLine]) -> tuple[list[RoleLine], list[str]]:
  """MCP clients expose whole servers; omit MCP instead of granting extra tools."""
  kept: list[RoleLine] = []
  warnings: list[str] = []
  for role in roles:
    gone = [t for t in role.tools if t.startswith("mcp__")]
    if not gone:
      kept.append(role)
      continue
    left = [t for t in role.tools if t not in gone]
    if not left:
      raise GeneratorError(f"{role.name}: no tools left after omitting MCP tools: {', '.join(gone)}")
    kept.append(replace(role, tools=left, omitted=tuple(gone)))
    warnings.append(
      f"{role.name}: omitted {', '.join(gone)}: MCP tools are not included in generated role presets"
    )
  return kept, warnings


def role_preset_index(entries: Sequence[Any], chunks: list[str], line: RoleLine) -> int | None:
  """Find only this tool's single-row insert; reject a user-owned collision."""
  row_id, preset_id = ROLE_PRESET_ROW_PREFIX + line.name, AGENT_ROW_PREFIX + line.name
  found: int | None = None

  def matches(row: Any) -> bool:
    if not isinstance(row, dict):
      return False
    config = row.get("config")
    return row.get("id") == row_id or (
      row.get("name") == PRESET_ROW_NAME and isinstance(config, dict) and config.get("id") == preset_id
    ) or any(matches(r) for r in row.get("insert", [])) or (
      row.get("group") is True and isinstance(config, list) and any(matches(r) for r in config)
    )

  for i, entry in enumerate(entries):
    if not matches(entry):
      continue
    inserted = entry.get("insert")
    owned = (
      set(entry) == {"insert"} and isinstance(inserted, list) and len(inserted) == 1
      and isinstance(inserted[0], dict) and inserted[0].get("id") == row_id
      and inserted[0].get("name") == PRESET_ROW_NAME
      and isinstance(inserted[0].get("config"), dict) and inserted[0]["config"].get("id") == preset_id
      and has_marker(chunks[i])
    )
    if not owned or found is not None:
      raise GeneratorError(f"{row_id}: refusing to replace an unowned role preset or duplicate definition")
    found = i
  return found


# --- сборка preset-standard ------------------------------------------------------------------

def find_row(rows: Any, row_id: str, name: str, what: str, hint: str) -> Any:
  row = next((r for r in rows if isinstance(r, dict) and r.get("id") == row_id), None)
  if row is None or row.get("name") != name:
    raise GeneratorError(f"{what} has no row '{row_id}' ({name}); {hint}")
  return row


def locate(preset: Any, what: str, hint: str) -> tuple[Any, Any]:
  """The skill-filesystem row and the delegation group of a preset entry."""
  config = preset.get("config") if isinstance(preset, dict) else None
  plugins = config.get("plugins") if isinstance(config, dict) else None
  if not isinstance(plugins, list):
    raise GeneratorError(f"{what} has no config.plugins list; {hint}")
  skills = find_row(plugins, "skill-filesystem", "@deepseek-ai/dsh-skill-filesystem", what, hint)
  group = find_row(plugins, "delegation", "cordis:group", what, hint)
  if group.get("group") is not True or not isinstance(group.get("config"), list):
    raise GeneratorError(f"{what}: row 'delegation' is not a group; {hint}")
  return skills, group


def load_shipped_preset(asar: Path) -> Any:
  text = read_asar(asar, PRESET_PATH).decode("utf-8")
  rows = [
    row for e in load(text, "shipped standard preset") if isinstance(e, dict)
    for row in e.get("insert") or []
  ]
  row = next((r for r in rows if isinstance(r, dict) and r.get("id") == PRESET_ROW_ID), None)
  config = row.get("config") if row else None
  if (row is None or row.get("name") != PRESET_ROW_NAME or not isinstance(config, dict)
      or config.get("id") != "standard" or not isinstance(config.get("plugins"), list)):
    raise GeneratorError(f"shipped standard preset: row '{PRESET_ROW_ID}' is missing or changed")
  return row


def load_other_presets(asar: Path) -> tuple[list[Any], bool, list[Any]]:
  """Read every Web bundle preset and the effective shared working-directory switch."""
  try:
    metadata = json.loads(read_asar(asar, WEB_PACKAGE_PATH))
    patches = metadata["dsh"]["bundle"]["patch"]
  except (ValueError, KeyError, TypeError):
    raise GeneratorError("Web bundle patch list is missing or changed") from None
  if not isinstance(patches, list) or not all(isinstance(p, str) and p.startswith("./") and ".." not in p for p in patches):
    raise GeneratorError("Web bundle patch list has unsupported paths")
  base = load(read_asar(asar, BASE_PATCH_PATH).decode("utf-8"), "shipped base patch")
  root_rows = [r for e in base for r in e.get("insert", [e])]
  workdir = next((r for r in root_rows if r.get("id") == WORKING_DIRECTORY_ROW), None)
  if workdir is None or workdir.get("name") != WORKING_DIRECTORY_PLUGIN or workdir.get("disabled", False) not in (True, False):
    raise GeneratorError("shipped working-directory tool is missing or changed")
  enabled = workdir.get("disabled") is not True
  presets: list[Any] = []
  patches_to_apply = list(base)
  for relative in patches:
    inner = str(PurePosixPath(WEB_PACKAGE_PATH).parent / relative[2:])
    entries = load(read_asar(asar, inner).decode("utf-8"), "shipped Web bundle patch")
    patches_to_apply.extend(entries)
    for entry in entries:
      for row in entry.get("insert", [entry]):
        if row.get("name") == PRESET_ROW_NAME and row.get("id") != PRESET_ROW_ID:
          presets.append(row)
        if row.get("id") == WORKING_DIRECTORY_ROW and "disabled" in row:
          if row["disabled"] not in (True, False):
            raise GeneratorError("shipped working-directory tool has a conditional switch")
          enabled = not row["disabled"]
  return presets, enabled, effective_global_entries(patches_to_apply)


def preserve_working_directory(
  data: Sequence[Any], chunks: list[str], inputs: Inputs, standard: Any
) -> list[tuple[int | None, Any, Any]]:
  """Move the inherited tool into all non-role presets, keeping their effective child lists."""
  enabled = inputs.global_working_directory
  migration = False
  for i, entry in enumerate(data):
    if "insert" in entry and entry.get("id"):
      continue  # Такая запись добавляет строки в группу, а не в корень.
    for row in entry.get("insert", [entry]):
      if row.get("name") == WORKING_DIRECTORY_PLUGIN and row.get("id") != WORKING_DIRECTORY_ROW:
        raise GeneratorError("another global working-directory tool would be inherited; move it into a non-role preset")
      if row.get("id") == WORKING_DIRECTORY_ROW:
        if set(row) - {"id", "name", "disabled"} or row.get("name", WORKING_DIRECTORY_PLUGIN) != WORKING_DIRECTORY_PLUGIN:
          raise GeneratorError("global working-directory row has unsupported edits; nothing written")
        if "disabled" in row:
          if row["disabled"] not in (True, False):
            raise GeneratorError("global working-directory row has a conditional switch; nothing written")
          enabled = not row["disabled"]
        migration = has_marker(chunks[i]) and row.get("disabled") is True
  if not enabled and not migration:
    return []
  effective = effective_global_entries(data, inputs.global_entries)
  if any(row.get("name") == PRESET_ROW_NAME and depth > 0 for row, depth in active_global_rows(effective)):
    raise GeneratorError("active nested Agent Preset prevents safe working-directory migration; nothing written")

  def add_tool(preset: Any) -> None:
    config = preset.get("config")
    plugins = config.get("plugins") if isinstance(config, dict) else None
    if not isinstance(plugins, list):
      raise GeneratorError("non-role preset has no plugin list; cannot preserve working-directory access")
    rows = rows_by_id(preset)
    if any(r.get("name") == WORKING_DIRECTORY_PLUGIN and r.get("disabled") is not True for r in rows.values()):
      return
    row_id = "cc-inherited-working-directory"
    if row_id in rows:
      raise GeneratorError("non-role preset has an unowned working-directory row collision")
    plugins.append({"id": row_id, "name": WORKING_DIRECTORY_PLUGIN})

  add_tool(standard)
  definitions = {p["id"]: copy.deepcopy(p) for p in inputs.other_presets}
  locations: dict[str, tuple[int, int | None]] = {}
  for i, entry in enumerate(data):
    if "insert" in entry and entry.get("id"):
      continue
    for j, row in enumerate(entry.get("insert", [entry])):
      row_id = row.get("id")
      if row.get("name") == PRESET_ROW_NAME and row_id != PRESET_ROW_ID:
        if row.get("config", {}).get("id") in {AGENT_ROW_PREFIX + r.name for r in inputs.roles}:
          continue
        definitions[row_id] = copy.deepcopy(row)
        locations[row_id] = (i, j if "insert" in entry else None)
      elif row_id in definitions:
        definitions[row_id].update(copy.deepcopy(row))
        locations[row_id] = (i, j if "insert" in entry else None)
  changed: dict[int, Any] = {}
  added: list[tuple[int | None, Any, Any]] = []
  for row_id, preset in definitions.items():
    before = canon(preset)
    add_tool(preset)
    if canon(preset) == before:
      continue
    if row_id not in locations:
      added.append((None, None, preset))
      continue
    i, j = locations[row_id]
    target = changed.setdefault(
      i, load(_MARKER_COMMENT.sub("", split_gap(chunks[i])[0], count=1), "non-role preset entry")[0]
    )
    if j is None:
      # Патч config заменяет весь config, поэтому сохраняем полный действующий список.
      target["config"] = preset["config"]
    else:
      target["insert"][j]["config"] = preset["config"]
  updates = [(i, data[i], row) for i, row in changed.items()]
  if enabled:
    added.append((None, None, {"id": WORKING_DIRECTORY_ROW, "disabled": True}))
  return [*updates, *added]


def is_agent_row(row: Any) -> bool:
  return isinstance(row, dict) and str(row.get("id", "")).startswith(AGENT_ROW_PREFIX)


def is_fork_row(row: Any) -> bool:
  return isinstance(row, dict) and row.get("id") == FORK_ROW_ID


def build_preset(
  shipped: Any, existing: Any, rows: list[dict[str, Any]], skills_dir: str
) -> tuple[Any, list[str]]:
  """The entry to write, with its warnings: the existing one if there is one (its edits stay), else the
  shipped row.

  Only the generator's part is refreshed: the cc-agent rows, the skills dir of skill-filesystem and
  `disabled` of the fork row, which would let the orchestrator fork itself past the delegation gate."""
  shipped_where = ("shipped standard preset", "the app layout changed")
  _, shipped_group = locate(shipped, *shipped_where)
  spawn = find_row(shipped_group["config"], "tool-subagent", SUBAGENT_PLUGIN, *shipped_where)
  if not isinstance(spawn.get("config"), dict) or spawn["config"].get("provider") != "spawn":
    raise GeneratorError("shipped standard preset: row 'tool-subagent' no longer uses spawn")
  if existing is None:
    preset, where = copy.deepcopy(shipped), shipped_where
  else:
    where = (f"existing {PRESET_ROW_ID} entry", "restore the row or delete the entry")
    preset = copy.deepcopy(existing)
  skills, group = locate(preset, *where)
  # Конфиг строки skill-filesystem не заменяем, а дополняем: чужие ключи и каталоги остаются.
  config = skills.setdefault("config", {})
  if not isinstance(config, dict) or not isinstance(config.get("customSkillDirs", []), list):
    raise GeneratorError(f"{where[0]}: row 'skill-filesystem' has an unexpected config")
  dirs = config.setdefault("customSkillDirs", [])
  if skills_dir not in dirs:
    dirs.append(skills_dir)
  children = group["config"]
  for i in reversed(range(len(children))):
    if is_agent_row(children[i]):
      del children[i]
  children.extend(rows)
  fork = next((c for c in children if is_fork_row(c)), None)
  if fork is None:  # строки нет в группе: не выдумываем её
    return preset, [
      f"{PRESET_ROW_ID}: row '{FORK_ROW_ID}' is missing from the delegation group; "
      "not added, so it could not be disabled"
    ]
  if "disabled" in fork:
    fork["disabled"] = True
  else:
    fork.insert(2, "disabled", True)  # как в поставляемых строках: после id и name
  return preset, []


def owned_rows(preset: Any) -> dict[str, str]:
  """Canonical form of the preset rows this tool writes, by row id."""
  config = preset.get("config") if isinstance(preset, dict) else None
  plugins = config.get("plugins") if isinstance(config, dict) else None
  out: dict[str, str] = {}
  for row in plugins if isinstance(plugins, list) else []:
    if not isinstance(row, dict):
      continue
    if row.get("id") == "skill-filesystem":
      out["skill-filesystem"] = canon(row)
    children = row.get("config") if row.get("id") == "delegation" else None
    for child in children if isinstance(children, list) else []:
      if is_agent_row(child) or is_fork_row(child):
        out[child["id"]] = canon(child)
  return out


def rows_by_id(preset: Any) -> dict[str, Any]:
  """Every row of the preset tree by id, the children of groups included."""
  found: dict[str, Any] = {}

  def walk(rows: Any) -> None:
    for row in rows if isinstance(rows, list) else []:
      if isinstance(row, dict):
        found[str(row.get("id"))] = row
        if row.get("group"):
          walk(row.get("config"))

  config = preset.get("config") if isinstance(preset, dict) else None
  walk(config.get("plugins") if isinstance(config, dict) else None)
  return found


def own_fields(row: dict[str, Any]) -> str:
  """Canonical form of a row without its children: a group's `config` holds rows compared on their own.

  The fork row is taken without `disabled`: this tool sets that field itself."""
  skip = {"disabled"} if is_fork_row(row) else set()
  return canon({k: v for k, v in row.items() if k not in skip and not (row.get("group") and k == "config")})


def preset_warnings(existing: Any, shipped: Any) -> list[str]:
  """Where the existing preset entry departs from the shipped preset; the entry's rows are kept as they are."""
  mine, theirs = rows_by_id(existing), rows_by_id(shipped)
  warnings: list[str] = []
  for row_id in sorted(mine.keys() | theirs.keys()):
    if row_id in {"skill-filesystem", "cc-inherited-working-directory"} or row_id.startswith(AGENT_ROW_PREFIX):
      continue
    if row_id not in mine:
      warnings.append(f"{PRESET_ROW_ID}: shipped row '{row_id}' is missing from the existing entry; not added")
    elif row_id not in theirs:
      warnings.append(f"{PRESET_ROW_ID}: row '{row_id}' of the existing entry is not in the shipped preset; kept")
    elif own_fields(mine[row_id]) != own_fields(theirs[row_id]):
      warnings.append(f"{PRESET_ROW_ID}: row '{row_id}' differs from the shipped preset; kept as it is")
  return warnings


# Метка генератора на первой строке записи (или на отступной строке под `- insert:`): перед разбором снимаем, render_entry ставит заново.
_MARKER_COMMENT = re.compile(rf"[ \t]*#[ \t]*{re.escape(MARKER)}[ \t]*$", re.M)


def status(old: str | None, new: str) -> str:
  return "add" if old is None else "unchanged" if old == new else "update"


# --- слияние провайдеров ---------------------------------------------------------------------

def merge_providers(
  llm: Any, model_ids: Sequence[str]
) -> tuple[list[tuple[str, str]], list[str]]:
  """Add missing OpenRouter models and the dspark route to the llm-pi-ai entry, in place.

  An existing dspark route keeps every key this tool does not set; each one is reported by name."""
  config = llm.get("config")
  providers = config.get("providers") if isinstance(config, dict) else None
  route = providers.get("openrouter") if isinstance(providers, dict) else None
  if not isinstance(providers, dict) or not isinstance(route, dict):
    raise GeneratorError("row 'llm-pi-ai' has no providers.openrouter route; refusing to invent one")
  added: list[str] = []
  models = route.get("models")
  if isinstance(models, list):  # без списка маршрут и так отдаёт весь каталог
    known = {m.get("id") for m in models if isinstance(m, dict)}
    for model_id in model_ids:
      if model_id not in known:
        models.append({"id": model_id})
        added.append(model_id)
  warnings: list[str] = []
  old = providers.get("dspark")
  if isinstance(old, dict):
    stale = [key for key, value in DSPARK_ROUTE.items() if canon(old.get(key)) != canon(value)]
    for key in stale:
      old[key] = copy.deepcopy(DSPARK_ROUTE[key])
    dspark = "update" if stale else "unchanged"
    warnings = [
      f"llm-pi-ai dspark route: kept key '{key}', this tool does not set it" for key in old
      if key not in DSPARK_ROUTE
    ]
  else:
    providers["dspark"] = copy.deepcopy(DSPARK_ROUTE)
    dspark = "add" if old is None else "update"
  changes = [
    ("llm-pi-ai openrouter models", f"add {', '.join(added)}" if added else "unchanged"),
    ("llm-pi-ai dspark route", dspark),
  ]
  return changes, warnings


def hooks_index(entries: Sequence[Any]) -> int | None:
  """Index of the last root entry that is an `insert` of the hooks row.

  The app's own overrides of the row (`{id, disabled}`) are other entries and are not this tool's."""
  found = [
    i for i, e in enumerate(entries)
    if isinstance(e, dict) and isinstance(e.get("insert"), list)
    and any(isinstance(row, dict) and row.get("id") == HOOKS_ROW_ID for row in e["insert"])
  ]
  return found[-1] if found else None


def build_hooks_entry(existing: Any, config_path: str) -> Any:
  """The `insert` entry that mounts the hooks bridge: a new one, or `existing` with only `name` and
  `configPath` of the row set (every other key and row of it stays)."""
  if existing is None:
    return {"insert": [{"id": HOOKS_ROW_ID, "name": HOOKS_PLUGIN, "config": {"configPath": config_path}}]}
  entry = copy.deepcopy(existing)
  row = next(r for r in entry["insert"] if isinstance(r, dict) and r.get("id") == HOOKS_ROW_ID)
  if row.get("name") is None:
    row["name"] = HOOKS_PLUGIN
  elif row["name"] != HOOKS_PLUGIN:
    raise GeneratorError(f"row '{HOOKS_ROW_ID}' is not a {HOOKS_PLUGIN} row; refusing to take it over")
  config = row.setdefault("config", {})
  if not isinstance(config, dict):
    raise GeneratorError(f"row '{HOOKS_ROW_ID}' has an unexpected config")
  if config.get("configPath") != config_path:
    config["configPath"] = config_path
  return entry


def apply(old_text: str, inputs: Inputs) -> Result:
  """New text of the patch file; entries that need no change are not touched."""
  data = load(old_text, "patch file")
  if not isinstance(data, CommentedSeq):
    raise GeneratorError("patch file is not a YAML sequence")
  if any(not isinstance(entry, dict) for entry in data):
    raise GeneratorError("patch file contains a non-mapping entry")
  header, chunks, starts = split_entries(old_text)
  if starts != [data.lc.item(i)[0] for i in range(len(data))]:
    raise GeneratorError("patch file layout is not the block list of entries the app writes")
  llm_i = last_index(data, LLM_ROW_ID)
  if llm_i is None:
    raise GeneratorError(f"patch file has no '{LLM_ROW_ID}' row; refusing to invent one")

  def parse_owned(i: int, what: str) -> Any:
    """Entry `i` parsed on its own, without the generator's marker on its first line."""
    return load(_MARKER_COMMENT.sub("", split_gap(chunks[i])[0], count=1), what)[0]

  preset_i = last_index(data, PRESET_ROW_ID)
  existing: Any = None  # запись preset-standard из файла, разобранная отдельно, без метки генератора
  if preset_i is not None:
    existing = parse_owned(preset_i, f"row '{PRESET_ROW_ID}'")
  hooks_i = hooks_index(data)
  hooks_old: Any = None
  if hooks_i is not None:
    hooks_old = parse_owned(hooks_i, f"row '{HOOKS_ROW_ID}'")

  roles, omit_warnings = omit_mcp(inputs.roles)
  role_plans = []
  for role in roles:
    i = role_preset_index(data, chunks, role)
    old = parse_owned(i, "generated role preset") if i is not None else None
    role_plans.append((i, old, role_preset_entry(role, inputs.skills_dir)))
  reject_global_tools(effective_global_entries(data, inputs.global_entries), allow_working_directory=True)
  desired, preset_notes = build_preset(
    inputs.preset, existing, [agent_row(r) for r in roles], inputs.skills_dir
  )
  workdir_plans = preserve_working_directory(data, chunks, inputs, desired)
  result = Result(text="", roles=roles, warnings=[*omit_warnings, *preset_notes])
  have = {} if existing is None else owned_rows(existing)
  want = owned_rows(desired)
  result.changes.append((PRESET_ROW_ID, status(None if existing is None else canon(existing), canon(desired))))
  result.changes.extend((f"  {row_id}", status(have.get(row_id), now)) for row_id, now in want.items())
  result.changes.extend((f"  {row_id}", "remove") for row_id in have if row_id not in want)
  result.changes.extend(
    (new["insert"][0]["id"], status(None if old is None else canon(old), canon(new)))
    for _, old, new in role_plans
  )
  result.changes.extend(
    (new.get("id", "non-role preset insert"), "add" if old is None else "update")
    for _, old, new in workdir_plans
  )
  if existing is not None:
    result.warnings.extend(preset_warnings(existing, inputs.preset))

  body, gap = split_gap(chunks[llm_i])
  llm = load(body, f"row '{LLM_ROW_ID}'")[0]
  model_ids = list(dict.fromkeys(r.model for r in inputs.roles if r.route == "openrouter"))
  changes, merge_warnings = merge_providers(llm, model_ids)
  result.changes.extend(changes)
  result.warnings.extend(merge_warnings)
  if canon(llm) != canon(data[llm_i]):
    chunks[llm_i] = render_entry(llm) + gap

  hooks_new = build_hooks_entry(hooks_old, inputs.hooks_config)
  hooks_state = status(None if hooks_old is None else canon(hooks_old), canon(hooks_new))
  result.changes.append((HOOKS_ROW_ID, f"{hooks_state}  (configPath {inputs.hooks_config})"))

  def place(i: int | None, old: Any, new: Any, mark: bool = True) -> str:
    """Rewrite entry `i` when `new` differs from `old`; without an entry, return the text to append."""
    if i is None:
      return render_entry(new, MARKER)
    if canon(old) != canon(new):
      chunks[i] = render_entry(new, MARKER if mark else None) + split_gap(chunks[i])[1]
    return ""

  entries_to_place = [(preset_i, existing, desired), (hooks_i, hooks_old, hooks_new), *role_plans]
  tail = "".join(place(i, old, new) for i, old, new in entries_to_place)
  tail += "".join(place(i, old, new, mark=False) for i, old, new in workdir_plans)
  text = header + "".join(chunks)
  if tail:
    text += ("" if text.endswith("\n") else "\n") + tail
  result.text = text

  # Проверка записанного: перечитываем текст и сверяем с задуманным.
  new = load(text, "generated patch file")
  reject_global_tools(effective_global_entries(new, inputs.global_entries))
  expected = [canon(e) for e in data]
  expected[llm_i] = canon(llm)
  for i, _, entry in [*entries_to_place, *workdir_plans]:
    if i is None:
      expected.append(canon(entry))
    else:
      expected[i] = canon(entry)
  if [canon(e) for e in new] != expected:
    raise GeneratorError("generated text does not match the intended entries; nothing written")
  return result


def build_plan(paths: Paths) -> Plan:
  try:
    old_text = paths.patch_file.read_bytes().decode("utf-8")  # без перевода строк: бэкап должен быть точным
  except (OSError, UnicodeDecodeError) as e:
    raise GeneratorError(f"cannot read {paths.patch_file}: {reason(e)}") from None
  roles, warnings = build_roles(paths.agents_dir, load_catalog(paths.asar))
  other_presets, global_workdir, global_entries = load_other_presets(paths.asar)
  inputs = Inputs(
    load_shipped_preset(paths.asar), roles, str(paths.farm), str(paths.hooks_config),
    other_presets, global_workdir, global_entries
  )
  result = apply(old_text, inputs)
  if apply(result.text, inputs).text != result.text:
    raise GeneratorError("generator output is not stable (a second pass changes it); nothing written")
  warnings += result.warnings
  if not paths.hooks_config.is_file():  # мост без файла хуков стартует и не запускает ни одного хука
    warnings.append(
      f"{HOOKS_ROW_ID}: {paths.hooks_config} does not exist; the bridge logs a warning and runs no hooks"
    )
  farm, farm_warnings = plan_farm(paths.farm, paths.claude_skills, paths.local_skills)
  return Plan(
    old_text, result, [*warnings, *farm_warnings], farm, plan_instructions(paths.claude_md, paths.agents_md)
  )


# --- навыки: ссылки в farm -------------------------------------------------------------------

def skill_sources(claude_skills: Path, local_skills: Path) -> dict[str, Path]:
  """Skill dirs (a SKILL.md inside) by name; a dir of `local_skills` wins a name clash."""
  found: dict[str, Path] = {}
  for root, skip in ((claude_skills, SKIPPED_SKILLS), (local_skills, frozenset[str]())):
    try:
      dirs = sorted(root.iterdir())
    except OSError as e:
      raise GeneratorError(f"cannot read skills dir {root}: {reason(e)}") from None
    found.update({d.name: d for d in dirs if d.name not in skip and (d / "SKILL.md").is_file()})
  return found


def owned_target(link: Path, roots: tuple[Path, Path]) -> Path | None:
  """Where a link made by this tool points; None for anything else (a file, a directory, a link made by hand).

  This tool writes absolute links to a direct child of a source root, so only those count as its own."""
  if not link.is_symlink():
    return None
  target = Path(os.readlink(link))
  return target if target.is_absolute() and target.parent in roots else None


def plan_farm(farm: Path, claude_skills: Path, local_skills: Path) -> tuple[FarmPlan, list[str]]:
  """What to add, update and remove in the farm; an entry this tool did not make is only reported."""
  roots = (Path(os.path.abspath(claude_skills)), Path(os.path.abspath(local_skills)))
  wanted = skill_sources(*roots)
  try:
    present = {p.name: p for p in farm.iterdir()} if farm.exists() else {}
  except OSError as e:
    raise GeneratorError(f"cannot read skills farm {farm}: {reason(e)}") from None
  ops: list[tuple[str, str]] = []
  warnings: list[str] = []
  unchanged = 0
  for name in sorted(wanted.keys() | present.keys()):
    if name not in present:
      ops.append(("add", name))
      continue
    current = owned_target(present[name], roots)
    if current is None:
      warnings.append(
        f"skills farm: '{name}' is not a link this tool made; left as it is"
        + (", so that skill is not linked" if name in wanted else "")
      )
    elif name not in wanted:
      ops.append(("remove", name))
    elif current != wanted[name]:
      ops.append(("update", name))
    else:
      unchanged += 1
  return FarmPlan(farm, roots, wanted, ops, unchanged), warnings


def write_farm(plan: FarmPlan) -> None:
  """Apply the plan; a link is removed only while it still is one this tool made."""
  plan.path.mkdir(parents=True, exist_ok=True)
  for op, name in plan.ops:
    link = plan.path / name
    if op != "add":
      if owned_target(link, plan.roots) is None:
        raise GeneratorError(f"{link} changed after it was read; nothing more done, rerun the tool")
      link.unlink()
    if op != "remove":
      os.symlink(plan.wanted[name], link)


# --- AGENTS.md -------------------------------------------------------------------------------

_IMPORT = re.compile(r"@(\S+)")


def read_text(path: Path, what: str) -> str:
  try:
    return path.read_bytes().decode("utf-8")
  except (OSError, UnicodeDecodeError) as e:
    raise GeneratorError(f"cannot read {what} ({path}): {reason(e)}") from None


def expand_imports(claude_md: Path) -> str:
  """Text of the generated AGENTS.md: CLAUDE.md under a header, each line that is exactly `@<path>`
  replaced by that file's text.

  One level: an import inside an imported file stays as written. `~` is expanded, a relative path is taken
  from the dir of CLAUDE.md; a file that cannot be read is an error."""
  out = [INSTRUCTIONS_HEADER]
  for line in read_text(claude_md, "instructions source").splitlines(keepends=True):
    m = _IMPORT.fullmatch(line.rstrip())
    if m is None:
      out.append(line)
      continue
    text = read_text(claude_md.parent / os.path.expanduser(m[1]), f"import '{m[0]}'")
    out.append(text if text.endswith("\n") else text + "\n")
  return "".join(out)


def plan_instructions(claude_md: Path, agents_md: Path) -> InstructionsPlan:
  new = expand_imports(claude_md).encode("utf-8")
  try:
    old = agents_md.read_bytes() if os.path.lexists(agents_md) else None
    mode = None if old is None else stat.S_IMODE(agents_md.stat().st_mode)
  except OSError as e:
    raise GeneratorError(f"cannot read {agents_md}: {reason(e)}") from None
  return InstructionsPlan(agents_md, old, mode, new)


# --- вывод -----------------------------------------------------------------------------------

# Белый список: значения этих ключей (и скалярные элементы списков под ними) печатаются как есть,
# всё остальное скрыто. Секрет не пройдёт через форму, которую никто не предусмотрел:
# `args: [--api-key, X]`, `url: https://u:X@h/?key=X`, `- {apiKey: X}`, `credential: X`, комментарий.
SAFE_KEYS = frozenset({
  "id", "name", "provider", "model", "displayName", "api", "apiKeyEnv", "toolName", "contextWindow",
  "maxTokens", "reasoningEffort", "reasoningEfforts", "input", "order", "backgroundMode", "group",
  "disabled", "customSkillDirs", "agentPreset", "read", "readImage", "write", "edit", "search", "fetch",
  "sampleOverCapGlobResults", "maxBytes",
})
HIDDEN = "<redacted>"
# Любой `#` между скалярами: парсер принимает комментарий и вплотную к `,` `[` `{` `]` `}`, без пробела.
_COMMENT = re.compile(r"#.*")


@dataclass
class _Node:
  """A mapping or a sequence on the way down to the scalar being looked at."""
  is_map: bool
  owner: str | None  # ключ, под которым висит коллекция: от него зависит, виден ли элемент списка
  key: str | None = None  # текущий ключ mapping
  want_key: bool = True  # mapping ждёт ключ, а не значение


def public_url(value: str) -> str:
  """scheme://host[:port] of a URL: userinfo, path, params, query and fragment may carry credentials."""
  try:
    parts = urlsplit(value)
  except ValueError:
    return HIDDEN
  if not parts.scheme or not parts.netloc:
    return HIDDEN
  return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def hide_comment(m: re.Match[str]) -> str:
  return m[0] if m[0] == f"# {MARKER}" else f"# {HIDDEN}"


def redact(text: str) -> str:
  """Printable copy of a patch text: SAFE_KEYS values and the generator's marker stay, the rest is hidden.

  Works on the parser's scalar spans, not on lines, so flow collections, list items, URLs and
  block scalars are covered alike. Keys are names and are always shown."""
  source = text.replace("!!js", STAND_IN)
  try:
    events = list(_yaml().parse(source))
  except YAMLError:
    return f"{HIDDEN}: text does not parse\n"
  spans: list[tuple[int, int, str | None]] = []  # скаляр в source и что печатать вместо него (None = как есть)
  path: list[_Node] = []
  for ev in events:
    if isinstance(ev, (MappingEndEvent, SequenceEndEvent)):
      path.pop()
      continue
    if not isinstance(ev, (ScalarEvent, AliasEvent, MappingStartEvent, SequenceStartEvent)):
      continue
    parent = path[-1] if path else None
    is_key = parent is not None and parent.is_map and parent.want_key
    if parent is None:
      owner: str | None = None
    elif parent.is_map:
      if is_key:
        parent.key, owner = (ev.value if isinstance(ev, ScalarEvent) else ""), ""
      else:
        owner = parent.key
      parent.want_key = not is_key
    else:
      owner = parent.owner
    if isinstance(ev, (MappingStartEvent, SequenceStartEvent)):
      path.append(_Node(isinstance(ev, MappingStartEvent), owner))
    elif isinstance(ev, ScalarEvent) and ev.end_mark.index > ev.start_mark.index:
      start, end = ev.start_mark.index, ev.end_mark.index
      span = source[start:end]
      shown = None
      if not is_key and owner not in SAFE_KEYS:
        # блочный скаляр кончается переводом строки: сохраняем, чтобы не склеить строки
        shown = (public_url(ev.value) if owner == "baseURL" else HIDDEN) + span[len(span.rstrip("\n")):]
      elif ev.style in ("|", ">"):
        # показываемый блочный скаляр: комментарий в строке заголовка (`|  # …`) попал бы в span
        head, newline, rest = span.partition("\n")
        shown = _COMMENT.sub(hide_comment, head) + newline + rest
      spans.append((start, end, shown))
  out: list[str] = []
  pos = 0
  for start, end, shown in spans:  # между скалярами только синтаксис и комментарии
    out += [_COMMENT.sub(hide_comment, source[pos:start]), source[start:end] if shown is None else shown]
    pos = end
  out.append(_COMMENT.sub(hide_comment, source[pos:]))
  return "".join(out).replace(STAND_IN, "!!js")


def format_summary(plan: Plan, patch_file: Path, with_diff: bool) -> str:
  roles = [(
    r.name, f"{r.route}/{r.model}",
    "-" if r.effort is None else r.effort + (f" (requested {r.requested})" if r.effort != r.requested else ""),
    ", ".join(r.tools),
  ) for r in plan.result.roles]
  widths = [max(len(row[i]) for row in roles) for i in range(3)]
  out = [f"Patch file: {patch_file}", "", "Roles (name, route/model, effort, preset tools):"]
  out += ["  " + "  ".join(c.ljust(w) for c, w in zip(row, widths)) + "  " + row[3] for row in roles]
  if plan.warnings:
    out += ["", "Warnings:", *(f"  - {w}" for w in plan.warnings)]
  out += ["", "Owned entries:", *(f"  {label.ljust(34)} {state}" for label, state in plan.result.changes)]
  farm = plan.farm
  by_op = {op: [name for o, name in farm.ops if o == op] for op in ("add", "update", "remove")}
  counts = ", ".join(f"{op} {len(names)}" for op, names in by_op.items())
  out += ["", f"Skills farm {farm.path}: {counts}, unchanged {farm.unchanged}"]
  out += [f"  {op}: {', '.join(names)}" for op, names in by_op.items() if names]
  instructions = plan.instructions  # только путь, размер и состояние: в файле личная персона
  out += ["", f"Instructions file {instructions.path}: {instructions.state}, {len(instructions.new)} bytes"]
  if with_diff:
    diff = list(difflib.unified_diff(
      redact(plan.old_text).splitlines(keepends=True),
      redact(plan.result.text).splitlines(keepends=True),
      fromfile=str(patch_file), tofile=f"{patch_file} (generated)",
    ))
    if plan.result.text == plan.old_text:
      out += ["", "No changes."]
    elif diff:
      out += ["", "Diff (only allowlisted values shown, comments hidden):", *(l.rstrip("\n") for l in diff)]
    else:  # то, что изменилось, целиком в скрытом
      out += ["", "The texts differ only in hidden values or comments."]
  return "\n".join(out)


# --- запись ----------------------------------------------------------------------------------

def is_app_running() -> bool:
  try:
    found = subprocess.run(["pgrep", "-x", APP_PROCESS], capture_output=True).returncode
  except OSError as e:
    raise GeneratorError(f"cannot run pgrep to check for {APP_PROCESS}: {reason(e)}") from None
  if found not in (0, 1):  # 1 = процессов нет; прочее = проверка не удалась, пишем только при уверенности
    raise GeneratorError(f"pgrep failed (exit {found}); cannot tell whether {APP_PROCESS} is running")
  return found == 0


def require_app_stopped(app_running: Callable[[], bool]) -> None:
  if app_running():
    raise GeneratorError(f"{APP_PROCESS} is running and rewrites the patch file itself: quit it first")


def replace_file(path: Path, old: bytes | None, new: bytes, backup_dir: Path, mode: int | None = None) -> Path | None:
  """Back the old file up into `backup_dir` (mode 600), then replace it atomically; returns the backup, None if there was no file.

  `mode` is the new file's mode, by default the old file's. Replaces nothing if the file is no longer
  byte for byte what the plan was built from (still absent, when `old` is None)."""

  def check_unchanged() -> None:
    if (path.read_bytes() if os.path.lexists(path) else None) != old:
      raise GeneratorError(f"{path} changed after it was read; nothing replaced, rerun the tool")

  if mode is None:
    mode = stat.S_IMODE(path.stat().st_mode)
  check_unchanged()  # до бэкапа: он снимается с old, а не с файла
  backup = None
  if old is not None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{path.name}.bak-{stamp}"  # O_EXCL: тот же файл в ту же секунду не затирается, а отказывает до замены
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
      os.fchmod(f.fileno(), 0o600)
      f.write(old)
  fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
  try:
    with os.fdopen(fd, "wb") as f:
      os.fchmod(f.fileno(), mode)
      f.write(new)
      f.flush()
      os.fsync(f.fileno())
    check_unchanged()  # прямо перед заменой: чужую правку не затираем
    os.replace(tmp, path)
  except BaseException:
    Path(tmp).unlink(missing_ok=True)
    raise
  return backup


def write_outputs(plan: Plan, paths: Paths, app_running: Callable[[], bool]) -> None:
  """Write what differs from the plan: the patch file first, so that a refusal there leaves the rest alone."""
  new_text, instructions = plan.result.text, plan.instructions
  if new_text != plan.old_text or instructions.state != "unchanged" or plan.farm.ops:
    require_app_stopped(app_running)  # приложение могло стартовать, пока строился план

  def attempt(path: Path, write: Callable[[], Path | None]) -> Path | None:
    try:
      return write()
    except OSError as e:
      raise GeneratorError(f"cannot write {path}: {reason(e)}") from None

  if new_text == plan.old_text:
    print("\nPatch file is already up to date; nothing written.")
  else:
    old = plan.old_text.encode("utf-8")
    backup = attempt(paths.patch_file, lambda: replace_file(paths.patch_file, old, new_text.encode("utf-8"), paths.backup_dir))
    print(f"\nBackup: {backup}\nWritten: {paths.patch_file}")
  if instructions.state == "unchanged":
    print("Instructions file is already up to date; nothing written.")
  else:
    def write_instructions() -> Path | None:
      instructions.path.parent.mkdir(parents=True, exist_ok=True)
      return replace_file(instructions.path, instructions.old, instructions.new, paths.backup_dir, PRIVATE_MODE)

    backup = attempt(instructions.path, write_instructions)
    print(f"Backup: {backup}\nWritten: {instructions.path}" if backup else f"Written: {instructions.path}")
  if not plan.farm.ops:
    print("Skills farm is already up to date; nothing written.")
  else:
    attempt(plan.farm.path, lambda: write_farm(plan.farm))
    print(f"Skills farm updated: {len(plan.farm.ops)} changes in {plan.farm.path}")


def main(
  argv: Sequence[str] | None = None, *, app_running: Callable[[], bool] = is_app_running
) -> int:
  parser = argparse.ArgumentParser(description="Port Claude Code subagents into the DSH profile.")
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument("--dry-run", action="store_true", help="print the plan and a redacted diff (default)")
  mode.add_argument(
    "--write", action="store_true", help="back up and rewrite the patch file and AGENTS.md, update the skills farm"
  )
  home = Path.home()
  parser.add_argument("--patch-file", type=Path, default=home / ".dsh/profiles/desktop/cordis.patch.yml")
  parser.add_argument(
    "--asar", type=Path,
    default=Path("/Applications/DeepSeek Harness.app/Contents/Resources/app.asar"),
  )
  parser.add_argument("--agents-dir", type=Path, default=home / ".claude/agents")
  parser.add_argument("--claude-md", type=Path, default=home / ".claude/CLAUDE.md")
  parser.add_argument("--agents-md", type=Path, default=home / ".dsh/AGENTS.md")
  parser.add_argument("--claude-skills", type=Path, default=home / ".claude/skills")
  parser.add_argument("--dsh-skills-local", dest="local_skills", type=Path, default=home / ".dsh/skills-local")
  parser.add_argument("--skills-farm", dest="farm", type=Path, default=home / ".dsh/skills-shared")
  parser.add_argument("--hooks-config", type=Path, default=home / ".claude/hooks/dsh-hooks.json")
  parser.add_argument("--backup-dir", type=Path, default=home / ".harness-backups")
  args = parser.parse_args(argv)
  paths = Paths(**{f.name: getattr(args, f.name) for f in fields(Paths)})  # dest каждого флага = поле Paths
  try:
    if args.write:
      require_app_stopped(app_running)
    plan = build_plan(paths)
    print(format_summary(plan, paths.patch_file, with_diff=not args.write))
    if args.write:
      write_outputs(plan, paths, app_running)
  except GeneratorError as e:
    print(f"error: {e}", file=sys.stderr)
    return 1
  return 0


if __name__ == "__main__":
  sys.exit(main())
