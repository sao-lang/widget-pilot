/**
 * ADR-008 §7 / ADR-012 §7：会话视图 reducer（纯函数，零 LLM、零 React 依赖）。
 *
 * - seq 去重 + 乱序丢弃（M15/M17 既有规则，本轮从零建）
 * - reasoning 按 segment_id 聚合，L1 provider 摘要 / L2 harness 解释分流
 * - branchId 分支归因：旧分支视图按 branchId 过滤保留
 * - 不展示原始 CoT：payload 只有受控字段（segment_id/stage/source/text/final/...）
 */
export interface ReasoningSegment {
  text: string;
  source: "PROVIDER_SUMMARY" | "HARNESS_DETERMINISTIC";
  final: boolean;
  redacted: boolean;
  truncated: boolean;
  stage: string;
}

export interface ReasoningView {
  segments: Map<string, ReasoningSegment>;
}

export interface AgentEventLike {
  seq: number;
  kind: string;
  branchId?: string;
  payload: unknown;
}

export interface SessionViewState {
  sessionId: string;
  events: AgentEventLike[];
  lastSeq: number;
  done: boolean;
  reasoning: ReasoningView;
}

export const KNOWN_KINDS = new Set([
  "run", "plan", "spec", "attachment", "routing", "code", "guard", "validation",
  "sandbox", "artifact", "cost", "checkpoint", "interrupted", "notice", "error",
  "done", "ask_user", "reasoning",
]);

export function createSessionView(sessionId: string): SessionViewState {
  return {
    sessionId,
    events: [],
    lastSeq: 0,
    done: false,
    reasoning: { segments: new Map() },
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function reasoningPayload(payload: unknown): Record<string, unknown> | null {
  if (!isRecord(payload) || payload["kind"] !== "reasoning") return null;
  const source = payload["source"];
  if (source !== "PROVIDER_SUMMARY" && source !== "HARNESS_DETERMINISTIC") return null;
  return payload;
}

/** L1 折叠 / L2 可见；最新一轮可由 UI 短暂展开后收起（ADR §7A.5）。 */
export function shouldAutoExpand(segment: ReasoningSegment): boolean {
  return segment.source === "HARNESS_DETERMINISTIC";
}

/** 按 segment_id 聚合 reasoning 段（增量文本拼接，final/redacted/truncated 取最后一次）。 */
export function segmentReasoning(events: AgentEventLike[]): ReasoningView {
  const segments = new Map<string, ReasoningSegment>();
  for (const event of events) {
    if (event.kind !== "reasoning") continue;
    const payload = reasoningPayload(event.payload);
    if (!payload) continue;
    const id = payload["segment_id"];
    if (typeof id !== "string" || id.length === 0) continue;
    const text = typeof payload["text"] === "string" ? payload["text"] : "";
    const prev = segments.get(id);
    segments.set(id, {
      text: (prev?.text ?? "") + text,
      source: payload["source"] as ReasoningSegment["source"],
      stage: typeof payload["stage"] === "string" ? payload["stage"] : "",
      final: payload["final"] === true,
      redacted: payload["redacted"] === true || prev?.redacted === true,
      truncated: payload["truncated"] === true || prev?.truncated === true,
    });
  }
  return { segments };
}

/**
 * 上滑加载历史：把更早一屏 prepend 到视图。
 *
 * 与 SSE tail 的「乱序丢弃」语义相反：历史分页明确引入 seq < lastSeq 的旧事件，
 * 按 seq 去重后重排全局有序；不动 lastSeq（实时游标）、不改 done 终态（C12/C13）。
 */
export function prependHistory(
  state: SessionViewState,
  olderEvents: AgentEventLike[],
): SessionViewState {
  const bySeq = new Map(state.events.map((e) => [e.seq, e]));
  for (const event of olderEvents) {
    if (!KNOWN_KINDS.has(event.kind) || bySeq.has(event.seq)) continue;
    bySeq.set(event.seq, event);
  }
  const events = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
  return { ...state, events, reasoning: segmentReasoning(events) };
}

/** 归约新事件：seq 去重 + 乱序丢弃 + 未知 kind 忽略；done/error 判终态。 */
export function reduceSessionView(
  state: SessionViewState,
  incoming: AgentEventLike[],
): SessionViewState {
  const bySeq = new Map(state.events.map((e) => [e.seq, e]));
  let lastSeq = state.lastSeq;
  let done = state.done;
  for (const event of incoming) {
    if (!KNOWN_KINDS.has(event.kind)) continue;
    if (event.seq <= lastSeq || bySeq.has(event.seq)) continue;
    bySeq.set(event.seq, event);
    lastSeq = Math.max(lastSeq, event.seq);
    if (event.kind === "done" || event.kind === "error") done = true;
  }
  const events = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
  return {
    sessionId: state.sessionId,
    events,
    lastSeq,
    done,
    reasoning: segmentReasoning(events),
  };
}

/**
 * ADR-008 B4：把服务端具名 SSE 帧（event: {kind}）接入 reducer。
 *
 * EventSource 规范：带 event 字段的帧只派发给该具名监听器，不触发 onmessage。
 * 因此对全部 KNOWN_KINDS 逐个注册；kind 取 ev.type（非 payload.kind），
 * seq 取 lastEventId；坏帧忽略。
 */
export function attachSseListeners(
  source: { addEventListener: (kind: string, fn: (ev: MessageEvent<string>) => void) => void },
  onEvent: (event: AgentEventLike) => void,
  lastSeqOf: () => number,
): () => void {
  const handler = (kind: string) => (ev: MessageEvent<string>) => {
    let payload: unknown;
    try {
      payload = JSON.parse(ev.data);
    } catch {
      return; // 坏帧忽略（前端按未知 kind 忽略纪律）
    }
    // ADR-012 复审修复：从 payload 顶层提取分支归因保留键，还原纯 payload。
    let branchId: string | undefined;
    if (isRecord(payload) && typeof payload["__branchId"] === "string") {
      branchId = payload["__branchId"] as string;
      const { __branchId: _drop, ...rest } = payload;
      void _drop;
      payload = rest;
    }
    const seq = Number(ev.lastEventId) || lastSeqOf() + 1;
    onEvent({ seq, kind, payload, branchId });
  };
  for (const kind of KNOWN_KINDS) {
    source.addEventListener(kind, handler(kind));
  }
  // 服务端所有帧都带 event: 字段，无需 onmessage；返回解绑函数由调用方按需管理。
  return () => { /* EventSource.close() 由调用方统一处理 */ };
}
