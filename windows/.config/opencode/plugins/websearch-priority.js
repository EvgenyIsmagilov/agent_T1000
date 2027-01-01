// Провайдер веб-поиска "priority": строгий порядок Parallel -> Exa -> TinyFish.
// Провайдер, который упал или упёрся в лимит, уходит в кулдаун и пропускается,
// пока тот не истечёт; остальные пробуются в том же порядке с начала списка.

const ORDER = ["parallel", "exa", "tinyfish"];
const MINUTE = 60_000;
const QUOTA = 15 * MINUTE;

// id провайдера -> timestamp, до которого его не трогаем
const cooling = new Map();

// Длительность кулдауна по ошибке: квота/лимит, Retry-After или минута по умолчанию
// Retry-After важнее текста ошибки: 429 с заголовком не считаем исчерпанной квотой.
// Результат всегда конечный и не больше QUOTA.
function cooldownFor(error) {
  const status = Number(error?.status ?? error?.statusCode ?? error?.response?.status);
  const retry = Number(
    error?.retryAfter ?? error?.response?.headers?.["retry-after"] ?? error?.responseHeaders?.["retry-after"],
  );
  const hasRetry = Number.isFinite(retry) && retry > 0;
  if (status === 429 || hasRetry) return hasRetry ? Math.min(retry * 1000, QUOTA) : MINUTE;
  const text = String(error?.message ?? error ?? "").toLowerCase();
  if (status === 402 || status === 432 || /quota|credit|exhaust|too many requests/.test(text)) return QUOTA;
  return MINUTE;
}

// Не даём долбить упавший провайдер на каждом запросе; истёкший кулдаун снимаем
function ready(id) {
  const until = cooling.get(id);
  if (until === undefined) return true;
  if (until <= Date.now()) {
    cooling.delete(id);
    return true;
  }
  return false;
}

const WebSearchPriority = {
  id: "websearch-priority",
  async setup(ctx) {
    await ctx.websearch.transform((editor) => {
      editor.add({
        id: "priority",
        name: "Priority: Parallel -> Exa -> TinyFish",
        async execute({ query }, { signal }) {
          const failed = [];
          const skipped = [];
          let lastError;
          for (const providerID of ORDER) {
            if (!ready(providerID)) {
              skipped.push(providerID);
              continue;
            }
            try {
              const response = await ctx.websearch.query({ query, providerID }, { signal });
              const payload =
                response !== null && typeof response === "object" && "results" in response
                  ? response
                  : response?.data;
              // Пустой массив — законное «ничего не найдено»; неизвестная форма — сбой, не пустой результат
              if (!Array.isArray(payload?.results)) {
                throw new Error(`Неожиданный ответ провайдера веб-поиска: ${providerID}`);
              }
              cooling.delete(providerID);
              return payload.results;
            } catch (error) {
              // Отмена пользователем не является сбоем провайдера: кулдаун не пишем
              if (signal?.aborted) throw error;
              cooling.set(providerID, Date.now() + cooldownFor(error));
              failed.push(providerID);
              lastError = error;
            }
          }
          const skippedText = skipped.length ? ` (в кулдауне: ${skipped.join(", ")})` : "";
          const message = failed.length
            ? `Веб-поиск не удался: ${failed.join(", ")}${skippedText}`
            : `Все провайдеры веб-поиска в кулдауне: ${skipped.join(", ")}`;
          const error = new Error(message);
          error.cause = lastError;
          throw error;
        },
      });
    });
  },
};

export default WebSearchPriority;
