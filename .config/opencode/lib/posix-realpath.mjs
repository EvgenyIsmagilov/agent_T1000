// Порт posixpath.realpath (CPython 3.9-3.11, не strict) на чистом JS: ходит по компонентам через lstat и readlink.
// Нативный realpath рантайма не годится: на Bun он возвращает регистр и нормализацию «с диска», на Node схлопывает «..»
// до обхода симлинков. os.path.realpath питона держит набранные регистр и Unicode-форму, и хук куратора ключует маркер
// по sha256 этой строки, поэтому плагин OpenCode обязан давать ту же строку на обоих рантаймах.
// Держи в паре с питоном: tests/claude-hooks/run.mjs сверяет результаты с os.path.realpath на таблице путей.
// Живёт в lib/, а не в plugins/: OpenCode трактует экспорты файлов из plugins/ как плагины.
import { lstat, readlink } from "node:fs/promises";

const SEP = "/";

// Как posixpath.join для двух частей: абсолютная вторая часть заменяет первую.
const join = (a, b) => (b.startsWith(SEP) ? b : !a || a.endsWith(SEP) ? a + b : a + SEP + b);

// Как posixpath.split: [голова без хвостовых слешей, последний компонент].
function split(path) {
  const cut = path.lastIndexOf(SEP) + 1;
  const head = path.slice(0, cut);
  return [head && head !== SEP.repeat(head.length) ? head.replace(/\/+$/, "") : head, path.slice(cut)];
}

// Как posixpath.normpath. Не node:path.resolve: тот схлопывает ведущие «//» до «/», а питон оставляет ровно два слеша.
function normpath(path) {
  if (!path) return ".";
  const lead = path.startsWith("//") && !path.startsWith("///") ? "//" : path.startsWith(SEP) ? SEP : "";
  const parts = [];
  for (const part of path.split(SEP)) {
    if (!part || part === ".") continue;
    if (part !== ".." || (!lead && !parts.length) || parts.at(-1) === "..") parts.push(part);
    else if (parts.length) parts.pop();
  }
  return lead + parts.join(SEP) || ".";
}

// Любая ошибка lstat (нет файла, не каталог, нет доступа) — не ссылка: компонент остаётся как набран.
const isSymlink = (path) => lstat(path).then((info) => info.isSymbolicLink(), () => false);

async function joinRealpath(path, rest, seen) {
  if (rest.startsWith(SEP)) {
    rest = rest.slice(1);
    path = SEP;
  }
  while (rest) {
    const cut = rest.indexOf(SEP);
    const name = cut < 0 ? rest : rest.slice(0, cut);
    rest = cut < 0 ? "" : rest.slice(cut + 1);
    if (!name || name === ".") continue;
    if (name === "..") {
      if (path) {
        let last;
        [path, last] = split(path);
        if (last === "..") path = join(join(path, ".."), "..");
      } else {
        path = "..";
      }
      continue;
    }
    const next = join(path, name);
    if (!(await isSymlink(next))) {
      path = next;
      continue;
    }
    if (seen.has(next)) {
      const cached = seen.get(next);
      if (cached !== null) {
        path = cached;
        continue;
      }
      return [join(next, rest), false]; // ссылка ещё не раскрыта, значит петля: разобранная часть плюс остаток как есть
    }
    seen.set(next, null);
    let ok;
    [path, ok] = await joinRealpath(path, await readlink(next), seen); // ошибка readlink идёт наверх, как в питоне
    if (!ok) return [join(path, rest), false];
    seen.set(next, path);
  }
  return [path, true];
}

// Строка, которую вернул бы os.path.realpath(filePath): относительный путь берётся от process.cwd(), несуществующий хвост
// и петля ссылок не бросают, остаток остаётся как набран. Бросает только сбой readlink у найденной ссылки.
export async function posixRealpath(filePath) {
  const [path] = await joinRealpath("", filePath, new Map());
  return normpath(path.startsWith(SEP) ? path : join(process.cwd(), path)); // как abspath
}
