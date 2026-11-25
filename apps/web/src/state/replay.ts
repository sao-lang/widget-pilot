/**
 * M17 §回放：基于 session-view reducer 的确定性回放（纯函数，零 DOM、零 Date 依赖）。
 *
 * - emptyView / reduceSessionView：对既有 session-view.ts reducer 的委托适配
 *   （单事件版本，批量语义不变）；
 * - replay / replayPrefix：全量与任意前缀回放（任意前缀 == 逐步归约）；
 * - buildTimeline：逐事件归约产出时间线条目，供拖动回看组件消费。
 */
import type { AgentEventLike, SessionViewState } from "./session-view.ts";
import {
  KNOWN_KINDS,
  createSessionView,
  reduceSessionView as reduceSessionEvents,
} from "./session-view.ts";

export type { AgentEventLike, SessionViewState };

/**
 * 创建空视图（委托 session-view.createSessionView）。
 *
 * Args:
 *   sessionId: 会话 ID。
 *
 * Returns:
 *   初始 SessionViewState。
 */
export function emptyView(sessionId: string): SessionViewState {
  return createSessionView(sessionId);
}

/**
 * 单事件归约（委托既有批量 reducer，保持纯函数语义）。
 *
 * Args:
 *   prev: 归约前的视图状态。
 *   event: 单个待归约事件。
 *
 * Returns:
 *   归约后的新 SessionViewState（不修改 prev）。
 */
export function reduceSessionView(
  prev: SessionViewState,
  event: AgentEventLike,
): SessionViewState {
  return reduceSessionEvents(prev, [event]);
}

/**
 * 全量回放：从初始视图逐步归约全部事件。
 *
 * Args:
 *   events: 按任意顺序给出的事件列表（内部按 seq 升序回放）。
 *   initial: 可选初始视图，缺省为 emptyView("")。
 *
 * Returns:
 *   回放终态 SessionViewState。
 */
export function replay(
  events: AgentEventLike[],
  initial?: SessionViewState,
): SessionViewState {
  const sorted = [...events].sort((a, b) => a.seq - b.seq);
  let view = initial ?? emptyView("");
  for (const event of sorted) {
    view = reduceSessionView(view, event);
  }
  return view;
}

/**
 * 前缀回放：只回放前 k 个事件（按 seq 升序取前 k 个）。
 *
 * Args:
 *   events: 事件列表。
 *   k: 回放的事件数（超长截断、负数按 0 处理）。
 *
 * Returns:
 *   前缀回放终态。
 */
export function replayPrefix(
  events: AgentEventLike[],
  k: number,
): SessionViewState {
  const sorted = [...events].sort((a, b) => a.seq - b.seq);
  return replay(sorted.slice(0, Math.max(0, k)));
}

/** 时间线条目：事件定位信息 + 当步视图关键字段快照（只引用 SessionViewState 既有字段）。 */
export interface TimelineEntry {
  seq: number;
  kind: string;
  /** 事件阶段标签（payload 内可选 phase 字段，缺省无） */
  phase?: string;
  /** 在时间线数组中的下标（与条目数对应） */
  entryIndex: number;
  /** 当步快照：终态标记 */
  done: boolean;
  /** 当步快照：实时游标 */
  lastSeq: number;
  /** 当步快照：reasoning 聚合段数 */
  reasoningSegments: number;
}

/**
 * 构建时间线：逐事件归约，每步追加一条（未知 kind 不追加条目）。
 *
 * Args:
 *   events: 事件列表（按 seq 升序回放）。
 *
 * Returns:
 *   TimelineEntry[]，entryIndex 与数组下标一一对应。
 */
export function buildTimeline(events: AgentEventLike[]): TimelineEntry[] {
  const sorted = [...events].sort((a, b) => a.seq - b.seq);
  const entries: TimelineEntry[] = [];
  let view = emptyView("");
  for (const event of sorted) {
    view = reduceSessionView(view, event);
    if (!KNOWN_KINDS.has(event.kind)) continue;
    const phase =
      typeof event.payload === "object" && event.payload !== null &&
      !Array.isArray(event.payload) &&
      typeof (event.payload as Record<string, unknown>)["phase"] === "string"
        ? (event.payload as Record<string, string>)["phase"]
        : undefined;
    entries.push({
      seq: event.seq,
      kind: event.kind,
      phase,
      entryIndex: entries.length,
      done: view.done,
      lastSeq: view.lastSeq,
      reasoningSegments: view.reasoning.segments.size,
    });
  }
  return entries;
}
