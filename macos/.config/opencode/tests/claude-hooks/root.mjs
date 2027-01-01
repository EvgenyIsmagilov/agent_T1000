// Бросает Error, если родитель не абсолютный; вызывающий сам выходит с кодом 2.
// Общий для run.mjs и mutants.mjs выбор временного корня: каждый запуск получает свой пустой каталог.
// OPENCODE_HOOKS_TEST_ROOT — родитель (абсолютный путь); корень создаётся внутри него как <родитель>/opencode-claude-hooks-test/run-XXXXXX,
// поэтому чистка затрагивает только каталог, созданный самим запуском.
import { mkdir, mkdtemp } from "node:fs/promises";
import { realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { isAbsolute, join } from "node:path";

export async function makeRoot() {
  const parent = process.env.OPENCODE_HOOKS_TEST_ROOT ?? realpathSync(tmpdir());
  if (!isAbsolute(parent)) {
    throw new Error(`OPENCODE_HOOKS_TEST_ROOT должен быть абсолютным путём, получено: ${parent}`);
  }
  const base = join(parent, "opencode-claude-hooks-test");
  await mkdir(base, { recursive: true });
  return mkdtemp(join(base, "run-"));
}
