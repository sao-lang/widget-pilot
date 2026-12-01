/**
 * P1 成本报表页纯函数（node:test 零 DOM 依赖）：
 * 条形归一化、整数/浮点格式化、每日序列防御性归一。
 */

/** 整数千分位（tokens/次数展示）。 */
export function fmtInt(n: number): string {
  return Math.round(n).toLocaleString("en-US");
}

/** 浮点一位小数（沙箱分钟/平均时延）。 */
export function fmtFloat(n: number): string {
  return n.toFixed(1);
}

/**
 * 柱状高度归一（0~100，最大值=100；全 0 或空 → 全 0，不渲染假柱）。
 */
export function toBarHeights(values: number[]): number[] {
  const max = Math.max(...values, 0);
  if (max <= 0) return values.map(() => 0);
  return values.map((v) => (v <= 0 ? 0 : Math.round((v / max) * 100)));
}

export interface DailyRow {
  day: string;
  tokens: number;
  runs: number;
}

/** 每日序列防御性归一：非法条目丢弃、数值收窄（后端契约漂移时页面不崩）。 */
export function normalizeDaily(raw: unknown): DailyRow[] {
  if (!Array.isArray(raw)) return [];
  const out: DailyRow[] = [];
  for (const item of raw) {
    if (typeof item !== "object" || item === null) continue;
    const rec = item as Record<string, unknown>;
    const day = typeof rec.day === "string" ? rec.day : "";
    const tokens = typeof rec.tokens === "number" && Number.isFinite(rec.tokens) ? rec.tokens : NaN;
    const runs = typeof rec.runs === "number" && Number.isFinite(rec.runs) ? rec.runs : NaN;
    if (day === "" || Number.isNaN(tokens) || Number.isNaN(runs)) continue;
    out.push({ day, tokens, runs });
  }
  return out;
}
