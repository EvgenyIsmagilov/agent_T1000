#!/usr/bin/env node
// Проверка read-хука плагина claude-hooks.js (OpenCode) на временных файлах.
// Запуск под node:  node ~/.config/opencode/tests/claude-hooks/run.mjs
// Запуск под bun (рантайм OpenCode, встроен в его бинарь):
//   BUN_BE_BUN=1 ~/.local/bin/opencode ~/.config/opencode/tests/claude-hooks/run.mjs
// Скрипт сам перезапускает себя с HOME=<корень>/fakehome тем же рантаймом и отдаёт код дочернего процесса.
// Код возврата 0 — все проверки прошли, 1 — есть провалы, 2 — HOME подменить не удалось.
// Каждый запуск создаёт свой корень <tmpdir>/opencode-claude-hooks-test/run-XXXXXX и удаляет его в конце, параллельные запуски
// не мешают друг другу. OPENCODE_HOOKS_TEST_ROOT (абсолютный путь) меняет родителя вместо tmpdir. По умолчанию под ~/.config/opencode ничего не пишется.
// Плагин пишет логи в ~/.claude/logs: HOME подменён до его импорта, настоящие логи не трогаются.
// Эталон для решений и оглавлений — питон-хук ~/.claude/hooks/check-file-size.py (секция «сверка»).
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { access, chmod, mkdir, readFile, realpath, rm, symlink, utimes, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { posixRealpath } from "../../lib/posix-realpath.mjs";
import { makeRoot } from "./root.mjs";

const SELF = fileURLToPath(import.meta.url);

// Под bun (рантайм OpenCode) смена process.env.HOME на лету не доходит до os.homedir(): плагин писал бы в настоящий
// ~/.claude/logs. Поэтому родитель создаёт временный корень вне дерева конфига и перезапускает скрипт с HOME=<корень>/fakehome
// тем же рантаймом; потом чистит корень и отдаёт код дочернего процесса.
if (!process.env.OPENCODE_HOOKS_TEST_RUN_ROOT) {
  let root;
  try {
    root = await makeRoot();
  } catch (error) {
    console.error(error.message);
    process.exit(2);
  }
  const fakeHome = join(root, "fakehome");
  await mkdir(fakeHome, { recursive: true });
  const child = spawn(process.execPath, [SELF], {
    stdio: "inherit",
    env: { ...process.env, HOME: fakeHome, OPENCODE_HOOKS_TEST_RUN_ROOT: root, OPENCODE_HOOKS_TEST_REAL_HOME: homedir() },
  });
  let interrupted = 0; // номер сигнала: при прерывании корень всё равно убирается
  for (const [name, num] of [["SIGINT", 2], ["SIGTERM", 15]]) {
    process.on(name, () => {
      interrupted = num;
      child.kill("SIGTERM");
    });
  }
  const status = await new Promise((done) => {
    child.once("error", () => done(1));
    child.once("exit", (code) => done(code ?? 1)); // сигнал или ошибка запуска — не успех
  });
  await rm(root, { recursive: true, force: true });
  process.exit(interrupted ? 128 + interrupted : status);
}
const ROOT = process.env.OPENCODE_HOOKS_TEST_RUN_ROOT;
const WORK = join(ROOT, "work"); // рабочий каталог сессии: directory плагина и cwd питон-хука
const OUTSIDE = join(ROOT, "outside"); // рядом с WORK, но вне его
const SIBLING = `${WORK}-sibling`; // имя начинается с имени WORK: проверка по строковому префиксу его бы пропустила
const LINKED = `${WORK}-link`; // симлинк на WORK: рабочий каталог, названный через ссылку
const FAKE_HOME = join(ROOT, "fakehome");
const BROKEN_HOME = join(ROOT, "brokenhome");
const REAL_HOME = process.env.OPENCODE_HOOKS_TEST_REAL_HOME; // домашний каталог до подмены HOME
if (resolve(homedir()) !== resolve(FAKE_HOME)) {
  console.error(`os.homedir() = ${homedir()}, нужен ${FAKE_HOME}; запускай без OPENCODE_HOOKS_TEST_RUN_ROOT, скрипт сам подменит HOME`);
  process.exit(2);
}
if (!REAL_HOME) {
  console.error("OPENCODE_HOOKS_TEST_REAL_HOME не задан: он нужен для пути к питон-хуку; запускай без OPENCODE_HOOKS_TEST_RUN_ROOT");
  process.exit(2);
}
const LOG = join(FAKE_HOME, ".claude", "logs", "file-read-guardrail.jsonl");
const PLUGIN = process.env.PLUGIN_PATH ?? join(dirname(SELF), "..", "..", "plugins", "claude-hooks.js"); // PLUGIN_PATH — для мутантов (mutants.mjs)
const PY_HOOK = join(REAL_HOME, ".claude", "hooks", "check-file-size.py");
const HINT = "Оглавления нет: файл вне рабочей папки сессии.";
const OUTLINE_MARK = "\n\nСтруктура файла:\n";

await mkdir(WORK, { recursive: true }); // корень свежий (mkdtemp), fakehome и HOME подготовил родитель
for (const name of ["OPENCODE_READ_LINE_LIMIT", "OPENCODE_CONFIG_PROTECTION", "OPENCODE_ORCHESTRATION_GATE", "OPENCODE_SLICE_GATE", "OPENCODE_BRIEF_CHECKLIST_GATE", "OPENCODE_WRITE_GUARD", "CLAUDE_READ_LINE_LIMIT", "CLAUDE_WRITE_GUARD"]) {
  delete process.env[name];
}

const pluginUrl = pathToFileURL(PLUGIN).href;
const { ClaudeHooks } = await import(pluginUrl);
const hooks = await ClaudeHooks({ directory: WORK });
const before = hooks["tool.execute.before"];

// ---------- обвязка ----------
let passed = 0;
const failed = [];
async function t(name, fn) {
  try {
    await fn();
    passed += 1;
    console.log(`PASS ${name}`);
  } catch (err) {
    failed.push(name);
    console.log(`FAIL ${name}\n     ${String(err && err.message).split("\n").slice(0, 8).join("\n     ")}`);
  }
}

const nl = (n, make) => Array.from({ length: n }, (_, i) => make(i + 1)).join("\n") + "\n";
const plain = (n) => nl(n, (i) => `line ${i}`);
async function put(rel, content, root = WORK) {
  const path = join(root, rel);
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, content);
  return path;
}

// Вызов хука read: { denied, message }. Внутренняя ошибка, ставшая «отказом», видна по тексту без «порог N».
async function read(args, env = {}) {
  const saved = {};
  for (const [key, value] of Object.entries(env)) {
    saved[key] = process.env[key];
    process.env[key] = value;
  }
  try {
    await before({ tool: "read" }, { args });
    return { denied: false };
  } catch (err) {
    return { denied: true, message: err instanceof Error ? err.message : String(err) };
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
}
async function expectPass(args, env) {
  const r = await read(args, env);
  assert.equal(r.denied, false, `ожидался пропуск, получен отказ: ${String(r.message).slice(0, 300)}`);
}
async function expectDeny(args, env) {
  const r = await read(args, env);
  assert.equal(r.denied, true, "ожидался отказ, получен пропуск");
  assert.match(r.message, /порог \d+/, `это не текст отказа: ${r.message.slice(0, 300)}`);
  return r.message;
}
const outlineOf = (message) => (message.includes(OUTLINE_MARK) ? message.slice(message.indexOf(OUTLINE_MARK) + OUTLINE_MARK.length) : null);
const headOf = (message) => (message.match(/— (\d+) строк, порог (\d+)/) || []).slice(1).join("/");

async function logRecords() {
  try {
    return (await readFile(LOG, "utf8")).split("\n").filter(Boolean).map((line) => JSON.parse(line));
  } catch {
    return [];
  }
}

// ---------- 0. синтаксис ----------
await t("синтаксис: node --check плагина", () => {
  if (process.versions.bun) return; // под bun нет флага --check
  const r = spawnSync(process.execPath, ["--check", PLUGIN], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
});

// ---------- 1. размер чтения (файл в 1000 строк, порог 350, offset 1-based) ----------
const big = await put("big.txt", plain(1000));
await t("отказ: целиком, текст с файлом, числами и советом читать частями или делегировать", async () => {
  const message = await expectDeny({ filePath: big });
  // встроенные субагенты OpenCode 1.19.5 — explore и general (строчными); Explore и general-purpose — имена Claude Code
  for (const part of [big, "1000 строк", "порог 350", "offset", "limit", "не больше 350 строк за вызов", 'tool "read"', 'tool "task"', "subagentType=explore или general)"]) {
    assert.ok(message.includes(part), `нет «${part}» в: ${message}`);
  }
  for (const part of ["Explore", "general-purpose"]) assert.ok(!message.includes(part), `имя Claude Code «${part}» в: ${message}`);
  assert.equal(outlineOf(message), null, "у .txt нет оглавления");
});

const sizeCases = [
  // [args, ожидание, сколько строк вернёт read (для понимания)]
  [{}, "deny", 1000],
  [{ limit: 350 }, "pass", 350],
  [{ limit: 351 }, "deny", 351],
  [{ offset: 1, limit: 350 }, "pass", 350],
  [{ offset: 651 }, "pass", 350],
  [{ offset: 650 }, "deny", 351],
  [{ offset: 900 }, "pass", 101],
  [{ offset: 1000 }, "pass", 1],
  [{ offset: 1001 }, "pass", 0],
  [{ offset: 5000 }, "pass", 0],
  [{ offset: 100, limit: 2000 }, "deny", 901],
  [{ offset: 100, limit: 300 }, "pass", 300],
  [{ offset: 700, limit: 5000 }, "pass", 301],
  [{ offset: 600, limit: 5000 }, "deny", 401],
  [{ pages: "1-3" }, "deny", 1000],
  [{ pages: "1-3", limit: 100 }, "pass", 100],
  // не целое больше нуля = параметр не задан
  [{ limit: "100" }, "deny", 1000],
  [{ limit: true }, "deny", 1000],
  [{ limit: -5 }, "deny", 1000],
  [{ limit: 0 }, "deny", 1000],
  [{ limit: 1.5 }, "deny", 1000],
  [{ limit: null }, "deny", 1000],
  [{ limit: Number.NaN }, "deny", 1000],
  [{ offset: "900" }, "deny", 1000],
  [{ offset: true }, "deny", 1000],
  [{ offset: -3 }, "deny", 1000],
  [{ offset: 0 }, "deny", 1000],
  [{ offset: 900.5 }, "deny", 1000],
  [{ offset: null }, "deny", 1000],
  [{ limit: 100, offset: "900" }, "pass", 100],
  [{ limit: "100", offset: 900 }, "pass", 101],
  [{ limit: 350, offset: -1 }, "pass", 350],
  [{ limit: 350, offset: true }, "pass", 350],
];
for (const [args, want, size] of sizeCases) {
  await t(`размер: ${JSON.stringify(args)} (≈${size} строк) → ${want}`, async () => {
    if (want === "pass") await expectPass({ filePath: big, ...args });
    else await expectDeny({ filePath: big, ...args });
  });
}

await t("размер: без limit read отдаёт не больше 2000 строк — порог 2000 пропускает файл в 2500 строк, 1999 нет", async () => {
  const file = await put("m2500.txt", plain(2500));
  await expectPass({ filePath: file }, { OPENCODE_READ_LINE_LIMIT: "2000" });
  await expectDeny({ filePath: file }, { OPENCODE_READ_LINE_LIMIT: "1999" });
});
await t("размер: pages на маленьком текстовом файле → пропуск", async () => {
  await expectPass({ filePath: await put("small.txt", plain(100)), pages: "1-5" });
});
await t("порог: ровно 350 строк целиком → пропуск, 351 → отказ", async () => {
  await expectPass({ filePath: await put("s350.txt", plain(350)) });
  await expectDeny({ filePath: await put("s351.txt", plain(351)) });
});
await t("порог: последняя строка без \\n не считается (как count_lines питон-хука): 350 + хвост → пропуск", async () => {
  await expectPass({ filePath: await put("s350tail.txt", plain(350) + "хвост без перевода строки") });
  await expectDeny({ filePath: await put("s351tail.txt", plain(351) + "хвост без перевода строки") });
});
await t("порог: OPENCODE_READ_LINE_LIMIT не целое из цифр (текст, пусто, пробелы, Infinity, 1e3, 0x10) → порог по умолчанию 350, а не 0, бесконечность или отказ на любой файл", async () => {
  const small = await put("small.txt", plain(100));
  // " " Number() читает как 0, "Infinity" — как бесконечность, "1e3" — как 1000, "0x10" — как 16; int() питон-хука не принимает ничего из этого
  for (const value of ["abc", "", "NaN", "1e", " ", "Infinity", "1e3", "0x10"]) {
    await expectPass({ filePath: small }, { OPENCODE_READ_LINE_LIMIT: value });
    const message = await expectDeny({ filePath: big }, { OPENCODE_READ_LINE_LIMIT: value });
    assert.ok(message.includes("порог 350"), `${JSON.stringify(value)}: ${message}`);
  }
});
await t("порог: целое из цифр с пробелами по краям принимается, как у int() питон-хука; 0 — явный порог 0", async () => {
  const file = await put("s150.txt", plain(150));
  const message = await expectDeny({ filePath: file }, { OPENCODE_READ_LINE_LIMIT: " 100 " });
  assert.ok(message.includes("порог 100") && message.includes("не больше 100 строк за вызов"), message);
  await expectPass({ filePath: file }, { OPENCODE_READ_LINE_LIMIT: " 150 " });
  assert.ok((await expectDeny({ filePath: file }, { OPENCODE_READ_LINE_LIMIT: "0" })).includes("порог 0"));
});
await t("порог: OPENCODE_READ_LINE_LIMIT=100 меняет порог и текст", async () => {
  const file = await put("s150.txt", plain(150));
  const message = await expectDeny({ filePath: file }, { OPENCODE_READ_LINE_LIMIT: "100" });
  assert.ok(message.includes("порог 100") && message.includes("не больше 100 строк за вызов"), message);
  await expectPass({ filePath: file, limit: 100 }, { OPENCODE_READ_LINE_LIMIT: "100" });
  await expectDeny({ filePath: file, limit: 101 }, { OPENCODE_READ_LINE_LIMIT: "100" });
});

// ---------- 2. пропуск по расширению ----------
await t("PDF и картинки пропускаются по расширению (в том числе с pages и в верхнем регистре)", async () => {
  const pdf = await put("doc.pdf", plain(1000));
  await expectPass({ filePath: pdf });
  await expectPass({ filePath: pdf, pages: "1-5" });
  await expectPass({ filePath: await put("DOC.PDF", plain(1000)) });
  await expectPass({ filePath: await put("pic.png", plain(1000)) });
});

// ---------- 3. оглавление ----------
const pyMod = [
  "import os", "", "class Foo:", "    def bar(self):", "        return 1", "", "async def baz():", "    pass",
  ...Array.from({ length: 392 }, (_, i) => `x = ${i + 1}`),
].join("\n") + "\n";
await t("оглавление .py: класс, метод, async def с номерами строк, без отступов", async () => {
  const message = await expectDeny({ filePath: await put("mod.py", pyMod) });
  assert.ok(message.startsWith("Файл ") && message.includes("400 строк"), message);
  assert.equal(outlineOf(message), "L3: class Foo:\nL4: def bar(self):\nL7: async def baz():");
});

const defs = (n) => nl(400, (i) => (i <= 2 * n ? (i % 2 ? `def f${(i + 1) / 2}():` : "    pass") : `x = ${i}`));
await t("оглавление: 100 символов → 60 строк и хвост «… ещё 40 символов не показано»", async () => {
  const message = await expectDeny({ filePath: await put("capped.py", defs(100)) });
  const lines = outlineOf(message).split("\n");
  assert.equal(lines.length, 61);
  assert.equal(lines[0], "L1: def f1():");
  assert.equal(lines[59], "L119: def f60():");
  assert.equal(lines[60], "… ещё 40 символов не показано");
});
await t("оглавление: ровно 60 символов — без хвоста, 61 — «… ещё 1 символов не показано»", async () => {
  const sixty = outlineOf(await expectDeny({ filePath: await put("cap60.py", defs(60)) })).split("\n");
  assert.equal(sixty.length, 60);
  assert.equal(sixty[59], "L119: def f60():");
  const sixtyOne = outlineOf(await expectDeny({ filePath: await put("cap61.py", defs(61)) })).split("\n");
  assert.equal(sixtyOne.length, 61);
  assert.equal(sixtyOne[60], "… ещё 1 символов не показано");
});

const mdLines = [
  "# Title", "intro", "```bash", "# comment inside", "```", "## Section", "~~~", "# hidden tilde", "~~~",
  "````", "```", "~~~~", "# hidden nested", "````", "### After", "```text", "``` not closing", "# hidden4", "```",
  "#### Last", "#hashtag", "    # indented four spaces", "   ### three spaces", "####### seven", "#",
];
await t("оглавление .md: заборы ``` ~~~ ```` пропускаются, закрывает только такой же символ без текста после", async () => {
  const body = [...mdLines, ...Array.from({ length: 400 - mdLines.length }, (_, i) => `text ${i}`)].join("\n") + "\n";
  const message = await expectDeny({ filePath: await put("doc.md", body) });
  assert.equal(outlineOf(message), ["L1: # Title", "L6: ## Section", "L15: ### After", "L20: #### Last", "L23: ### three spaces", "L25: #"].join("\n"));
});

await t("оглавление: BOM и CRLF в .md не прячут заголовок первой строки и не попадают в текст", async () => {
  const body = "\uFEFF# Title\r\n" + Array.from({ length: 399 }, (_, i) => `text ${i}\r\n`).join("") + "## Tail\r\n";
  const message = await expectDeny({ filePath: await put("crlf.md", body) });
  assert.equal(outlineOf(message), "L1: # Title\nL401: ## Tail");
});

await t("оглавление .gd / .cs / .ts: типовые символы", async () => {
  const pad = (head) => [...head, ...Array.from({ length: 400 }, (_, i) => `// pad ${i}`)].join("\n") + "\n";
  const gd = await expectDeny({ filePath: await put("a.gd", pad(["class_name Player", "extends Node", "signal died", "func _ready():", "\tpass", "var x = 1"]).replaceAll("//", "#")) });
  assert.ok(outlineOf(gd).startsWith("L1: class_name Player\nL3: signal died\nL4: func _ready():"), gd);
  const cs = await expectDeny({ filePath: await put("a.cs", pad(["public class Foo", "{", "    private int _x = 1;", "    public void Run()", "    public void Declared();", "    public int Hp { get; set; }"])) });
  assert.ok(outlineOf(cs).startsWith("L1: public class Foo\nL4: public void Run()"), cs);
  assert.ok(!outlineOf(cs).includes("Declared") && !outlineOf(cs).includes("_x"), cs);
  const ts = await expectDeny({ filePath: await put("a.ts", pad(["import x from 'y';", "export const a = 1;", "async function f() {}", "describe('s', () => {", "exports.b = 2;"])) });
  assert.ok(outlineOf(ts).startsWith("L2: export const a = 1;\nL3: async function f() {}\nL4: describe('s', () => {"), ts);
  assert.ok(!outlineOf(ts).includes("exports"), ts);
});

await t("оглавление: строка режется по 120 кодовым точкам, пара суррогатов не рвётся", async () => {
  const body = nl(400, (i) => (i === 1 ? "def " + "x".repeat(115) + "😀😀😀" : i === 2 ? "def " + "я".repeat(150) + "():" : `x = ${i}`));
  const message = await expectDeny({ filePath: await put("wide.py", body) });
  assert.equal(outlineOf(message), `L1: def ${"x".repeat(115)}😀\nL2: def ${"я".repeat(116)}`);
  assert.ok(!/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(message), "в тексте одинокий суррогат");
});

await t("оглавление: символ в последней строке без \\n попадает в список", async () => {
  const message = await expectDeny({ filePath: await put("tail.py", nl(399, (i) => `x = ${i}`) + "def last(): pass") });
  assert.equal(outlineOf(message), "L400: def last(): pass");
});

await t("оглавление: расширение без шаблона — отказ без оглавления", async () => {
  const message = await expectDeny({ filePath: await put("data.json", nl(400, (i) => `def f${i}():`)) });
  assert.equal(outlineOf(message), null);
});

// ---------- 4. закрытые пути: отказ есть, оглавления нет ----------
const secretBody = nl(400, (i) => (i % 2 ? `def secret_fn${i}():` : "    pass"));
const protectedPaths = {
  ".ENV.py": await put(".ENV.py", secretBody),
  "Secrets/x.py": await put("Secrets/x.py", secretBody),
  "a/SECRETS/b/c.md": await put("a/SECRETS/b/c.md", nl(400, (i) => `# secret heading ${i}`)),
  ".Env.local.ts": await put(".Env.local.ts", nl(400, (i) => `export const secret${i} = 1;`)),
};
for (const [label, path] of Object.entries(protectedPaths)) {
  await t(`закрытый путь ${label}: отказ без оглавления`, async () => {
    const message = await expectDeny({ filePath: path });
    assert.equal(outlineOf(message), null, `оглавление у закрытого файла: ${message.slice(0, 300)}`);
    assert.ok(!message.includes("secret"), message);
    assert.ok(!message.includes("\n\n"), message);
  });
}
await put("vault/secrets/real.py", secretBody);
await symlink("vault/secrets/real.py", join(WORK, "link.py"));
await symlink("vault/secrets", join(WORK, "pubdir"));
await symlink(".ENV.py", join(WORK, "link-env.py"));
for (const rel of ["link.py", "pubdir/real.py", "link-env.py"]) {
  await t(`закрытый путь через симлинк ${rel}: отказ без оглавления`, async () => {
    const message = await expectDeny({ filePath: join(WORK, rel) });
    assert.equal(outlineOf(message), null, `оглавление через симлинк: ${message.slice(0, 300)}`);
    assert.ok(!message.includes("secret"), message);
  });
}
// имя закрыто правилом, а после раскрытия симлинка путь обычный: оглавления всё равно быть не должно
await put("innocent/ok.py", secretBody);
await mkdir(join(WORK, "linkarea"), { recursive: true });
await symlink("../innocent", join(WORK, "linkarea", "secrets"));
await symlink("innocent/ok.py", join(WORK, ".env.alias.py"));
for (const rel of ["linkarea/secrets/ok.py", ".env.alias.py"]) {
  await t(`закрытое имя у симлинка ${rel}, цель обычная: отказ без оглавления`, async () => {
    const message = await expectDeny({ filePath: join(WORK, rel) });
    assert.equal(outlineOf(message), null, `оглавление у ${rel}: ${message.slice(0, 300)}`);
    assert.ok(!message.includes("secret_fn"), message);
  });
}
await t("закрытый путь с «..» и относительный (от cwd) — без оглавления", async () => {
  await mkdir(join(WORK, "sub"), { recursive: true });
  const cwd = process.cwd();
  process.chdir(WORK);
  try {
    for (const filePath of [`${WORK}/sub/../Secrets/x.py`, "Secrets/x.py", "link.py", "./pubdir/real.py"]) {
      const message = await expectDeny({ filePath });
      assert.equal(outlineOf(message), null, `оглавление у ${filePath}`);
    }
  } finally {
    process.chdir(cwd);
  }
});
await t("не закрытые пути (контроль): secrets.py, .envrc.py, обычный .py — с оглавлением", async () => {
  for (const name of ["secrets.py", ".envrc.py", "plain_ok.py"]) {
    const message = await expectDeny({ filePath: await put(name, secretBody) });
    assert.ok(outlineOf(message)?.startsWith("L1: def secret_fn1():"), `${name}: ${message.slice(0, 200)}`);
  }
});
await t("закрытый файл в пределах порога — пропуск, как и прежде", async () => {
  await expectPass({ filePath: await put("Secrets/small.py", "def a():\n    pass\n") });
});

// ---------- 4b. вне рабочего каталога: отказ есть, оглавления нет ----------
// Хук идёт раньше запроса разрешения на внешний каталог: оглавление выдало бы структуру файла до ответа пользователя.
// Файл считается по реальному пути (симлинки раскрыты) и по компонентам пути: WORK-sibling не внутри WORK.
const docBody = nl(400, (i) => (i === 1 ? "# Title" : i === 2 ? "## Section" : `text ${i}`));
const DOC_OUTLINE = "L1: # Title\nL2: ## Section";
const insideDoc = await put("scope/doc.md", docBody);
const outsideDocs = {
  "соседний каталог": await put("doc.md", docBody, OUTSIDE),
  "сосед с общим префиксом имени": await put("doc.md", docBody, SIBLING),
  "через «..» из рабочего каталога": `${WORK}/../outside/doc.md`, // по строке начинается с WORK, по факту вне него (join() схлопнул бы «..»)
};
await symlink(join(OUTSIDE, "doc.md"), join(WORK, "scope", "link-out.md"));
await symlink(OUTSIDE, join(WORK, "scope", "dir-out"));
await symlink(insideDoc, join(OUTSIDE, "link-in.md"));
await symlink(WORK, LINKED);

await t("порог: «+100», «1_000», «-5», арабские цифры → 350; « 400 » и NBSP по краям принимаются", async () => {
  const small = await put("small.txt", plain(100));
  for (const value of ["+100", "1_000", "-5", "\u0661\u0660\u0660"]) {
    await expectPass({ filePath: small }, { OPENCODE_READ_LINE_LIMIT: value });
    assert.ok((await expectDeny({ filePath: big }, { OPENCODE_READ_LINE_LIMIT: value })).includes("порог 350"), value);
  }
  assert.ok((await expectDeny({ filePath: big }, { OPENCODE_READ_LINE_LIMIT: " 400 " })).includes("порог 400"));
  assert.ok((await expectDeny({ filePath: big }, { OPENCODE_READ_LINE_LIMIT: "\u00a0400\u00a0" })).includes("порог 400"));
});

// Отказ read у другого экземпляра плагина (с другим directory): текст отказа.
async function denyWith(instance, args) {
  try {
    await instance["tool.execute.before"]({ tool: "read" }, { args });
  } catch (err) {
    assert.match(err.message, /порог \d+/, err.message.slice(0, 300));
    return err.message;
  }
  return assert.fail("ожидался отказ, получен пропуск");
}

await t("контроль: файл внутри рабочего каталога получает оглавление", async () => {
  assert.equal(outlineOf(await expectDeny({ filePath: insideDoc })), DOC_OUTLINE);
});
for (const [label, filePath] of Object.entries(outsideDocs)) {
  await t(`вне рабочего каталога (${label}): отказ с числами и записью в лог, без оглавления`, async () => {
    const count = (await logRecords()).length;
    const message = await expectDeny({ filePath });
    assert.equal(headOf(message), "400/350");
    assert.equal(outlineOf(message), null, `оглавление вне каталога: ${message.slice(0, 300)}`);
    assert.ok(!message.includes("Title") && !message.includes("Section"), message);
    const records = await logRecords();
    assert.equal(records.length, count + 1);
    assert.deepEqual([records.at(-1).file_path, records.at(-1).decision], [filePath, "deny"]);
  });
}
for (const rel of ["scope/link-out.md", "scope/dir-out/doc.md"]) {
  await t(`симлинк из рабочего каталога наружу ${rel}: отказ без оглавления`, async () => {
    const message = await expectDeny({ filePath: join(WORK, rel) });
    assert.equal(outlineOf(message), null, message.slice(0, 300));
  });
}
await t("симлинк вне рабочего каталога на файл внутри: решает реальный путь — оглавление есть", async () => {
  assert.equal(outlineOf(await expectDeny({ filePath: join(OUTSIDE, "link-in.md") })), DOC_OUTLINE);
});
await t("рабочий каталог через симлинк (directory — ссылка на WORK): внутри оглавление есть, снаружи нет", async () => {
  const linked = await ClaudeHooks({ directory: LINKED });
  assert.equal(outlineOf(await denyWith(linked, { filePath: insideDoc })), DOC_OUTLINE);
  assert.equal(outlineOf(await denyWith(linked, { filePath: join(LINKED, "scope", "doc.md") })), DOC_OUTLINE);
  assert.equal(outlineOf(await denyWith(linked, { filePath: join(OUTSIDE, "doc.md") })), null);
});
await t("регистр пути на macOS (APFS): файл и каталог в другом регистре — внутри, оглавление есть, подсказки нет; сосед SESSIONX — снаружи", async () => {
  const swap = (x) => [...x].map((c) => (c === c.toLowerCase() ? c.toUpperCase() : c.toLowerCase())).join("");
  if (process.platform === "darwin" && (await access(swap(insideDoc)).then(() => true, () => false))) {
    const message = await expectDeny({ filePath: swap(insideDoc) });
    assert.equal(outlineOf(message), DOC_OUTLINE);
    assert.ok(!message.includes(HINT));
    const swapped = await ClaudeHooks({ directory: swap(WORK) });
    assert.equal(outlineOf(await denyWith(swapped, { filePath: insideDoc })), DOC_OUTLINE);
  }
  const upper = await put("doc.md", docBody, SIBLING.replace(/-sibling$/, "-SIBLING"));
  assert.equal(outlineOf(await expectDeny({ filePath: upper })), null);
});
await t("рабочий каталог «/» содержит любой файл: корень не ломает сравнение по префиксу", async () => {
  const root = await ClaudeHooks({ directory: "/" });
  assert.equal(outlineOf(await denyWith(root, { filePath: insideDoc })), DOC_OUTLINE);
  assert.equal(outlineOf(await denyWith(root, { filePath: join(OUTSIDE, "doc.md") })), DOC_OUTLINE);
});
await t("рабочий каталог не определён (directory нет или пусто) или не существует: отказ без оглавления", async () => {
  for (const options of [{}, { directory: "" }, { directory: join(ROOT, "no-such-dir") }]) {
    const message = await denyWith(await ClaudeHooks(options), { filePath: insideDoc });
    assert.equal(headOf(message), "400/350");
    assert.equal(outlineOf(message), null, `${JSON.stringify(options)}: ${message.slice(0, 300)}`);
  }
});

await t("подсказка: вне рабочего каталога у файла с оглавлением — последняя строка отказа; внутри, у закрытого пути, у .txt и без каталога — нет", async () => {
  for (const filePath of Object.values(outsideDocs)) {
    const message = await expectDeny({ filePath });
    assert.ok(message.endsWith(`\n\n${HINT}`), message.slice(-200));
  }
  assert.ok(!(await expectDeny({ filePath: insideDoc })).includes(HINT));
  assert.ok(!(await expectDeny({ filePath: await put("scope/nosymbols.py", plain(400)) })).includes(HINT), "внутри, но символов нет");
  for (const rel of [".env.py", "secrets/keys.py", "Secrets/keys.py", ".ENV.py"]) {
    assert.ok(!(await expectDeny({ filePath: await put(rel, docBody, OUTSIDE) })).includes(HINT), rel);
  }
  assert.ok(!(await expectDeny({ filePath: await put("data.txt", docBody, OUTSIDE) })).includes(HINT));
  for (const options of [{}, { directory: "" }, { directory: join(ROOT, "no-such-dir") }]) {
    assert.ok(!(await denyWith(await ClaudeHooks(options), { filePath: insideDoc })).includes(HINT), JSON.stringify(options));
  }
});

// ---------- 5. внутренние ошибки: fail-open ----------
await t("ошибка: нет файла, каталог, нечитаемый файл, не строка в filePath → пропуск и allow-on-error в логе", async () => {
  const unreadable = await put("unreadable.py", nl(500, (i) => `def f${i}(): pass`));
  await chmod(unreadable, 0o000);
  const cases = [join(WORK, "nope.py"), WORK, 12345];
  if (process.getuid && process.getuid() !== 0) cases.push(unreadable);
  for (const filePath of cases) {
    const count = (await logRecords()).length;
    await expectPass({ filePath });
    const records = await logRecords();
    assert.equal(records.length, count + 1, `нет записи в логе для ${filePath}`);
    assert.equal(records.at(-1).decision, "allow-on-error", JSON.stringify(records.at(-1)));
    assert.equal(typeof records.at(-1).reason, "string");
  }
  await chmod(unreadable, 0o600);
});
await t("ошибка: пустой или отсутствующий filePath и пустые args → пропуск без записи в лог", async () => {
  const count = (await logRecords()).length;
  await expectPass({});
  await expectPass({ filePath: "" });
  assert.equal((await before({ tool: "read" }, {})) ?? null, null);
  assert.equal((await logRecords()).length, count);
});

// ---------- 6. лог ----------
await t("лог: отказ пишет короткую причину без оглавления, поля file_path/lines/threshold/decision", async () => {
  const file = await put("logged.py", pyMod);
  const count = (await logRecords()).length;
  const message = await expectDeny({ filePath: file });
  const records = await logRecords();
  assert.equal(records.length, count + 1);
  const last = records.at(-1);
  assert.deepEqual([last.file_path, last.lines, last.threshold, last.decision], [file, 400, 350, "deny"]);
  assert.ok(last.timestamp);
  assert.ok(message.startsWith(last.reason) && message.length > last.reason.length, "причина в логе — начало текста отказа");
  assert.ok(!last.reason.includes("Структура файла") && !last.reason.includes("class Foo"), last.reason);
});
await t("лог: пропуск и PDF ничего не пишут", async () => {
  const count = (await logRecords()).length;
  await expectPass({ filePath: big, limit: 10 });
  await expectPass({ filePath: join(WORK, "doc.pdf") });
  assert.equal((await logRecords()).length, count);
});

// ---------- 7. остальные обработчики не задеты ----------
await t("прочее: не-read инструменты проходят, edit/trino/task-гейты работают", async () => {
  assert.equal((await before({ tool: "bash" }, { args: { command: "ls" } })) ?? null, null);
  const ruff = await put("ruff.toml", "[lint]\nselect = []\n");
  await assert.rejects(before({ tool: "edit" }, { args: { filePath: ruff, oldString: "[]", newString: "['E']" } }), /Правка ruff\.toml заблокирована/);
  assert.equal((await before({ tool: "write" }, { args: { filePath: join(WORK, "new.txt"), content: "x" } })) ?? null, null);
  await assert.rejects(before({ tool: "mcp__trino__execute_query" }, { args: {} }), /Trino MCP ограничен/);
  await assert.rejects(
    before({ tool: "task", sessionID: "s1", callID: "c1" }, { args: { subagent_type: "code-writer-t1", prompt: "slice_id: x" } }),
    /без загруженной доктрины/,
  );
  assert.equal((await before({ tool: "task", sessionID: "s1", callID: "c2" }, { args: { subagent_type: "reviewer", prompt: "x" } })) ?? null, null);
});

// ---------- 7a. гейт строк брифа t2/t3 ----------
const FULL_CHECKLIST = "invariant_paths: a\ndata_sample: b\nspec_check: c\ndivisible: no \u2014 d\nfails_when: non-zero exit\n";
const taskCall = (subagent_type, prompt) =>
  before({ tool: "task", sessionID: "s1", callID: `chk${Math.random()}` }, { args: { subagent_type, prompt } });
const withEnv = async (env, fn) => {
  const old = Object.fromEntries(Object.keys(env).map((k) => [k, process.env[k]]));
  Object.assign(process.env, env);
  try {
    return await fn();
  } finally {
    for (const [k, v] of Object.entries(old)) (v === undefined ? delete process.env[k] : (process.env[k] = v));
  }
};
await t("чеклист брифа: t2/t3 отказ при нехватке одной, двух или всех строк", () =>
  withEnv({ OPENCODE_ORCHESTRATION_GATE: "0" }, async () => {
    const lines = FULL_CHECKLIST.trimEnd().split("\n");
    for (const agent of ["code-writer-t2", "code-writer-t3"]) {
      for (const drop of [[0], [1], [2], [3], [4], [0, 1], [0, 1, 2, 3, 4]]) {
        const prompt = "slice_id: foo\n" + lines.filter((_, i) => !drop.includes(i)).join("\n");
        await assert.rejects(taskCall(agent, prompt), (err) => drop.every((i) => err.message.includes(lines[i].split(":")[0])) && err.message.includes("n/a"), `${agent} ${drop}`);
      }
    }
  }));
await t("чеклист брифа: допустимые формы проходят", () =>
  withEnv({ OPENCODE_ORCHESTRATION_GATE: "0" }, async () => {
    for (const block of [
      FULL_CHECKLIST,
      "invariant_paths: none \u2014 single file\ndata_sample: n/a\nspec_check: none - no ticket\ndivisible: no - single file\nfails_when: n/a \u2014 no command\n",
      "- invariant_paths: a\n* `data_sample`: b\n  `spec_check` = c\n  divisible: no, d\n  - `fails_when`: \"0 passed\"\n",
      ...["divisible: no \u2014 one parser", "- `divisible`: yes, three independent modules", "DIVISIBLE = No (shared invariant)", "divisible: yes - two modules", "divisible: no: reason"].map((d) => FULL_CHECKLIST.replace("divisible: no \u2014 d", d)),
    ]) {
      assert.equal((await taskCall("code-writer-t3", "slice_id: foo\n" + block)) ?? null, null, block);
    }
  }));
await t("чеклист брифа: divisible требует yes/no и причину", () =>
  withEnv({ OPENCODE_ORCHESTRATION_GATE: "0" }, async () => {
    const head = "slice_id: foo\ninvariant_paths: a\ndata_sample: b\nspec_check: c\nfails_when: x\n";
    for (const v of ["divisible: yes", "divisible: no", "divisible: maybe \u2014 x", "divisible: yesterday \u2014 x", "divisible:", "divisible: none \u2014 x", "divisible: yes \u2014", "divisible: `yes`", "divisible: yes|no \u2014 \u043f\u0440\u0438\u0447\u0438\u043d\u0430", "divisible: yes/no \u2014 x", ""]) {
      await assert.rejects(taskCall("code-writer-t2", head + v + "\n"), /divisible: no \u2014 \u043e\u0434\u0438\u043d \u043f\u0430\u0440\u0441\u0435\u0440/, v);
    }
  }));
await t("чеклист брифа: пустое значение и упоминание в прозе — отказ", () =>
  withEnv({ OPENCODE_ORCHESTRATION_GATE: "0" }, async () => {
    await assert.rejects(taskCall("code-writer-t2", "slice_id: foo\ninvariant_paths: a\ndata_sample: b\ndivisible: no - x\nfails_when: x\nspec_check:   \n"), /spec_check/);
    for (const junk of ["`", "``", ":", "-", "`-`"]) {
      await assert.rejects(taskCall("code-writer-t2", `slice_id: foo\ninvariant_paths: a\ndata_sample: b\ndivisible: no - x\nfails_when: x\nspec_check:${junk}\n`), /spec_check/, junk);
    }
    await assert.rejects(taskCall("code-writer-t2", "slice_id: foo\nFill the spec_check: line, data_sample: and invariant_paths: x here\n"), /без обязательных строк/);
  }));
await t("чеклист брифа: fails_when обязателен и требует значение", () =>
  withEnv({ OPENCODE_ORCHESTRATION_GATE: "0" }, async () => {
    const oldFour = "slice_id: foo\ninvariant_paths: a\ndata_sample: b\nspec_check: c\ndivisible: no \u2014 d\n";
    await assert.rejects(taskCall("code-writer-t2", oldFour), (err) => err.message.split("Добавь")[0].includes("fails_when") && err.message.includes("n/a \u2014"));
    for (const junk of ["", "   ", "\u2014", "`", "-", "`-`"]) {
      await assert.rejects(taskCall("code-writer-t3", oldFour + `fails_when:${junk}\n`), /без обязательных строк брифа: fails_when\./, junk);
    }
    await assert.rejects(taskCall("code-writer-t2", oldFour + "Add a fails_when: line with the failure signal here\n"), /без обязательных строк брифа: fails_when\./);
    await withEnv({ OPENCODE_BRIEF_CHECKLIST_GATE: "0" }, async () => {
      assert.equal((await taskCall("code-writer-t2", oldFour)) ?? null, null);
    });
  }));
await t("чеклист брифа: t1 и test-runner не затронуты", () =>
  withEnv({ OPENCODE_ORCHESTRATION_GATE: "0" }, async () => {
    for (const agent of ["code-writer-t1", "test-runner"]) assert.equal((await taskCall(agent, "slice_id: foo")) ?? null, null, agent);
  }));
await t("чеклист брифа: свой рубильник независим; гейт slice_id срабатывает первым", () =>
  withEnv({ OPENCODE_ORCHESTRATION_GATE: "0" }, async () => {
    await withEnv({ OPENCODE_BRIEF_CHECKLIST_GATE: "0" }, async () => {
      assert.equal((await taskCall("code-writer-t2", "slice_id: foo")) ?? null, null);
      await assert.rejects(taskCall("code-writer-t2", "nothing"), /slice_id/);
    });
    await withEnv({ OPENCODE_SLICE_GATE: "0" }, () => assert.rejects(taskCall("code-writer-t2", "slice_id: foo"), /invariant_paths/));
    await assert.rejects(taskCall("code-writer-t2", "nothing"), (err) => /slice_id/.test(err.message) && !/invariant_paths/.test(err.message));
  }));

// ---------- 8. лог недоступен: отказ всё равно бросается ----------
await t("лог недоступен (.claude — файл): отказ с оглавлением не теряется", async () => {
  await mkdir(BROKEN_HOME, { recursive: true });
  await writeFile(join(BROKEN_HOME, ".claude"), "не каталог");
  process.env.HOME = BROKEN_HOME;
  let other;
  try {
    other = await import(`${pluginUrl}?broken-home`);
  } finally {
    process.env.HOME = FAKE_HOME;
  }
  const brokenHooks = await other.ClaudeHooks({ directory: WORK });
  await assert.rejects(
    brokenHooks["tool.execute.before"]({ tool: "read" }, { args: { filePath: join(WORK, "mod.py") } }),
    (err) => err instanceof Error && /порог 350/.test(err.message) && err.message.includes("L3: class Foo:"),
  );
});

// ---------- 9. сверка с питон-хуком ----------
// Обе стороны получают один рабочий каталог WORK: питон — в поле cwd payload, плагин — как directory. Процесс питона стартует
// в ROOT (вне WORK), чтобы запасной путь «каталог процесса» не мог случайно подменить payload.
function pyHook(args, threshold) {
  const env = { ...process.env, HOME: FAKE_HOME };
  delete env.CLAUDE_READ_LINE_LIMIT;
  if (threshold) env.CLAUDE_READ_LINE_LIMIT = String(threshold);
  const input = JSON.stringify({ tool_name: "Read", cwd: WORK, tool_input: { file_path: args.filePath, offset: args.offset, limit: args.limit, pages: args.pages } });
  const r = spawnSync("python3", [PY_HOOK], { input, env, encoding: "utf8", cwd: ROOT });
  assert.equal(r.status, 0, r.stderr);
  if (!r.stdout.trim()) return { denied: false };
  return { denied: true, message: JSON.parse(r.stdout).hookSpecificOutput.permissionDecisionReason };
}
const compared = { pairs: 0, denies: 0, withOutline: 0 };
async function sameAsPython(args, threshold) {
  const js = await read(args, threshold ? { OPENCODE_READ_LINE_LIMIT: String(threshold) } : {});
  const py = pyHook(args, threshold);
  compared.pairs += 1;
  assert.equal(js.denied, py.denied, `решения расходятся: js=${js.denied ? "отказ" : "пропуск"}, py=${py.denied ? "отказ" : "пропуск"} для ${JSON.stringify(args)}`);
  if (js.denied) {
    compared.denies += 1;
    if (outlineOf(py.message) !== null) compared.withOutline += 1;
    assert.match(js.message, /порог \d+/, js.message.slice(0, 300));
    assert.equal(headOf(js.message), headOf(py.message), "числа в заголовке");
    assert.equal(outlineOf(js.message), outlineOf(py.message), "оглавление");
    assert.equal(js.message.endsWith(`\n\n${HINT}`), py.message.endsWith(`\n\n${HINT}`), "подсказка про оглавление");
  }
}

const matrixArgs = [
  {}, { limit: 350 }, { limit: 351 }, { offset: 1 }, { offset: 2 }, { offset: 650 }, { offset: 651 }, { offset: 0 }, { offset: -1 },
  { offset: "5" }, { offset: true }, { offset: 3.5 }, { offset: null }, { limit: "10" }, { limit: true }, { limit: 0 }, { limit: -1 },
  { limit: 1.5 }, { limit: null }, { pages: "1" }, { offset: 10, limit: 5 }, { offset: 2000, limit: 1 }, { offset: 100, limit: 5000 },
  { offset: 1000, limit: 350 }, { offset: 700, limit: 2000 }, { offset: 5, limit: "350" }, { offset: "5", limit: 350 },
];
const matrixFiles = {
  "0 строк": await put("m0.txt", ""),
  "350 строк": await put("m350.txt", plain(350)),
  "350 строк + хвост без \\n": await put("m350t.txt", plain(350) + "хвост"),
  "351 строка": await put("m351.txt", plain(351)),
  "1000 строк": big,
  "2500 строк": await put("m2500.txt", plain(2500)),
};
for (const [label, filePath] of Object.entries(matrixFiles)) {
  await t(`сверка с питоном: решения на файле «${label}» × ${matrixArgs.length} наборов параметров`, async () => {
    for (const args of matrixArgs) await sameAsPython({ filePath, ...args });
  });
}

const corpus = {
  "c.gd": ["class_name Player", "extends Node2D", "signal died", "signal health_changed(old, new)", "static func make() -> Player:", "\treturn Player.new()", "func _ready():", "\tpass", "    func indented():", "        pass", "class Inner:", "\tvar x = 1", "funcnot = 1", "func_two()", "signal", "class_name_x", "var signal_x"],
  "c.cs": ["using System;", "namespace Foo", "{", "    public class Player : Node", "    {", "        private int _hp = 5;", "        public int Hp { get; set; }", "        public void Run()", "        {", "        }", "        public void Declared();", "        internal sealed partial class Helper", "        static readonly int Max = 3;", "        public static async Task<int> Load(string path)", "        protected override void _Ready()", "        public Атака Ударить()", "        public record Point(int X, int Y);", "        public interface IThing", "        enum Mode { A, B }", "        private Dictionary<string, List<int>> Map()", "        public int Value = 3;", "        public event Action Fired;", "        [Export] public int Speed { get; set; }", "        new struct Local", "        public Foo()", "        file class Hidden", "        public Тип Метод2 ()", "    }", "}"],
  "c.py": ["import os", "def top():", "    pass", "async def agen():", "    pass", "class A:", "    def method(self):", "        def inner(): pass", "\tdef tabbed(self):", "@decorator", "def decorated(x): return x", "define = 1", "default = 2", "class", "def", 'x = "def not_a_symbol():"', "    # def commented", "classy = 1", "def\tafter_tab():"],
  "c.ts": ["import x from 'y';", "export const a = 1;", "export default function main() {}", "export { b };", "export * from 'z';", "export{ c };", "exports.d = 4;", "export", "function plain() {}", "async function afn() {}", "function* gen() {}", "async function* agen() {}", "abstract class Base {}", "class Derived extends Base {}", "describe('suite', () => {", "  it('works', () => {});", "  it.only('only', () => {});", "  test.skip('skipped', () => {});", "  test('t', () => {});", "  testing('no', 1);", "  it ('space before paren', () => {});", "});", "const f = function () {};", "    export const indented = 1;", "functional();", "class", "function"],
  "d.md": ["# T1", "## T2 ##", "### ", "####", "#x", " # one space", "   # three", "    # four", "```js", "# in js", "```", "# after", "~~~~", "~~~", "# still hidden", "~~~~", "## end", "```", "# never closed"],
};
for (const ext of ["tsx", "jsx", "mjs", "cjs", "js"]) corpus[`c.${ext}`] = corpus["c.ts"];
await t("сверка с питоном: порог в переменной окружения не целое из цифр (abc, пробелы, Infinity, 1e3, 0x10) → оба берут 350", async () => {
  for (const value of ["abc", " ", "Infinity", "1e3", "0x10"]) {
    for (const filePath of [await put("small.txt", plain(100)), big, matrixFiles["351 строка"]]) await sameAsPython({ filePath }, value);
  }
});
await t("сверка с питоном: целый порог с пробелами по краям и нулевой порог — оба берут его", async () => {
  for (const value of [" 100 ", "0", " 400 ", "\u00a0400\u00a0", "+100", "1_000", "-5", "\u0661\u0660\u0660", "\ufeff100", "\u0085100"]) {
    for (const filePath of [await put("small.txt", plain(100)), big, matrixFiles["351 строка"]]) await sameAsPython({ filePath }, value);
  }
});
await t("сверка с питоном: вне рабочего каталога (сосед, префикс имени, «..», симлинки через границу) и внутри — решения и оглавления совпадают", async () => {
  const links = [join(WORK, "scope", "link-out.md"), join(WORK, "scope", "dir-out", "doc.md"), join(OUTSIDE, "link-in.md")];
  for (const filePath of [...Object.values(outsideDocs), ...links, insideDoc]) await sameAsPython({ filePath });
  await sameAsPython({ filePath: insideDoc.toUpperCase() }); // другой регистр: на macOS внутри у обоих, иначе файла нет у обоих
  // подсказка: закрытые пути и расширение без оглавления вне каталога — у обоих без подсказки
  for (const rel of [".env.py", "secrets/keys.py", "Secrets/keys.py", ".ENV.py", "data.txt"]) await sameAsPython({ filePath: await put(rel, docBody, OUTSIDE) });
});
await t("сверка с питоном: оглавления .gd .cs .py .ts .tsx .jsx .mjs .cjs .js .md (порог 3)", async () => {
  for (const [name, lines] of Object.entries(corpus)) {
    await sameAsPython({ filePath: await put(`corpus/${name}`, lines.join("\n") + "\n") }, 3);
  }
});
await t("сверка с питоном: CRLF, BOM, нет \\n в конце, пустые строки, одинокий \\r", async () => {
  const variants = {
    "crlf.py": "def a():\r\n    pass\r\nclass B:\r\n    x = 1\r\n",
    "bom.py": "\uFEFFdef first():\n    pass\nclass Second:\n    pass\n",
    "bom.md": "\uFEFF# Title\n\ntext\n## Two\n",
    "crlf.md": "# Title\r\n```\r\n# hidden\r\n```\r\n## Two\r\n",
    "notail.cs": "public class A\n{\n    public void B()\n    public void Run()",
    "blank.js": "\n\n\nexport const a = 1;\n\n\nfunction b() {}\n",
    "cr.py": "def a():\rdef b():\nclass C:\n    pass\n",
    "empty.py": "",
    "bad-utf8.py": Buffer.concat([Buffer.from("def a():  # "), Buffer.from([0xff, 0xfe]), Buffer.from("\nclass B:\n    pass\n")]),
    "blob.py": Buffer.concat([Buffer.from("def ok():\n"), ...Array.from({ length: 400 }, () => Buffer.from([0xff, 0xfe, 0x00, 0x01, 0x0a]))]),
    "huge.md": Buffer.concat([Buffer.from("# "), Buffer.from("x".repeat(5_000_000)), Buffer.from("\n"), Buffer.from("filler\n".repeat(400))]),
    "wide.cs": "public class " + "Я".repeat(130) + "\n" + "public void " + "x".repeat(110) + "😀😀😀()\npublic void Ok()\n",
  };
  for (const [name, content] of Object.entries(variants)) {
    await sameAsPython({ filePath: await put(`variants/${name}`, content) }, 2);
  }
});
await t("оглавление: многочанковый файл (≈4 МБ, юникод на границах чанков) — номера строк точные и как у питона", async () => {
  const body = nl(100000, (i) => (i % 2000 === 0 ? `def f${i / 2000}():` : `х = ${i}  # привет 😀 мир`));
  const filePath = await put("multi.py", body);
  const message = await expectDeny({ filePath });
  assert.equal(outlineOf(message), Array.from({ length: 50 }, (_, k) => `L${(k + 1) * 2000}: def f${k + 1}():`).join("\n"));
  await sameAsPython({ filePath });
});
await t("сверка с питоном: 100 символов (хвост «ещё K»), emoji на границе среза, закрытые пути", async () => {
  await sameAsPython({ filePath: await put("corpus/many.js", nl(100, (i) => `export const v${i} = ${i};`)) }, 3);
  await sameAsPython({ filePath: await put("corpus/emoji.py", nl(10, (i) => `def ${"x".repeat(100 + i)}${"😀".repeat(30)}():`)) }, 3);
  for (const path of [...Object.values(protectedPaths), join(WORK, "link.py"), join(WORK, "pubdir", "real.py"), join(WORK, "secrets.py"), join(WORK, ".envrc.py"), join(WORK, "linkarea", "secrets", "ok.py"), join(WORK, ".env.alias.py")]) {
    await sameAsPython({ filePath: path });
  }
  await sameAsPython({ filePath: await put(".env/lib/dir_component.py", secretBody) });
});

// ---------- 10. скорость и память ----------
async function timed(label, filePath, limitMs) {
  await t(`скорость: ${label} < ${limitMs} мс, отказ сохраняется`, async () => {
    const started = performance.now();
    const message = await expectDeny({ filePath });
    const elapsed = performance.now() - started;
    assert.ok(elapsed < limitMs, `${Math.round(elapsed)} мс`);
    console.log(`     ${label}: ${Math.round(elapsed)} мс, оглавление ${outlineOf(message) === null ? "нет" : "есть"}`);
  });
}
const normal400 = (ext) => nl(400, (i) => (ext === "md" ? `text ${i}` : `x = ${i}`));
await timed("600 000 строк export (≈20 МБ) .js", await put("perf/many.js", nl(600000, (i) => `export const value${i} = ${i};`)), 10000);
await timed("строка 4 МБ «public a a a …» в .cs", await put("perf/long1.cs", normal400("cs") + "public " + "a ".repeat(2_000_000) + "\n"), 10000);
await timed("строка из 3 млн пробелов и x в .js", await put("perf/long2.js", normal400("js") + " ".repeat(3_000_000) + "x\n"), 10000);
await timed("строка «public a» + 1 млн «;» в .cs", await put("perf/long3.cs", normal400("cs") + "public a" + ";".repeat(1_000_000) + "\n"), 10000);
await timed("строка «#» + 2 млн пробелов в .md", await put("perf/long4.md", normal400("md") + "#" + " ".repeat(2_000_000) + "\n"), 10000);
await timed("одна строка 20 МБ без \\n и 400 строк до неё в .py", await put("perf/long5.py", normal400("py") + "def " + "z".repeat(20_000_000)), 10000);

console.log(`\nсверка с питоном: ${compared.pairs} пар, отказов ${compared.denies}, из них с оглавлением ${compared.withOutline}`);

// ---------- 12. гард перезаписи (порт ~/.claude/hooks/curated-write-guard.py) ----------
// Вызов tool.execute.before для любого инструмента: { denied, message }.
async function call(tool, args, env = {}) {
  const saved = {};
  for (const [key, value] of Object.entries(env)) {
    saved[key] = process.env[key];
    process.env[key] = value;
  }
  try {
    await before({ tool }, { args });
    return { denied: false };
  } catch (err) {
    return { denied: true, message: err instanceof Error ? err.message : String(err) };
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
}

const shellQuote = (text) => (/^[\w@%+=:,./-]+$/.test(text) ? text : `'${text.replaceAll("'", `'"'"'`)}'`); // как shlex.quote

const CURATED_PY_HOOK = join(REAL_HOME, ".claude", "hooks", "curated-write-guard.py");
const CURATED_LOG = join(FAKE_HOME, ".claude", "logs", "curated-write-guard-opencode.jsonl");
const CURATED_MARKER_DIR = join(FAKE_HOME, ".claude", "state", "curated-write-allow");
const curatedMarker = async (path) => join(CURATED_MARKER_DIR, createHash("sha256").update(await realpath(path)).digest("hex"));
const curatedAllowCli = (path) => {
  const r = spawnSync("python3", [CURATED_PY_HOOK, "--allow", path], { env: { ...process.env, HOME: FAKE_HOME }, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
};
const CURATED_PY_LOG = join(FAKE_HOME, ".claude", "logs", "curated-write-guard.jsonl");
const curatedLogDecisions = (log) => {
  try {
    return readFileSync(log, "utf8").split("\n").filter(Boolean).map((line) => JSON.parse(line).decision);
  } catch {
    return [];
  }
};
// Оба хука при внутренней ошибке молча пропускают запись (fail-open) и пишут allow-on-error. Без этой проверки сбой читался бы
// как верное «allow». Смотрим только записи, добавленные за время вызова: другие строки таблицы чистят лог или пишут туда сами.
function crashGuard(log, who) {
  const seen = curatedLogDecisions(log).length;
  return (decision) => {
    if (curatedLogDecisions(log).slice(seen).includes("allow-on-error")) throw new Error(`${who}: внутренняя ошибка хука, решение «${decision}» ничего не доказывает`);
    return decision;
  };
}
function curatedPyDecision(path, content) {
  const verdict = crashGuard(CURATED_PY_LOG, "питоновский хук");
  const payload = { tool_name: "Write", tool_input: { file_path: path, content } };
  const r = spawnSync("python3", [CURATED_PY_HOOK], { input: JSON.stringify(payload), env: { ...process.env, HOME: FAKE_HOME }, encoding: "utf8", cwd: ROOT });
  assert.equal(r.status, 0, r.stderr);
  if (!r.stdout) return verdict("allow");
  assert.equal(JSON.parse(r.stdout).hookSpecificOutput.permissionDecision, "deny");
  return verdict("deny");
}
async function curatedJsDecision(path, content) {
  const verdict = crashGuard(CURATED_LOG, "плагин");
  const { denied } = await call("write", { filePath: path, content });
  return verdict(denied ? "deny" : "allow");
}

const markerNames = () => {
  try {
    return readdirSync(CURATED_MARKER_DIR);
  } catch {
    return [];
  }
};
// Маркер выдаёт питоновский --allow, плагин должен найти и забрать именно его: совпадение ключей видно только так.
// Каталог маркеров сравниваем до и после: digest от realpath рантайма дал бы ключ «на диске», а не питоновский.
async function expectPythonMarkerWorksInPlugin(path) {
  const known = markerNames();
  curatedAllowCli(path);
  const issued = markerNames().filter((name) => !known.includes(name));
  assert.equal(issued.length, 1, `--allow не создал нового маркера для ${path}`);
  const seen = curatedLogDecisions(CURATED_LOG).length;
  assert.equal(await curatedJsDecision(path, plain(1)), "allow", `плагин не принял маркер для ${path}`);
  assert.ok(!markerNames().includes(issued[0]), `маркер ${issued[0]} остался: плагин считает ключ иначе, чем питон`);
  assert.deepEqual(curatedLogDecisions(CURATED_LOG).slice(seen), ["allow-marker"]);
}
// Каталог dd/deep/x, ссылка dd/lnk на него и файл dd/deep/TASKS.md; dd/TASKS.md нет. Путь lnk/../TASKS.md физически ведёт
// в deep/TASKS.md, а лексически — в несуществующий dd/TASKS.md. Строка собрана без join(): он схлопнул бы «..».
async function lnkDotDotPath(name) {
  await put(`curated/${name}/deep/TASKS.md`, plain(20));
  await mkdir(join(WORK, "curated", name, "deep", "x"), { recursive: true });
  await symlink(join(WORK, "curated", name, "deep", "x"), join(WORK, "curated", name, "lnk"));
  return `${WORK}/curated/${name}/lnk/../TASKS.md`;
}

await t("гард перезаписи: таблица случаев — решение плагина совпадает с ожидаемым и с питоновским хуком", async () => {
  const cases = [
    ["curated/a/TASKS.md", 20, 5, "deny"],
    ["curated/b/TASKS.md", 20, 8, "allow"],
    ["curated/c/TASKS.md", 20, 7, "deny"],
    ["curated/d/TASKS.md", 9, 0, "allow"],
    ["curated/e/notes.md", 20, 1, "allow"],
    ["curated/f/memory/x.md", 20, 1, "deny"],
    ["curated/g/memory_old/x.md", 20, 1, "allow"],
    ["curated/h/memory/sub/x.md", 20, 1, "allow"],
    ["curated/i/memory/x.txt", 20, 1, "allow"],
    ["curated/j/tasks.md", 20, 1, "deny"],
    ["curated/k/Claude.MD", 20, 1, "deny"],
    ["curated/l/AGENTS.md", 20, 0, "deny"],
    ["curated/m/DECISIONS.md", 10, 3, "deny"],
  ];
  const problems = [];
  for (const [rel, oldN, newN, expected] of cases) {
    const path = await put(rel, plain(oldN));
    const content = newN === 0 ? "" : plain(newN); // plain(0) — одна пустая строка, не ноль строк
    const js = await curatedJsDecision(path, content);
    const py = curatedPyDecision(path, content);
    if (js !== py || js !== expected) problems.push(`${rel} ${oldN}->${newN}: js=${js}, py=${py}, ожидалось ${expected}`);
  }
  for (const [path, content] of [[join(WORK, "curated/new/TASKS.md"), "x\n"]]) {
    const js = await curatedJsDecision(path, content);
    const py = curatedPyDecision(path, content);
    if (js !== "allow" || py !== "allow") problems.push(`новый файл: js=${js}, py=${py}`);
  }
  assert.deepEqual(problems, []);
});

await t("гард перезаписи: относительный путь берётся от directory плагина, а не от cwd процесса; без directory — от cwd", async () => {
  await put("TASKS.md", plain(20)); // в directory плагина (WORK)
  const rel = (await lnkDotDotPath("relative")).slice(WORK.length + 1); // curated/relative/lnk/../TASKS.md: «..» физический, строка без join()
  const elsewhere = join(ROOT, "cwd-elsewhere"); // свежий каталог: TASKS.md в нём нет
  await mkdir(elsewhere, { recursive: true });
  const withoutDirectory = (await ClaudeHooks({}))["tool.execute.before"];
  const writeDenied = (hook) => hook({ tool: "write" }, { args: { filePath: "TASKS.md", content: plain(1) } }).then(() => false, () => true);
  const saved = process.cwd();
  process.chdir(elsewhere);
  try {
    assert.equal(await curatedJsDecision("TASKS.md", plain(1)), "deny", "TASKS.md из directory плагина");
    assert.equal(await curatedJsDecision(rel, plain(1)), "deny", "физический «..» в относительном пути");
    assert.equal(await writeDenied(withoutDirectory), false, "без directory путь идёт от cwd, где файла нет");
    process.chdir(WORK);
    assert.equal(await writeDenied(withoutDirectory), true, "без directory путь идёт от cwd, где файл есть");
  } finally {
    process.chdir(saved);
    await rm(join(WORK, "TASKS.md"), { force: true });
  }
});

await t("гард перезаписи: помощники решений падают на внутренней ошибке хука, а не читают её как allow", async () => {
  const dir = join(WORK, "curated/crash/TASKS.md"); // каталог с именем куратируемого файла: чтение даёт EISDIR у обоих хуков
  await mkdir(dir, { recursive: true });
  await assert.rejects(curatedJsDecision(dir, plain(1)), /внутренняя ошибка/);
  assert.throws(() => curatedPyDecision(dir, plain(1)), /внутренняя ошибка/);
});

await t("гард перезаписи: разные разделители строк считаются как в питоне", async () => {
  const path = await put("curated/sep/TASKS.md", "a\r\nb\rc\u2028d\x0be\x0cf\x85g\x1ch\x1di\x1ej\n");
  for (const content of ["x\ny\n", "x\r\ny\rz\n", "x\u2028y\u2028z\u2028w\n", "1\n2\n3\n4"]) {
    assert.equal(await curatedJsDecision(path, content), curatedPyDecision(path, content), JSON.stringify(content));
  }
});

await t("гард перезаписи: отказ называет команду --allow и просит сначала спросить пользователя", async () => {
  const path = await put("curated/msg/TASKS.md", plain(20));
  const { denied, message } = await call("write", { filePath: path, content: plain(2) });
  assert.ok(denied);
  assert.ok(message.includes("curated-write-guard.py --allow") && message.includes("спроси пользователя"), message);
});

await t("гард перезаписи: маркер разрешает одну запись, вторая — отказ; маркер другого пути не помогает", async () => {
  const path = await put("curated/marker/TASKS.md", plain(20));
  const other = await put("curated/marker-other/TASKS.md", plain(20));
  curatedAllowCli(other);
  assert.equal(await curatedJsDecision(path, plain(1)), "deny");
  curatedAllowCli(path);
  assert.equal(await curatedJsDecision(path, plain(1)), "allow");
  await assert.rejects(access(await curatedMarker(path)));
  assert.equal(await curatedJsDecision(path, plain(1)), "deny");
  await access(await curatedMarker(other)); // чужой маркер цел
});

await t("гард перезаписи: маркер питоновского --allow через симлинк работает в плагине; просроченный не работает", async () => {
  const path = await put("curated/exp/TASKS.md", plain(20));
  await symlink(path, join(WORK, "curated/exp/link.md"));
  curatedAllowCli(join(WORK, "curated/exp/link.md"));
  assert.equal(await curatedJsDecision(path, plain(1)), "allow");
  curatedAllowCli(path);
  const old = new Date(Date.now() - 16 * 60 * 1000);
  await utimes(await curatedMarker(path), old, old);
  assert.equal(await curatedJsDecision(path, plain(1)), "deny");
  await assert.rejects(access(await curatedMarker(path)));
});

await t("гард перезаписи: маркер, выданный питоном для пути с другим регистром или нормализацией, работает в плагине", async () => {
  await put("curated/case/TASKS.md", plain(20));
  await expectPythonMarkerWorksInPlugin(join(WORK, "curated/case/tasks.md")); // на APFS это тот же файл

  await put(join("curated", "\u0438\u0306", "TASKS.md"), plain(20)); // каталог в NFD
  await expectPythonMarkerWorksInPlugin(join(WORK, "curated", "\u0439", "TASKS.md")); // путь в NFC
});

await t("гард перезаписи: .. после симлинка раскрывается по цели ссылки; плагин и питон решают по одному и тому же файлу, маркер питона работает", async () => {
  const typed = await lnkDotDotPath("dddeny");
  assert.equal(curatedPyDecision(typed, plain(1)), "deny");
  assert.equal(await curatedJsDecision(typed, plain(1)), "deny");
  await expectPythonMarkerWorksInPlugin(typed);
});

await t("гард перезаписи: нечитаемый каталог маркеров — маркера нет, отказ у плагина и у питона", async () => {
  const path = await put("curated/dir000/TASKS.md", plain(20));
  curatedAllowCli(path);
  await chmod(CURATED_MARKER_DIR, 0);
  try {
    assert.equal(await curatedJsDecision(path, plain(1)), "deny");
    assert.equal(curatedPyDecision(path, plain(1)), "deny");
  } finally {
    await chmod(CURATED_MARKER_DIR, 0o700);
  }
});

await t("гард перезаписи: путь с пробелом в тексте отказа взят в кавычки, как в питоне", async () => {
  const path = await put("curated/my dir/TASKS.md", plain(20));
  const { message } = await call("write", { filePath: path, content: plain(1) });
  assert.ok(message.includes(`--allow ${shellQuote(path)}`), message);
});

await t("гард перезаписи: OPENCODE_WRITE_GUARD=0 пропускает; другое значение не отключает", async () => {
  const path = await put("curated/kill/TASKS.md", plain(20));
  const args = { filePath: path, content: plain(1) };
  assert.equal((await call("write", args, { OPENCODE_WRITE_GUARD: "0" })).denied, false);
  assert.equal((await call("write", args, { OPENCODE_WRITE_GUARD: "1" })).denied, true);
});

await t("гард перезаписи: edit и чужой write без content проходят; в логе нет содержимого", async () => {
  const path = await put("curated/log/TASKS.md", plain(20));
  assert.equal((await call("edit", { filePath: path, oldString: "line 1\n", newString: "" })).denied, false);
  assert.equal((await call("write", { filePath: path })).denied, false);
  await rm(CURATED_LOG, { force: true });
  assert.equal((await call("write", { filePath: path, content: `${plain(2)}SENTINEL-CONTENT-9f3a` })).denied, true);
  const text = await readFile(CURATED_LOG, "utf8");
  const entry = JSON.parse(text.trim().split("\n").at(-1));
  assert.deepEqual([entry.decision, entry.old_lines, entry.new_lines, entry.marker_used], ["deny", 20, 3, false]);
  assert.ok(!text.includes("SENTINEL-CONTENT-9f3a"), text);
});

await t("гард перезаписи: внутренняя ошибка — пропуск (fail-open), в лог только тип", async () => {
  await rm(CURATED_LOG, { force: true });
  let reads = 0; // первое чтение filePath — у гарда конфигов; ошибка нужна внутри гарда перезаписи
  const boom = { get filePath() { if (reads++) throw new TypeError("SECRET-MARKER-xyz"); return "x.txt"; }, content: "x" };
  assert.equal((await call("write", boom)).denied, false);
  const text = await readFile(CURATED_LOG, "utf8");
  const entry = JSON.parse(text.trim());
  assert.deepEqual([entry.decision, entry.reason], ["allow-on-error", "TypeError"]);
  assert.ok(!text.includes("SECRET-MARKER-xyz"), text);
});

// ---------- 12a. posixRealpath: строка до символа как у os.path.realpath питона ----------
// Ключ маркера — sha256 от разрешённого пути, поэтому порт обязан давать питоновскую строку на любом рантайме. Нативный
// realpath так не умеет: на Bun он отдаёт регистр и нормализацию «с диска», на Node схлопывает «..» до обхода ссылок.
// Эталон — сам питон, ожидаемые значения не пересчитываются. Петли ссылок описаны поведением CPython 3.9-3.11 (python3 в PATH).
function pyRealpaths(paths) {
  const program = "import json,os,sys;print(json.dumps([os.path.realpath(p) for p in json.load(sys.stdin)]))";
  const r = spawnSync("python3", ["-c", program], { input: JSON.stringify(paths), encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}
// Не-ASCII экранируется: NFC и NFD выглядят одинаково, а различаются кодами.
const showPath = (text) => JSON.stringify(text).replace(/[^\x20-\x7e]/g, (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, "0")}`);
async function realpathMismatches(rows) {
  const expected = pyRealpaths(rows.map(([, path]) => path));
  const problems = [];
  for (const [i, [label, path]] of rows.entries()) {
    const got = await posixRealpath(path).catch((err) => `бросил ${err.code ?? err.name}`);
    if (got !== expected[i]) problems.push(`${label}: порт=${showPath(got)}, питон=${showPath(expected[i])}`);
  }
  return { problems, expected };
}

const RP = join(WORK, "rp");
await put("rp/dir/TASKS.md", plain(3));
await mkdir(join(RP, "dir", "sub"), { recursive: true });
await mkdir(join(RP, "deep", "x"), { recursive: true });
await put("rp/deep/TASKS.md", plain(3));
await put("rp/\u0438\u0306/TASKS.md", plain(3)); // каталог в NFD
for (const [name, target] of [["abslnk", join(RP, "deep", "x")], ["rellnk", "deep/x"], ["uplnk", "../rp/dir"], ["chain1", "chain2"], ["chain2", "dir"], ["self", "self"], ["loopsub", "loopsub/sub"], ["loopa", "loopb"], ["loopb", "loopa"], ["dangling", "nowhere/deeper"]]) {
  await symlink(target, join(RP, name));
}

await t("posixRealpath: абсолютные пути дают строку питоновского os.path.realpath", async () => {
  const rows = [
    ["регистр", `${RP}/dir/tasks.md`],
    ["NFC-путь к NFD-каталогу", `${RP}/\u0439/TASKS.md`],
    [".. после абсолютного симлинка", `${RP}/abslnk/../TASKS.md`],
    [".. после относительного симлинка", `${RP}/rellnk/../TASKS.md`],
    [".. после цепочки симлинков", `${RP}/chain1/../x`],
    ["симлинк с .. в цели", `${RP}/uplnk/TASKS.md`],
    ["цепочка симлинков", `${RP}/chain1/TASKS.md`],
    ["тот же симлинк дважды", `${RP}/chain1/../chain1/TASKS.md`],
    ["абсолютный симлинк, хвост", `${RP}/abslnk/y/z`],
    ["относительный симлинк, хвост", `${RP}/rellnk/y/z`],
    ["несуществующий хвост с . и ..", `${RP}/nothere/a/../b/./c`],
    ["хвост после висячего симлинка", `${RP}/dangling/tail/../z`],
    ["файл как каталог", `${RP}/dir/TASKS.md/x/..`],
    ["хвостовой слеш у каталога", `${RP}/dir/`],
    ["хвостовой слеш у файла", `${RP}/dir/TASKS.md/`],
    ["двойные слеши", `${WORK}//rp///dir//TASKS.md`],
    ["ведущие //", `/${RP}/dir/TASKS.md`],
    ["ведущие ///", `//${RP}/dir`],
    ["точки", `${RP}/./dir/./TASKS.md`],
    ["точка перед ..", `${RP}/dir/./../x`],
    ["два .. подряд", `${RP}/dir/sub/../../x`],
    ["два .. подряд в несуществующем хвосте", `${RP}/nothere/a/b/../../c`],
    ["петля на себя", `${RP}/self`],
    ["петля на себя, хвост", `${RP}/self/x/y`],
    ["петля на себя, затем //", `${RP}/self//a`],
    ["петля на себя, затем ///", `${RP}/self///a`],
    ["петля с остатком в цели ссылки", `${RP}/loopsub`],
    ["петля из двух ссылок", `${RP}/loopa`],
    ["петля из двух ссылок, хвост", `${RP}/loopa/x`],
    ["петля, затем ..", `${RP}/loopa/../dir`],
    ["корень", "/"],
    [".. выше корня", "/../.."],
    ["корень с точкой", "/."],
    ["только //", "//"],
    ["системный симлинк /var, затем ..", "/var/.."],
    ["системный симлинк /tmp", "/tmp/x/../y"],
  ];
  const { problems, expected } = await realpathMismatches(rows);
  assert.deepEqual(problems, []);
  // Сам эталон: набранный регистр и NFC остаются как набраны, «..» после ссылки идёт от цели ссылки.
  assert.equal(expected[0], `${RP}/dir/tasks.md`);
  assert.equal(expected[1], `${RP}/\u0439/TASKS.md`);
  assert.equal(expected[2], join(RP, "deep", "TASKS.md"));
});

await t("posixRealpath: относительные пути берутся от cwd и дают строку питона", async () => {
  const saved = process.cwd();
  process.chdir(WORK); // питон наследует cwd процесса
  try {
    const { problems } = await realpathMismatches([
      ["вложенный путь", "rp/dir/tasks.md"],
      ["с ./ и .. после симлинка", "./rp/abslnk/../TASKS.md"],
      ["через родителя cwd", `../${basename(WORK)}/rp/dir`],
      ["относительный симлинк с ..", "rp/uplnk"],
      ["петля, хвост", "rp/self/x"],
      ["точка", "."],
      ["родитель", ".."],
      ["два родителя", "../.."],
      ["несуществующий хвост", "nothere/a/../b"],
    ]);
    assert.deepEqual(problems, []);
  } finally {
    process.chdir(saved);
  }
});

// ---------- итог ----------
console.log(`\n${passed} прошло, ${failed.length} провалено`);
if (failed.length) {
  console.log(`Провалы:\n - ${failed.join("\n - ")}`);
  process.exit(1);
}
