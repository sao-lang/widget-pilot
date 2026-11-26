/**
 * M13 会话中心纯函数模块（无 window/document 依赖，node:test 可直接加载）。
 *
 * - SESSION_STATES / SESSION_STATE_META：8 种 SessionState 词表与标签文案/配色
 * - formatTimeWithZone / relativeTime：最后活动时间的时区显示与相对时间
 * - reasonCodeText：17 个 ReasonCode → 中文文案（绝不显示裸「失败」）
 * - GRID_OPTIONS / SessionSummary：新建会话规格选项与会话列表视图类型
 */

/** 8 种会话状态（与 packages/contracts enums.py SessionState 同源）。 */
export const SESSION_STATES = [
  "DRAFT",
  "RUNNING",
  "PAUSED",
  "AWAITING_INPUT",
  "VALIDATING",
  "COMPLETED",
  "FAILED",
  "CANCELLED",
] as const;

export type SessionState = (typeof SESSION_STATES)[number];

/** antd-mobile Tag 的预设色（此处仅声明字面量类型，不 import antd-mobile）。 */
export type TagColor = "default" | "primary" | "success" | "warning" | "danger";

export interface SessionStateMeta {
  /** 中文文案。 */
  text: string;
  /** 标签预设色。 */
  color: TagColor;
  /** 实心 / 描边（8 态共用 5 色时靠实描边二次区分）。 */
  fill: "solid" | "outline";
}

/** 状态 → 标签文案与配色（8 态全覆盖，颜色 + 实描边区分）。 */
export const SESSION_STATE_META: Record<SessionState, SessionStateMeta> = {
  DRAFT: { text: "草稿", color: "default", fill: "solid" },
  RUNNING: { text: "运行中", color: "primary", fill: "solid" },
  PAUSED: { text: "已暂停", color: "warning", fill: "solid" },
  AWAITING_INPUT: { text: "等待输入", color: "warning", fill: "outline" },
  VALIDATING: { text: "校验中", color: "primary", fill: "outline" },
  COMPLETED: { text: "已完成", color: "success", fill: "solid" },
  FAILED: { text: "出错", color: "danger", fill: "solid" },
  CANCELLED: { text: "已取消", color: "default", fill: "outline" },
};

/** 新建会话可选的六种规格（v1.3 D-6：可跳过不选）。 */
export const GRID_OPTIONS = ["2x1", "1x2", "2x2", "2x4", "4x2", "4x4"] as const;

/** ReasonCode → 中文文案（17 码全覆盖；兜底用「未知原因」而非裸「失败」）。 */
const REASON_CODE_TEXT: Record<string, string> = {
  INPUT_INVALID: "输入不合法",
  INTENT_OUT_OF_SCOPE: "意图超出范围",
  GUARD_INPUT_HIT: "输入护栏拦截",
  GUARD_OUTPUT_HIT: "输出护栏拦截",
  SPEC_CONFLICT: "规格冲突",
  SPEC_MISSING: "规格缺失",
  CAPABILITY_DENIED: "能力未授权",
  CONTRACT_MISMATCH: "契约不匹配",
  COMPILE_FAILED: "编译未通过",
  SANDBOX_TEST_FAILED: "沙箱测试未通过",
  RETRY_EXHAUSTED: "重试次数用尽",
  BUDGET_EXHAUSTED: "预算用尽",
  SANDBOX_UNAVAILABLE: "沙箱不可用",
  HUMAN_REQUIRED: "需要人工介入",
  MODEL_ERROR: "模型异常",
  CLARIFICATION_REQUIRED: "需要澄清",
  CLARIFICATION_LIMIT: "澄清次数用尽",
};

/**
 * 会话列表行视图（GET /api/sessions 返回的 items 元素）。
 */
export interface SessionSummary {
  id: string;
  title: string | null;
  state: string;
  grid: string | null;
  last_seq: number;
  checkpoint_rev: number | null;
  reason_code: string | null;
  evidence_ref: string | null;
  bundle_ref: string | null;
  created_at: string;
  updated_at: string;
}

/**
 * ReasonCode → 中文文案。
 *
 * Args:
 *   code: 后端返回的 ReasonCode 字符串；未知或空返回兜底文案。
 *
 * Returns:
 *   中文文案；绝不返回裸「失败」，未知码返回「未知原因（code）」。
 */
export function reasonCodeText(code: string): string {
  const known = REASON_CODE_TEXT[code];
  if (known !== undefined) return known;
  return code === "" ? "未知原因" : `未知原因（${code}）`;
}

/**
 * ISO UTC 时间 → 带时区标注的本地时间字符串。
 *
 * Args:
 *   iso: ISO 8601 UTC 字符串（如 "2026-11-26T06:30:00Z"）。
 *   tzOffsetMinutes: 目标时区偏移（Date#getTimezoneOffset 语义：UTC−本地，
 *     分钟；UTC+8 为 -480）。缺省取运行环境当前本地时区。
 *
 * Returns:
 *   "YYYY-MM-DD HH:mm (UTC±H[:MM])"；非法输入返回 "—"。
 */
export function formatTimeWithZone(iso: string, tzOffsetMinutes?: number): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const offset = tzOffsetMinutes ?? new Date().getTimezoneOffset();
  // 本地墙钟 = UTC 时刻 − 偏移（getTimezoneOffset 语义：UTC − 本地）
  const local = new Date(d.getTime() - offset * 60_000);
  const pad = (n: number) => String(n).padStart(2, "0");
  const date = `${local.getUTCFullYear()}-${pad(local.getUTCMonth() + 1)}-${pad(local.getUTCDate())}`;
  const time = `${pad(local.getUTCHours())}:${pad(local.getUTCMinutes())}`;
  const abs = Math.abs(offset);
  const sign = offset > 0 ? "-" : "+";
  const rest = abs % 60;
  const zone = `UTC${sign}${Math.floor(abs / 60)}${rest === 0 ? "" : `:${pad(rest)}`}`;
  return `${date} ${time} (${zone})`;
}

/**
 * ISO 时间 → 相对时间文案（如「7 天前」）。
 *
 * Args:
 *   iso: ISO 8601 时间字符串（UTC 或带偏移均可）。
 *   nowIso: 基准时间（测试可注入固定 now）；缺省取当前时间。
 *
 * Returns:
 *   「刚刚 / N 分钟前 / N 小时前 / N 天前 / N 个月前 / N 年前」；非法输入返回 "—"。
 */
export function relativeTime(iso: string, nowIso?: string): string {
  const t = new Date(iso).getTime();
  const now = nowIso === undefined ? Date.now() : new Date(nowIso).getTime();
  if (Number.isNaN(t) || Number.isNaN(now)) return "—";
  const diffMs = now - t;
  if (diffMs < 60_000) return "刚刚";
  const minutes = Math.floor(diffMs / 60_000);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days} 天前`;
  const months = Math.floor(days / 30);
  if (months < 12) return `${months} 个月前`;
  return `${Math.floor(days / 365)} 年前`;
}
