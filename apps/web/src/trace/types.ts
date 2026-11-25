/**
 * M18 §链路追踪：TraceView 前端视图类型（手写 TS 接口）。
 *
 * 唯一事实来源 = packages/contracts/trace_view.schema.json；
 * 字段漂移由后端 pytest test_m18_contract_schema 拦截。
 */

export interface TraceView {
  trace_id: string;
  session_id: string;
  run_ids: string[];
  pipeline: PipelineNode[];
  spans: SpanNode[];
  alignment: AlignEntry[];
  events: AgentEventSummary[];
  guard_hits: GuardHitView[];
  costs: CostView[];
  outcome: string;
  reason_code: string | null;
  hash_chain_ok: boolean;
  data_upto_seq: number;
}

/** 管线图节点（§5.1 PipelineNode）。 */
export interface PipelineNode {
  step_no: string;
  name: string;
  status: string;
  evidence?: Record<string, unknown>;
}

/** 瀑布图节点（§5.1 SpanNode）。 */
export interface SpanNode {
  span_id: string;
  parent_span_id?: string | null;
  segment: string;
  name: string;
  seq: number;
  start_ts: string;
  end_ts?: string | null;
  duration_ms?: number | null;
  status: string;
  attrs?: Record<string, unknown>;
}

/** seq ↔ span_id 对齐条目（§3.4A）。 */
export interface AlignEntry {
  seq: number;
  span_id?: string | null;
}

/** 事件摘要行（18 种 kind；未知 kind 原样透传渲染灰块，I9）。 */
export interface AgentEventSummary {
  seq: number;
  kind: string;
  phase: string;
  payload?: Record<string, unknown>;
}

/** 护栏命中明细（I8：判据 + 原文引用）。 */
export interface GuardHitView {
  hit_type: string;
  rule_id: string;
  judgement: string;
  excerpt: string;
  stage: string;
  decision: string;
  created_at: string;
}

/** 成本账视图（按 run 聚合）。 */
export interface CostView {
  run_id: string;
  model_tier: string;
  tokens: number;
  iterations: number;
  tool_calls: number;
  sandbox_minutes: number;
  generation_path: string;
}

/** 节点/行状态 → 颜色（PipelineGraph 与 SpanWaterfall 共用）。 */
export const STATUS_COLORS: Record<string, string> = {
  OK: "#2e7d32",
  REPAIRED: "#ef6c00",
  DENIED: "#c62828",
  FAILED: "#c62828",
  SKIPPED: "#9e9e9e",
  DEGRADED: "#f9a825",
};

/** 未知状态兜底灰色。 */
export const STATUS_COLOR_DEFAULT = "#9e9e9e";

export function statusColor(status: string): string {
  return STATUS_COLORS[status] ?? STATUS_COLOR_DEFAULT;
}
