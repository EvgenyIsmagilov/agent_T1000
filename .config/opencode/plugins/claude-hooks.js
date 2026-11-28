import { appendFile, access, mkdir, readFile, realpath, stat, unlink, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import { createReadStream } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, extname, join, resolve, sep } from "node:path";
import { posixRealpath } from "../lib/posix-realpath.mjs";
import { validateReport, verdictStatus } from "../lib/report-contracts.mjs";

const DEFAULT_LINE_LIMIT = 350;
const READ_DEFAULT_LINES = 2000; // сколько строк read отдаёт без limit
const LOG_DIR = join(homedir(), ".claude", "logs");
const READ_LOG = "file-read-guardrail.jsonl";
// Собственный файл, отдельно от log-subagent.py (Claude Code) — раньше оба
// хука писали в subagent-runs.jsonl с одинаковым "schema": 4, но с несовместимой
// формой записи (camelCase vs snake_case, разный набор полей). Один и тот же
// номер схемы на два разных формата ломает любой скрипт, который её читает.
const SUBAGENT_LOG = "subagent-runs-opencode.jsonl";
const CONFIG_PROTECTION_LOG = "config-protection-opencode.jsonl";
const CURATED_WRITE_LOG = "curated-write-guard-opencode.jsonl";
const DOCS_DRIFT_LOG = "docs-drift-reminders-opencode.jsonl";
const MCP_FAILURES_LOG = "mcp-failures-opencode.jsonl";
const MCP_HEALTH_STATE = join(LOG_DIR, "mcp-health-state-opencode.json");

const SKIP_EXTENSIONS = new Set([".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf", ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".mp3", ".mp4", ".mov", ".avi", ".wav", ".exe", ".dll", ".so", ".dylib", ".bin", ".woff", ".woff2", ".ttf", ".otf", ".class", ".jar", ".pyc"]);

const OUTLINE_MAX_ENTRIES = 60;
const OUTLINE_MAX_WIDTH = 120;

// Символы для оглавления отказа: шаблон по расширению, совпадение от начала строки с отступом (порт SYMBOL_PATTERNS
// из ~/.claude/hooks/check-file-size.py). Шаблоны идут за строкой линейно: строка в мегабайты не должна вешать хук.
// \w из Python понимает Unicode, поэтому в C# вместо него [\p{L}\p{N}_] с флагом u.
const CS_MODIFIERS = String.raw`(?:(?:public|private|protected|internal|static|sealed|abstract|partial|readonly|unsafe|new|file)\s+)*`;
const JS_SYMBOL = /^\s*(?:export[\s{*]|(?:async\s+)?function[\s*]|(?:abstract\s+)?class\s|(?:describe|it|test)(?:\.(?:only|skip))?\()/;
const SYMBOL_PATTERNS = new Map([
  [".gd", /^\s*(?:static\s+func|func|class_name|class|signal)\s/],
  // C#: тип или метод (модификатор доступа, тип, имя, «(»); метод со «;» в конце строки не берём
  [".cs", new RegExp(String.raw`^\s*(?:${CS_MODIFIERS}(?:class|struct|interface|enum|record)\s+[\p{L}\p{N}_]|(?:public|private|protected|internal)\s(?!.*;\s*$)[^=;(){}]*?[\p{L}\p{N}_>]\s*\()`, "u")],
  [".py", /^\s*(?:async\s+def|def|class)\s/],
  [".md", /^ {0,3}#{1,6}(?:\s|$)/],
  ...[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"].map((ext) => [ext, JS_SYMBOL]),
]);
const MD_FENCE = /^\s*(`{3,}|~{3,})(.*)/;

// Зеркало MIRRORED_READ_DENY_RULES из ~/.claude/hooks/check-file-size.py: правила Read(.env), Read(.env.*) и
// Read(**/secrets/**) из permissions.deny глобального ~/.claude/settings.json. Хук идёт раньше проверки разрешений,
// поэтому оглавление не должно цитировать файл, закрытый этими правилами. Копия ручная: тест дрейфа в
// ~/.claude/tools/test_dsh_adapter.py разбирает этот объект и сверяет его с питоновским списком; проектные settings и managed policy хук не читает.
const MIRRORED_READ_DENY_RULES = { fileName: ".env", fileNamePrefix: ".env.", dirName: "secrets" };

// Проект, в пределах которого разрешены вызовы Trino MCP.
// Задайте путь к своему checkout в переменной OPENCODE_TRINO_GUARDRAIL_PROJECT_ROOT.
// Если переменная не задана, вызовы Trino запрещены везде.
const PROJECT_ROOT = resolve(process.env.OPENCODE_TRINO_GUARDRAIL_PROJECT_ROOT || "/nonexistent");
const TRINO_TOOL_RE = /^mcp__[^_]+__(?:execute_query|explain_query)$/;

const SKILL_NAME = "task-orchestration";
// Read-only research agents in this OpenCode agent set — exempt from the
// orchestration gate because they don't delegate further work themselves.
// (Explore/claude-code-guide/statusline-setup were Claude Code agent names
// left over from the original port; this agent set has neither.)
// reviewer is exempt: read-only, and /code-review delegates to it alone (mirrors require-orchestration.py).
const EXEMPT_AGENTS = new Set(["web-researcher", "docs-researcher", "reviewer"]);

// Agent types whose per-slice metrics matter (~/.claude/tools/first-pass.py):
// mirrors SLICE_GATE_AGENTS in require-orchestration.py.
const SLICE_GATE_AGENTS = new Set(["code-writer-t1", "code-writer-t2", "code-writer-t3", "test-runner"]);
// Mirrors BRIEF_RE["slice_id"] in brief_fields.py (Python hook) — a JS copy
// is unavoidable since the two hooks run in separate runtimes.
const SLICE_ID_RE = /^[ \t]*[-*]?[ \t]*`?slice_id`?[ \t]*[:=][ \t]*`?([A-Za-z0-9._-]{1,64})/im;

// Checklist lines required in a code-writer-t2/t3 brief; mirrors CHECKLIST_FIELDS
// and CHECKLIST_RE in brief_fields.py (Python hook) — same line-anchored form,
// value of at least one non-space character on the same line.
const CHECKLIST_GATE_AGENTS = new Set(["code-writer-t2", "code-writer-t3"]);
const CHECKLIST_FIELDS = ["invariant_paths", "data_sample", "spec_check", "divisible", "fails_when"];
const CHECKLIST_RE = Object.fromEntries(
  CHECKLIST_FIELDS.map((name) => [name, new RegExp(`^[ \\t]*[-*]?[ \\t]*\`?${name}\`?[ \\t]*[:=][ \\t]*[^\\n]*?[A-Za-z0-9А-Яа-яЁё]`, "im")]),
);
// `divisible` строже: целое слово yes/no, затем причина с буквой или цифрой (тот же текст класса, что в brief_fields.py).
CHECKLIST_RE.divisible = /^[ \t]*[-*]?[ \t]*`?divisible`?[ \t]*[:=][ \t]*`?(?:yes|no)(?![A-Za-z0-9_А-Яа-яЁё|/])`?[^\n]*?[A-Za-z0-9А-Яа-яЁё]/im;

const VERDICT_RE = /(DONE|PARTIAL|BLOCKED|PASS|FAIL|CONFIRMED|PROBABLE|INCONCLUSIVE|APPROVE|REQUEST_CHANGES)/;

// Порт config-protection.py: файлы, где весь смысл файла — настройка проверки,
// правка целиком запрещена (создание с нуля разрешено — там ещё нечего ослаблять).
const CONFIG_DEDICATED = new Set([
  "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini", ".flake8", "pytest.ini",
  ".pylintrc", "pylintrc", ".isort.cfg", ".bandit", "bandit.yaml",
  ".pre-commit-config.yaml", ".pre-commit-config.yml",
  ".sqlfluff",
  ".shellcheckrc", ".yamllint", ".yamllint.yaml", ".yamllint.yml",
  ".markdownlint.json", ".markdownlint.yaml", ".markdownlintrc", ".editorconfig",
  ".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yml", ".eslintrc.yaml",
  "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs", "eslint.config.ts",
  "biome.json", "biome.jsonc",
  ".prettierrc", ".prettierrc.json", ".prettierrc.js", ".prettierrc.yml",
  ".stylelintrc", ".stylelintrc.json",
]);
// Файлы, где настройки проверок соседствуют с зависимостями/метаданными —
// сравниваются только секции линтеров/тайпчекеров до и после правки.
const CONFIG_MIXED = new Set(["pyproject.toml", "setup.cfg", "tox.ini"]);
const SECTION_HEADER_RE = /^[ \t]*\[([^\]\n]+)\][ \t]*$/gm;
const TOOL_SECTION_RE = /^(?:tool[.:])?(ruff|mypy|flake8|pytest|coverage|black|isort|pylint|pycodestyle|pydocstyle|bandit|sqlfluff)\b/i;

// Порт docs-drift-reminder.py. task-orchestration и code-tier-assessment живут
// как общие Claude-скиллы (auto-discovery из ~/.claude/skills) кроме
// task-orchestration, у которого есть отдельный OpenCode-override — оба пути
// стоит напоминать. orchestration-architecture.md — общий кросс-инструментный
// файл, не дублируется под OpenCode.
const ORCH_FILES = new Set([
  join(homedir(), ".claude", "skills", "task-orchestration", "SKILL.md"),
  join(homedir(), ".config", "opencode", "skills", "task-orchestration", "SKILL.md"),
  join(homedir(), ".claude", "skills", "code-tier-assessment", "SKILL.md"),
  resolve(join(homedir(), ".config", "opencode", "plugins", "claude-hooks.js")),
  join(homedir(), ".config", "opencode", "tools", "agent-stats.py"),
]);
const AGENTS_DIR = join(homedir(), ".config", "opencode", "agent");
const ORCH_DOC_PATH = join(homedir(), ".claude", "docs", "orchestration-architecture.md");

// Порт mcp-health-check.py. OpenCode не даёт отдельного «tool failed» события
// (в отличие от Claude Code PostToolUseFailure) — tool.execute.after срабатывает
// и на успех, и на провал, так что провал распознаётся эвристикой по тексту
// результата. Не проверено вживую: список паттернов ниже может давать
// ложноотрицательные срабатывания на нестандартных текстах ошибок MCP.
const RESET_AFTER_MS = 30 * 60 * 1000;
const MCP_FAILURE_CLASSES = [
  ["auth", /\b401\b|unauthori[sz]ed|auth(?:entication)?\s+(?:failed|expired|invalid)|expired token/i],
  ["forbidden", /\b403\b|forbidden|permission denied/i],
  ["rate_limit", /\b429\b|rate.?limit|too many requests/i],
  ["unavailable", /\b(?:500|502|503)\b|service unavailable|overloaded|temporarily unavailable|internal server error/i],
  ["transport", /ECONNREFUSED|ENOTFOUND|EAI_AGAIN|timed? ?out|socket hang up|connection (?:failed|lost|reset|closed)/i],
];
const MCP_ADVICE = {
  auth: "учётные данные для него отклонены или истекли. Повтор не поможет — переавторизация не в руках модели: скажи пользователю и продолжай без этого сервера, либо остановись, если он необходим.",
  forbidden: "учётные данные приняты, но конкретный вызов не разрешён. Повтор того же вызова снова не сработает — нужен другой вызов или более широкий доступ.",
  rate_limit: "сервер ограничивает частоту запросов. Подожди перед следующим вызовом или объедини оставшуюся работу.",
  unavailable: "падает сам сервер, а не запрос. Немедленный повтор не поможет.",
  transport: "соединение не удержалось. Один повтор оправдан, второй провал подряд значит сервер лёг.",
};
const MCP_SECRETS = [
  [/(bearer\s+)[A-Za-z0-9._\-~+/]{8,}/gi, "$1***"],
  [/((?:token|secret|password|passwd|api[_-]?key|access[_-]?key|authorization)"?\s*[:=]\s*"?)[^\s"',;&]{4,}/gi, "$1***"],
  [/(https?:\/\/)[^\s/@]+:[^\s/@]+@/gi, "$1***:***@"],
  [/\b(eyJ[A-Za-z0-9_-]{6,}\.)[A-Za-z0-9._-]{8,}/g, "$1***"],
];
const MCP_EXCERPT_LIMIT = 300;

const loadedSkills = new Set();

// callID (вызов tool "task") -> метаданные вызова + какой child-сессии он соответствует.
// Один "task"-вызов синхронный: до его before/after укладывается ровно один прогон
// субагента, поэтому child-сессия, созданная в этом окне с parentID == вызывающей
// сессии, — это она и есть. При нескольких параллельных вызовах от одного родителя
// сопоставление идёт по порядку создания (FIFO) — лучшее, что можно сделать без
// прямого id child-сессии в результате tool-вызова.
const pendingTaskCalls = new Map();
// child sessionID -> messageID -> { tokens/cost/model за это сообщение }
const childSessionMessages = new Map();

async function countLines(path) {
  let total = 0;
  for await (const chunk of createReadStream(path)) {
    total += chunk.toString("binary").split("\n").length - 1;
  }
  return total;
}

async function logEvent(file, extra) {
  try {
    await mkdir(LOG_DIR, { recursive: true });
    await appendFile(join(LOG_DIR, file), JSON.stringify({ timestamp: new Date().toISOString(), ...extra }) + "\n");
  } catch {
    /* никогда не ломать работу из-за логирования */
  }
}

// Сколько строк вернёт read: min(limit или 2000, строк от начала чтения до конца файла) — одна формула для любого вызова.
// limit и offset, которые не целые числа больше нуля (строка, булево, дробь, минус), считаются незаданными.
// offset в read OpenCode 1-based (схема инструмента в 1.19.5: «1-indexed», 0 читается как 1). Проверено только по этой
// версии: если в другой база 0-based, размер завысится не больше чем на строку — ошибка в сторону отказа.
function readSize({ offset, limit }, lines) {
  const count = Number.isInteger(limit) && limit > 0 ? limit : READ_DEFAULT_LINES;
  const start = Number.isInteger(offset) && offset > 0 ? offset : 1;
  return Math.min(count, Math.max(lines - start + 1, 0));
}

// Путь под правилами MIRRORED_READ_DENY_RULES. Имена без учёта регистра: на APFS `.ENV.py` и `.env.py` — один файл.
function isProtectedPath(path) {
  const { fileName, fileNamePrefix, dirName } = MIRRORED_READ_DENY_RULES;
  const name = basename(path).toLowerCase();
  return name === fileName || name.startsWith(fileNamePrefix) || path.split(sep).some((part) => part.toLowerCase() === dirName);
}

// Лежит ли путь в каталоге: по компонентам пути, не по строковому префиксу (/a/bc не внутри /a/b). Оба пути уже раскрыты realpath.
// На macOS (APFS без учёта регистра) компоненты сравниваются без учёта регистра, как в питон-хуке.
const isInside = (path, directory) => {
  const fold = (p) => (process.platform === "darwin" ? p.toLowerCase() : p);
  const a = fold(path);
  const b = fold(directory);
  return a === b || a.startsWith(b.endsWith(sep) ? b : b + sep);
};

// Строки файла вместе с "\n": делим только по "\n", как нумерует read и считает countLines. Битый UTF-8 даёт U+FFFD.
async function* readLines(path) {
  let rest = "";
  for await (const text of createReadStream(path, { encoding: "utf8" })) {
    const parts = text.split("\n");
    parts[0] = rest + parts[0];
    rest = parts.pop(); // хвост без "\n" (пустой, если чанк кончился переводом строки)
    for (const part of parts) yield `${part}\n`;
  }
  if (rest) yield rest;
}

// Закрывает ли строка блок кода: забор того же символа, не короче открывающего и без текста после него.
const closesFence = (marker, fence) => marker && marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim();

// Первые width символов по кодовым точкам, как срез строки в Python: пара суррогатов не рвётся.
const clip = (text, width) => Array.from(text.slice(0, width * 2)).slice(0, width).join("");

// Оглавление файла для текста отказа: строки «L<номер>: символ», не больше OUTLINE_MAX_ENTRIES (порт build_outline из
// check-file-size.py). Пустая строка, если у расширения нет шаблона, символов нет, путь закрыт правилами Read, файл вне
// рабочего каталога сессии (directory) или файл не прочитался: отказ не должен зависеть от оглавления. Хук идёт раньше
// проверки разрешений, поэтому из закрытого файла оглавление не должно выдать ни строки, а из файла вне directory —
// структуру до запроса разрешения на внешний каталог (external_directory: ask). Файл и каталог сравниваются по
// реальным путям и по компонентам пути. Каталог не определён или не раскрылся — оглавления нет.
async function buildOutline(filePath, directory) {
  const ext = extname(filePath).toLowerCase();
  const pattern = SYMBOL_PATTERNS.get(ext);
  if (!pattern) return "";
  const shown = [];
  let total = 0;
  let number = 0;
  let fence = "";
  try {
    const real = await realpath(filePath);
    if (isProtectedPath(filePath) || isProtectedPath(real)) return "";
    // Файлы вне directory оглавления не получают, даже если OpenCode их разрешил (доп. каталоги, правила): компромисс принят
    if (!directory || !isInside(real, await realpath(directory))) return "";
    for await (const raw of readLines(real)) {
      number += 1;
      const line = number === 1 ? raw.replace(/^\uFEFF/, "") : raw; // BOM в начале файла не прячет символ первой строки
      if (ext === ".md") {
        const marker = MD_FENCE.exec(line);
        if (fence) {
          if (closesFence(marker, fence)) fence = "";
          continue;
        }
        if (marker) {
          fence = marker[1];
          continue;
        }
      }
      if (!pattern.test(line)) continue;
      total += 1;
      if (total <= OUTLINE_MAX_ENTRIES) shown.push(`L${number}: ${clip(line.trim(), OUTLINE_MAX_WIDTH)}`);
    }
  } catch {
    return ""; // оглавление — приложение к отказу, его сбой отказ не отменяет
  }
  if (total > OUTLINE_MAX_ENTRIES) shown.push(`… ещё ${total - OUTLINE_MAX_ENTRIES} символов не показано`);
  return shown.join("\n");
}

// Порог из OPENCODE_READ_LINE_LIMIT: только целое из десятичных цифр, пробелы по краям допустимы. Всё остальное (пусто,
// текст, " ", "Infinity", "1e3", "0x10") — порог по умолчанию, как у int() в питон-хуке. Number() принял бы больше:
// " " дало бы 0 (отказ на любое чтение), "Infinity" отключило бы хук, "1e3" и "0x10" дали бы 1000 и 16.
// "0" допустим: порог 0, отказ на любое чтение непустого файла («не больше 0 строк за вызов»). Так задумано, как в питон-хуке.
function getThreshold() {
  const raw = process.env.OPENCODE_READ_LINE_LIMIT;
  return /^\s*\d+\s*$/.test(raw ?? "") ? Number(raw) : DEFAULT_LINE_LIMIT;
}

const OUTSIDE_HINT = "Оглавления нет: файл вне рабочей папки сессии.";

// OUTSIDE_HINT, если оглавления нет именно потому, что файл вне рабочего каталога (порт outside_hint из питон-хука).
// Пусто для расширения без шаблона, закрытого пути и любого сбоя, в том числе каталог не определён.
async function outsideHint(filePath, directory) {
  if (!SYMBOL_PATTERNS.has(extname(filePath).toLowerCase())) return "";
  try {
    const real = await realpath(filePath);
    if ([filePath, real].some(isProtectedPath)) return "";
    if (!directory) return "";
    const session = await realpath(directory);
    return isInside(real, session) ? "" : OUTSIDE_HINT;
  } catch {
    return "";
  }
}

// Текст отказа для read, если чтение длиннее порога, иначе undefined. Отказ возвращается, а не бросается:
// бросает его вызывающий код вне try, поэтому fail-open не проглотит отказ, а отказ не примут за внутреннюю ошибку.
// directory — рабочий каталог сессии: оглавление строится только для файла внутри него.
async function readDenial(args, directory) {
  const filePath = args.filePath;
  if (!filePath) return;
  try {
    if (SKIP_EXTENSIONS.has(extname(filePath).toLowerCase())) return;
    await access(filePath);
    const lines = await countLines(filePath);
    const threshold = getThreshold();
    if (readSize(args, lines) <= threshold) return;
    const reason = `Файл ${filePath} — ${lines} строк, порог ${threshold}. Читай частями: tool "read" с offset и limit, не больше ${threshold} строк за вызов. Главный агент может делегировать чтение сабагенту (tool "task", subagentType=explore или general).`;
    await logEvent(READ_LOG, { file_path: filePath, lines, threshold, decision: "deny", reason });
    const outline = await buildOutline(filePath, directory);
    if (outline) return `${reason}\n\nСтруктура файла:\n${outline}`;
    const hint = await outsideHint(filePath, directory);
    return hint ? `${reason}\n\n${hint}` : reason;
  } catch (err) {
    await logEvent(READ_LOG, { file_path: filePath, decision: "allow-on-error", reason: err instanceof Error ? err.message : String(err) });
  }
}

function isInsideProject(cwd) {
  if (!cwd) return false;
  try {
    const c = resolve(cwd);
    return c === PROJECT_ROOT || c.startsWith(PROJECT_ROOT + sep);
  } catch {
    return false;
  }
}

function recordSkillLoad(args, metadata) {
  const name = (args && (args.name || args.skill)) || (metadata && metadata.name) || "";
  if (name) loadedSkills.add(String(name).split(":").pop());
}

function extractVerdict(text) {
  if (!text) return undefined;
  const headingIdx = text.search(/#{1,4}\s*(result|verdict)/i);
  const window = headingIdx >= 0 ? text.slice(headingIdx, headingIdx + 200) : text.slice(0, 200);
  const m = window.match(VERDICT_RE);
  return m ? m[1] : undefined;
}

function attachChildSession(session) {
  if (!session || !session.parentID) return;
  let best = null;
  for (const [callID, call] of pendingTaskCalls) {
    if (call.childSessionID) continue;
    if (call.sessionID !== session.parentID) continue;
    if (!best || call.startedAt < best.call.startedAt) best = { callID, call };
  }
  if (best) {
    best.call.childSessionID = session.id;
    if (!childSessionMessages.has(session.id)) childSessionMessages.set(session.id, new Map());
  }
}

function recordAssistantMessage(message) {
  if (!message || message.role !== "assistant") return;
  const bucket = childSessionMessages.get(message.sessionID);
  if (!bucket) return;
  bucket.set(message.id, {
    input: message.tokens?.input || 0,
    output: message.tokens?.output || 0,
    reasoning: message.tokens?.reasoning || 0,
    cacheRead: message.tokens?.cache?.read || 0,
    cacheWrite: message.tokens?.cache?.write || 0,
    cost: message.cost || 0,
    model: message.modelID,
    provider: message.providerID,
  });
}

function summarizeChildSession(childSessionID) {
  const bucket = childSessionID ? childSessionMessages.get(childSessionID) : undefined;
  if (!bucket || bucket.size === 0) return {};
  const totals = { turns: bucket.size, input_tokens: 0, output_tokens: 0, reasoning_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0, cost: 0 };
  let last;
  for (const m of bucket.values()) {
    totals.input_tokens += m.input;
    totals.output_tokens += m.output;
    totals.reasoning_tokens += m.reasoning;
    totals.cache_read_tokens += m.cacheRead;
    totals.cache_write_tokens += m.cacheWrite;
    totals.cost += m.cost;
    last = m;
  }
  totals.cost = Math.round(totals.cost * 1e6) / 1e6;
  totals.model = last?.model;
  totals.provider = last?.provider;
  return totals;
}

async function pathExists(path) {
  try {
    await access(path);
    return true;
  } catch (err) {
    // EACCES/EPERM всё ещё значит «файл есть» — не даём гарду проскочить из-за прав.
    return Boolean(err) && err.code !== "ENOENT";
  }
}

function configSections(text) {
  const headers = [];
  let m;
  SECTION_HEADER_RE.lastIndex = 0;
  while ((m = SECTION_HEADER_RE.exec(text))) headers.push({ name: m[1].trim(), start: m.index, headerEnd: m.index + m[0].length });
  const found = {};
  for (let i = 0; i < headers.length; i++) {
    const h = headers[i];
    if (!TOOL_SECTION_RE.test(h.name)) continue;
    const end = i + 1 < headers.length ? headers[i + 1].start : text.length;
    found[h.name] = text.slice(h.headerEnd, end).trim();
  }
  return found;
}

function applyConfigEdit(current, tool, args) {
  if (tool === "write") return typeof args.content === "string" ? args.content : null;
  const oldStr = args.oldString;
  const newStr = args.newString;
  if (typeof oldStr !== "string" || typeof newStr !== "string" || !current.includes(oldStr)) return null;
  return args.replaceAll ? current.split(oldStr).join(newStr) : current.replace(oldStr, newStr);
}

async function handleConfigProtection(tool, args) {
  if (process.env.OPENCODE_CONFIG_PROTECTION === "0") return;
  const filePath = args.filePath;
  if (!filePath) return;
  const base = basename(filePath).toLowerCase();
  const dedicated = CONFIG_DEDICATED.has(base);
  const mixed = !dedicated && CONFIG_MIXED.has(base);
  if (!dedicated && !mixed) return;
  if (!(await pathExists(filePath))) return; // bootstrap в проекте без конфига — не ослабление

  if (dedicated) {
    const reason = `Правка ${base} заблокирована. Этот файл целиком настраивает проверки, и менять его, когда проверка не проходит, — значит ослаблять проверку, а не чинить код. Почини код. Если менять конфиг и есть сама задача — спроси пользователя; временно снять гард можно через OPENCODE_CONFIG_PROTECTION=0.`;
    await logEvent(CONFIG_PROTECTION_LOG, { file_path: filePath, decision: "deny", reason });
    throw new Error(reason);
  }

  let current;
  try {
    current = await readFile(filePath, "utf8");
  } catch {
    return; // не смогли прочитать — не судим
  }
  const updated = applyConfigEdit(current, tool, args);
  if (updated == null) return;
  const before = configSections(current);
  const after = configSections(updated);
  const changed = [...new Set([...Object.keys(before), ...Object.keys(after)])]
    .filter((name) => before[name] !== after[name])
    .sort();
  if (!changed.length) return;

  const reason = `Правка ${base} меняет настройки проверок: ${changed.join(", ")}. Ослаблять их, чтобы проверка прошла, нельзя — почини код. Остальные секции этого файла (зависимости, метаданные) гард не трогает. Если правка конфига и есть задача — спроси пользователя; временно снять гард можно через OPENCODE_CONFIG_PROTECTION=0.`;
  await logEvent(CONFIG_PROTECTION_LOG, { file_path: filePath, decision: "deny", sections: changed, reason });
  throw new Error(reason);
}

// Порт curated-write-guard.py: Write не должен сократить куратируемый файл меньше чем до 40% строк.
// Правила, маркер и формат разрешения — в докстринге питон-хука; держи их в паре с ним, run.mjs сверяет решения.
const CURATED_NAMES = new Set(["tasks.md", "decisions.md", "claude.md", "agents.md"]);
const CURATED_MIN_LINES = 10;
const CURATED_MARKER_TTL_MS = 15 * 60 * 1000;
const CURATED_MARKER_DIR = () => join(homedir(), ".claude", "state", "curated-write-allow");

function isCuratedPath(path) {
  const base = basename(path).toLowerCase();
  if (CURATED_NAMES.has(base)) return true;
  return base.endsWith(".md") && base !== ".md" && basename(dirname(path)).toLowerCase() === "memory";
}

// Как len(text.splitlines()) в Python: те же разделители строк, пустой хвост после последнего разделителя не считается.
function countTextLines(text) {
  if (!text) return 0;
  const parts = text.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/);
  return parts[parts.length - 1] === "" ? parts.length - 1 : parts.length;
}

// Как shlex.quote: безопасные символы без кавычек, остальное в одинарных.
const shellQuoteArg = (text) => (/^[\w@%+=:,./-]+$/.test(text) ? text : `'${text.replaceAll("'", `'"'"'`)}'`);

async function takeCuratedMarker(resolved) {
  const marker = join(CURATED_MARKER_DIR(), createHash("sha256").update(resolved).digest("hex"));
  let age;
  try {
    age = Date.now() - (await stat(marker)).mtimeMs;
    await unlink(marker);
  } catch {
    return false; // нет маркера или его уже забрали
  }
  return age <= CURATED_MARKER_TTL_MS;
}

// directory — рабочий каталог сессии: Write кладёт относительный путь от него, а process.cwd() в режиме attach/serve другой. Строка
// склеивается без node:path.join: он схлопнул бы «..» лексически, а ключ маркера должен считаться по физическому «..», как в питоне.
async function handleCuratedWriteGuard(args, directory) {
  if (process.env.OPENCODE_WRITE_GUARD === "0") return;
  try {
    const filePath = args.filePath;
    if (typeof filePath !== "string" || !filePath || typeof args.content !== "string") return;
    const target = directory && !filePath.startsWith("/") ? `${directory}/${filePath}` : filePath;
    const resolved = await posixRealpath(target); // не нативный realpath: на Bun он иначе держит регистр и нормализацию, и ключ маркера расходился бы с питоновским
    if (!isCuratedPath(filePath) && !isCuratedPath(resolved)) return;
    let oldText;
    try {
      oldText = await readFile(resolved, "utf8");
    } catch (err) {
      if (err && err.code === "ENOENT") return; // создание файла, не потеря
      throw err;
    }
    const oldLines = countTextLines(oldText);
    const newLines = countTextLines(args.content);
    if (oldLines < CURATED_MIN_LINES || newLines * 5 >= oldLines * 2) return;

    if (await takeCuratedMarker(resolved)) {
      await logEvent(CURATED_WRITE_LOG, { file_path: filePath, decision: "allow-marker", old_lines: oldLines, new_lines: newLines, marker_used: true });
      return;
    }
    const reason = `Write заблокирован: ${basename(filePath)} сократится с ${oldLines} до ${newLines} строк (меньше 40% от прежнего), и большая часть записей пропадёт. Верни недостающее содержимое или правь файл через edit. Если полная перезапись и есть задача — сначала спроси пользователя. Только после его согласия выполни \`python3 ~/.claude/hooks/curated-write-guard.py --allow ${shellQuoteArg(filePath)}\` и повтори write. Разрешение действует 15 минут и на одну запись.`;
    await logEvent(CURATED_WRITE_LOG, { file_path: filePath, decision: "deny", old_lines: oldLines, new_lines: newLines, marker_used: false });
    throw new Error(reason);
  } catch (err) {
    if (err instanceof Error && err.message.startsWith("Write заблокирован")) throw err;
    await logEvent(CURATED_WRITE_LOG, { file_path: null, decision: "allow-on-error", reason: err && err.name ? err.name : "Error" }); // только тип: сообщение может цитировать вход
  }
}

async function wasReminded(sessionID, filePath) {
  try {
    const text = await readFile(join(LOG_DIR, DOCS_DRIFT_LOG), "utf8");
    for (const line of text.split("\n")) {
      if (!line) continue;
      try {
        const rec = JSON.parse(line);
        if (rec.session_id === sessionID && rec.file_path === filePath) return true;
      } catch {
        /* пропускаем битую строку */
      }
    }
  } catch {
    /* лога ещё нет — значит не напоминали */
  }
  return false;
}

async function handleDocsDrift(input, output) {
  const filePath = (input.args || {}).filePath;
  if (!filePath) return;
  const resolved = resolve(filePath);
  const isAgentFile = resolved.startsWith(AGENTS_DIR + sep) && resolved.endsWith(".md");
  if (!ORCH_FILES.has(resolved) && !isAgentFile) return;
  if (await wasReminded(input.sessionID, resolved)) return;
  await logEvent(DOCS_DRIFT_LOG, { session_id: input.sessionID, file_path: resolved });
  const note = `Ты изменил файл оркестрации (${resolved}). Если изменение существенное (новая роль или тир, другая механика эскалации, другой формат брифа или лога) — обнови ${ORCH_DOC_PATH}. Если это мелкая правка, ничего не делай.`;
  if (output && typeof output.output === "string") output.output = `${output.output}\n\n[docs-drift] ${note}`;
}

function mcpServerOf(toolName) {
  if (!toolName || !toolName.startsWith("mcp__")) return null;
  const parts = toolName.slice(5).split("__");
  return parts.length >= 2 && parts[0] ? parts[0] : null;
}

function classifyMcpFailure(text) {
  for (const [name, re] of MCP_FAILURE_CLASSES) if (re.test(text)) return name;
  return null;
}

function maskMcpText(text) {
  let out = text;
  for (const [re, repl] of MCP_SECRETS) out = out.replace(re, repl);
  return out;
}

async function loadMcpState() {
  try {
    const parsed = JSON.parse(await readFile(MCP_HEALTH_STATE, "utf8"));
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

async function saveMcpState(state) {
  try {
    await mkdir(LOG_DIR, { recursive: true });
    await writeFile(MCP_HEALTH_STATE, JSON.stringify(state, null, 1));
  } catch {
    /* состояние не критично — теряем счётчик, не рушим прогон */
  }
}

async function handleMcpHealth(input, output) {
  if (process.env.OPENCODE_MCP_HEALTH === "0") return;
  const server = mcpServerOf(input.tool);
  if (!server) return;
  const rawText = String((output || {}).output || "");
  const failureClass = classifyMcpFailure(rawText);
  if (!failureClass) return; // нет распознанного паттерна сбоя — считаем успехом

  const excerpt = maskMcpText(rawText.replace(/\s+/g, " ")).slice(0, MCP_EXCERPT_LIMIT);
  const now = Date.now();
  const state = await loadMcpState();
  const previous = state[server] || {};
  const fresh = previous.lastSeen && now - previous.lastSeen <= RESET_AFTER_MS && previous.class === failureClass;
  const count = fresh ? (previous.count || 0) + 1 : 1;
  state[server] = { class: failureClass, count, lastSeen: now, firstSeen: fresh ? previous.firstSeen : now };
  await saveMcpState(state);

  await logEvent(MCP_FAILURES_LOG, {
    schema: 1,
    sessionID: input.sessionID,
    server,
    tool: input.tool,
    class: failureClass,
    consecutive: count,
    excerpt,
  });

  const repeat = count > 1 ? ` Это ${count}-й подряд сбой этого сервера.` : "";
  const note = `MCP-сервер \`${server}\` упал (${failureClass}): ${MCP_ADVICE[failureClass]}${repeat} Записано в ~/.claude/logs/${MCP_FAILURES_LOG}.`;
  if (output && typeof output.output === "string") output.output = `${output.output}\n\n[mcp-health] ${note}`;
}

export const ClaudeHooks = async ({ directory }) => {
  return {
    event: async ({ event }) => {
      try {
        if (event.type === "session.created") attachChildSession(event.properties.info);
        else if (event.type === "message.updated") recordAssistantMessage(event.properties.info);
      } catch {
        /* фоновая телеметрия не должна ронять сессию */
      }
    },

    "tool.execute.after": async (input, output) => {
      const tool = input.tool;

      if (tool === "skill") {
        recordSkillLoad(input.args, (output || {}).metadata);
        return;
      }

      if (tool === "edit" || tool === "write") {
        try {
          await handleDocsDrift(input, output);
        } catch {
          /* напоминание никогда не должно ломать прогон */
        }
        return;
      }

      if (tool !== "task") {
        try {
          await handleMcpHealth(input, output);
        } catch {
          /* наблюдаемость никогда не должна ломать прогон */
        }
        return;
      }

      const call = pendingTaskCalls.get(input.callID) || {};
      const args = input.args || call.args || {};
      const text = String(args.prompt || args.description || "");
      const slice = text.match(SLICE_ID_RE);
      const tier = text.match(/^[ \t]*(?:[-*] )?`?tier`?[ \t]*[:=][ \t]*`?(T[123])/im);
      const failure = text.match(/^[ \t]*(?:[-*] )?`?previous_failure_class`?[ \t]*[:=][ \t]*`?(executor|spec|env|slicing)/im);
      const usage = summarizeChildSession(call.childSessionID);

      const subagentType = args.subagent_type || args.subagentType || undefined;
      const report = output ? output.output : undefined;
      let contract = { verdict: null, status: "unknown", reasons: [] };
      try {
        const reportPresent = Boolean(output) && Object.prototype.hasOwnProperty.call(output, "output");
        contract = validateReport(subagentType, reportPresent, report);
      } catch {
        /* валидация контракта никогда не должна ломать логирование прогона */
      }
      // ROLE_CONTRACTS не покрывает роль (exempt) или сама валидация не
      // отработала (unknown) — тогда контрактного вердикта нет, и используем
      // прежний нестрогий поиск по заголовку/статусу как приближение, а не
      // оставляем поле пустым. Намеренное расхождение с Python: там
      // verdict_status() в этом случае остаётся null/"not_applicable" —
      // здесь `verdict` всё равно заполняется нестрогой эвристикой, а
      // строгий исход остаётся в отдельном contractStatus/verdictStatus.
      const verdict =
        contract.verdict ??
        (contract.status === "exempt" || contract.status === "unknown" ? extractVerdict(report) : undefined);

      await logEvent(SUBAGENT_LOG, {
        // schema 2: добавлены contractStatus/contractReasons/verdictStatus —
        // порт валидации ролевых контрактов из log-subagent.py (см.
        // report-contracts.mjs). Старые строки со schema 1 не имеют этих
        // полей — agent-stats.py считает их "нет данных (старые строки)".
        schema: 2,
        hookEvent: "tool.execute.after",
        sessionID: input.sessionID,
        childSessionID: call.childSessionID || undefined,
        tool: input.tool,
        subagentType,
        description: args.description || undefined,
        sliceId: slice ? slice[1] : undefined,
        tier: tier ? tier[1] : undefined,
        previousFailureClass: failure ? failure[1] : undefined,
        verdict,
        verdictStatus: verdictStatus(contract.status, contract.verdict),
        contractStatus: contract.status,
        contractReasons: contract.reasons,
        duration_s: call.startedAt ? Math.round((Date.now() - call.startedAt) / 100) / 10 : undefined,
        ...usage,
      });

      pendingTaskCalls.delete(input.callID);
      if (call.childSessionID) childSessionMessages.delete(call.childSessionID);
    },

    "tool.execute.before": async (input, output) => {
      const tool = input.tool;
      const args = output.args || input.args || {};

      if (tool === "read") {
        const denial = await readDenial(args, directory);
        if (denial) throw new Error(denial);
        return;
      }

      if (tool === "edit" || tool === "write") {
        await handleConfigProtection(tool, args);
        if (tool === "write") await handleCuratedWriteGuard(args, directory);
        return;
      }

      if (TRINO_TOOL_RE.test(tool) && !isInsideProject(directory)) {
        throw new Error(
          "Trino MCP ограничен настроенным проектом и его воркtree-ами. Эта сессия работает в другом проекте — обращение к складу данных здесь не предусмотрено."
        );
      }

      if (tool === "task") {
        const subagentType = args.subagent_type || args.subagentType || "general-purpose";
        // Регистрируем вызов для логирования только после гейта — если он бросит
        // исключение, tool.execute.after для этого callID никогда не наступит,
        // и запись осталась бы в pendingTaskCalls навсегда.
        if (!EXEMPT_AGENTS.has(subagentType) && process.env.OPENCODE_ORCHESTRATION_GATE !== "0" && !loadedSkills.has(SKILL_NAME)) {
          throw new Error(
            `Делегирование в subagentType=${subagentType} без загруженной доктрины. Сначала загрузи навык ${SKILL_NAME}: вызови tool "skill" с именем "${SKILL_NAME}", прочитай его и повтори вызов task. Гейт не распространяется на справки и одиночное ревью: ${[...EXEMPT_AGENTS].join(", ")}.`
          );
        }
        if (SLICE_GATE_AGENTS.has(subagentType) && process.env.OPENCODE_SLICE_GATE !== "0") {
          const text = String(args.prompt || args.description || "");
          if (!SLICE_ID_RE.test(text)) {
            throw new Error(
              `Делегирование в subagentType=${subagentType} без строки slice_id в промпте. Добавь в промпт строку \`slice_id: <name>\` (для внепланового прогона подойдёт \`slice_id: adhoc\`) и повтори вызов task.`
            );
          }
        }
        if (CHECKLIST_GATE_AGENTS.has(subagentType) && process.env.OPENCODE_BRIEF_CHECKLIST_GATE !== "0") {
          const text = String(args.prompt || args.description || "");
          const missing = CHECKLIST_FIELDS.filter((name) => !CHECKLIST_RE[name].test(text));
          if (missing.length) {
            throw new Error(
              `Делегирование в subagentType=${subagentType} без обязательных строк брифа: ${missing.join(", ")}. Добавь в промпт каждую строку вида \`<поле>: <значение>\`, значение на той же строке. Если поле неприменимо, допустимы \`none — <причина>\` или \`n/a\` (с причиной). Для \`divisible\` значение: \`yes\` или \`no\` и причина на той же строке, например \`divisible: no — один парсер\`. Для \`fails_when\` значение: наблюдаемый признак провала проверки, например \`fails_when: non-zero exit, or "0 passed"\`; без запускаемой команды: \`fails_when: n/a — <причина>\`. Затем повтори вызов task.`
            );
          }
        }
        pendingTaskCalls.set(input.callID, { sessionID: input.sessionID, args, startedAt: Date.now(), childSessionID: null });
      }
    },
  };
};

export default ClaudeHooks;
