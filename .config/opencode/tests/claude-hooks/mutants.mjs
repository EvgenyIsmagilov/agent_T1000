#!/usr/bin/env node
// Прогон run.mjs на мутантах плагина: каждая правка должна ронять хотя бы один тест, иначе мутант «выжил».
// Запуск: node ~/.config/opencode/tests/claude-hooks/mutants.mjs
// Копии плагина лежат в временном корне (см. root.mjs), в конце он удаляется, исходный плагин не трогается.
import { spawnSync } from "node:child_process";
import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { makeRoot } from "./root.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const CONFIG = join(HERE, "..", "..");
const SRC = join(CONFIG, "plugins", "claude-hooks.js");
const LIB_DIR = join(CONFIG, "lib");
let OUT;
try {
  OUT = await makeRoot();
} catch (error) {
  console.error(error.message);
  process.exit(2);
}

const mutants = [
  ["protected-off", String.raw`return name === fileName || name.startsWith(fileNamePrefix) || path.split(sep).some((part) => part.toLowerCase() === dirName);`, "return false;"],
  ["no-realpath", "isProtectedPath(filePath) || isProtectedPath(real)", "isProtectedPath(filePath)"],
  ["case-sensitive-name", "const name = basename(path).toLowerCase();", "const name = basename(path);"],
  ["case-sensitive-dir", "part.toLowerCase() === dirName", "part === dirName"],
  ["offset-0-based", "Number.isInteger(offset) && offset > 0 ? offset : 1", "Number.isInteger(offset) && offset >= 0 ? offset + 1 : 1"],
  ["offset-string-ok", "Number.isInteger(offset) && offset > 0 ? offset : 1", "Number(offset) > 0 ? Number(offset) : 1"],
  ["limit-float-ok", "Number.isInteger(limit) && limit > 0 ? limit : READ_DEFAULT_LINES", 'typeof limit === "number" && limit > 0 ? limit : READ_DEFAULT_LINES'],
  ["limit-default-1000", "const READ_DEFAULT_LINES = 2000;", "const READ_DEFAULT_LINES = 1000;"],
  ["pages-skips-again", "if (readSize(args, lines) <= threshold) return;", "if (args.pages !== undefined || readSize(args, lines) <= threshold) return;"],
  ["cap-61", "const OUTLINE_MAX_ENTRIES = 60;", "const OUTLINE_MAX_ENTRIES = 61;"],
  ["tail-wording", "символов не показано", "символа не показано"],
  ["no-bom-strip", String.raw`raw.replace(/^\uFEFF/, "")`, "raw"],
  ["clip-by-units", 'Array.from(text.slice(0, width * 2)).slice(0, width).join("")', "text.slice(0, width)"],
  ["no-fences", 'if (ext === ".md") {', "if (false) {"],
  ["fence-ignores-char", "marker[1][0] === fence[0] && ", ""],
  ["fence-ignores-length", "marker[1].length >= fence.length && ", ""],
  ["fence-ignores-text", " && !marker[2].trim();", ";"],
  ["py-no-async", String.raw`(?:async\s+def|def|class)\s/]`, String.raw`(?:def|class)\s/]`],
  ["lines-without-newline", "for (const part of parts) yield `${part}\\n`;", "for (const part of parts) yield part;"],
  ["fail-closed", '} catch (err) {\n    await logEvent(READ_LOG, { file_path: filePath, decision: "allow-on-error"', '} catch (err) {\n    throw err;\n    await logEvent(READ_LOG, { file_path: filePath, decision: "allow-on-error"'],
  ["outline-in-log", 'decision: "deny", reason });\n    const outline = await buildOutline(filePath, directory);\n    if (outline) return', 'decision: "deny", reason: reason + "\\nL1: x" });\n    const outline = await buildOutline(filePath, directory);\n    if (outline) return'],
  ["outline-before-log", 'await logEvent(READ_LOG, { file_path: filePath, lines, threshold, decision: "deny", reason });\n    const outline = await buildOutline(filePath, directory);', 'const outline = await buildOutline(filePath, directory);\n    await logEvent(READ_LOG, { file_path: filePath, lines, threshold, decision: "deny", reason: outline ? reason + outline : reason });'],
  ["skip-ext-pdf-removed", '".pdf", ', ""],
  // порог: строгий разбор OPENCODE_READ_LINE_LIMIT (LOW 1 ревью)
  ["threshold-number-coercion", String.raw`return /^\s*\d+\s*$/.test(raw ?? "") ? Number(raw) : DEFAULT_LINE_LIMIT;`, "const value = Number(raw || DEFAULT_LINE_LIMIT); return Number.isNaN(value) ? DEFAULT_LINE_LIMIT : value;"],
  ["threshold-no-whitespace", String.raw`/^\s*\d+\s*$/.test(raw ?? "")`, String.raw`/^\d+$/.test(raw ?? "")`],
  ["threshold-prefix-digits", String.raw`/^\s*\d+\s*$/.test(raw ?? "")`, String.raw`/^\s*\d+/.test(raw ?? "")`],
  ["threshold-empty-is-zero", String.raw`/^\s*\d+\s*$/.test(raw ?? "")`, String.raw`/^\s*\d*\s*$/.test(raw ?? "")`],
  ["agent-names-claude-code", "subagentType=explore или general).", "subagentType=Explore или general-purpose)."],
  ["chunk-joint-lost", "parts[0] = rest + parts[0];", "parts[0] = parts[0];"],
  ["unterminated-tail-lost", "if (rest) yield rest;", ""],
  ["realpath-only", "isProtectedPath(filePath) || isProtectedPath(real)", "isProtectedPath(real)"],
  // оглавление только внутри рабочего каталога (LOW 2 ревью)
  ["outline-anywhere", 'if (!directory || !isInside(real, await realpath(directory))) return "";', "if (false) return \"\";"],
  ["outline-string-prefix", "a === b || a.startsWith(b.endsWith(sep) ? b : b + sep)", "a.startsWith(b)"],
  ["outline-root-prefix", "b.endsWith(sep) ? b : b + sep", "b + sep"],
  ["outline-raw-path", "isInside(real, await realpath(directory))", "isInside(filePath, await realpath(directory))"],
  ["outline-lexical-file", "isInside(real, await realpath(directory))", "isInside(resolve(filePath), await realpath(directory))"],
  ["outline-lexical-too", "!isInside(real, await realpath(directory))", "!isInside(real, await realpath(directory)) || !isInside(resolve(filePath), await realpath(directory))"],
  ["outline-directory-unresolved", "isInside(real, await realpath(directory))", "isInside(real, resolve(directory))"],
  ["outline-no-directory-allows", 'if (!directory || !isInside(real, await realpath(directory))) return "";', 'if (directory && !isInside(real, await realpath(directory))) return "";'],
  ["outline-unresolvable-directory-allows", "isInside(real, await realpath(directory))", "isInside(real, await realpath(directory).catch(() => real))"],
  // подсказка про отсутствие оглавления
  ["hint-for-closed-path", '[filePath, real].some(isProtectedPath)', "false"],
  ["hint-inside-too", "return isInside(real, session) ? \"\" : OUTSIDE_HINT;", "return OUTSIDE_HINT;"],
  ["hint-for-any-extension", "if (!SYMBOL_PATTERNS.has(extname(filePath).toLowerCase())) return \"\";", ""],
  ["hint-wording", "файл вне рабочей папки сессии.", "файл вне рабочего каталога."],
  ["outline-failure-breaks-denial", 'return ""; // оглавление — приложение к отказу, его сбой отказ не отменяет', 'throw new Error("outline");'],
  // ключ маркера и чтение файла в гарде перезаписи
  ["curated-lexical-path", "const resolved = await posixRealpath(target);", "const resolved = resolve(target);"],
  ["curated-native-realpath", "const resolved = await posixRealpath(target);", "const resolved = await realpath(target).catch(() => resolve(target));"],
];

const source = await readFile(SRC, "utf8");
let survived = 0;
try {
  await mkdir(join(OUT, "plugins"), { recursive: true });
  await mkdir(join(OUT, "lib"), { recursive: true });
  await cp(LIB_DIR, join(OUT, "lib"), { recursive: true });

  for (const [name, from, to] of mutants) {
    if (source.split(from).length !== 2) {
      console.log(`${name}: ПРОПУЩЕН — заменяемый фрагмент встречается ${source.split(from).length - 1} раз`);
      survived += 1;
      continue;
    }
    const plugin = join(OUT, "plugins", "claude-hooks.js");
    await writeFile(plugin, source.replace(from, () => to));
    const r = spawnSync(process.execPath, [join(HERE, "run.mjs")], { env: { ...process.env, PLUGIN_PATH: plugin }, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 });
    const failed = r.stdout.split("\n").filter((line) => line.startsWith("FAIL ")).map((line) => line.slice(5));
    if (failed.length === 0) survived += 1;
    console.log(`${failed.length === 0 ? "ВЫЖИЛ " : "убит  "} ${name}: упало ${failed.length}${failed[0] ? `, напр. «${failed[0].slice(0, 90)}»` : ""}`);
  }
} finally {
  await rm(OUT, { recursive: true, force: true });
}
console.log(`\nвыжило мутантов: ${survived} из ${mutants.length}`);
process.exit(survived ? 1 : 0);
