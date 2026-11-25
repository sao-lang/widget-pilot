/**
 * M17 ADR §回放：快照基线 + 实时事件流的合并归一（纯函数，零 DOM、零 Date 依赖）。
 *
 * 规则（与 session-view.reduceSessionView 的「去重 + 乱序丢弃」语义一致）：
 * - seq <= snapshot.last_seq：快照已包含，丢弃；
 * - seq 已在 seen 集合：重复投递，丢弃；
 * - 相对上一个已应用 seq 非严格递增：乱序/回退，丢弃；
 * - 其余按 seq 升序输出。
 */
import type { AgentEventLike } from "./session-view.ts";

export interface MergeResult {
  /** 合并后按 seq 升序的事件（仅含真正被应用的增量） */
  ordered: AgentEventLike[];
  /** 已应用事件中的最大 seq（无增量时等于 snapshot.last_seq） */
  maxAppliedSeq: number;
  /** 已应用 seq 集合（传入 seen 时就地扩充并原样返回） */
  seen: Set<number>;
}

/**
 * 把实时事件流合并到快照基线之上。
 *
 * Args:
 *   snapshot: 快照游标，至少携带 last_seq。
 *   live: 待合并的实时事件（顺序不保证）。
 *   seen: 可选的已见 seq 集合；缺省时新建。
 *
 * Returns:
 *   MergeResult：ordered（升序增量）、maxAppliedSeq、seen（含全部已应用 seq）。
 */
export function mergeSnapshotAndEvents(
  snapshot: { last_seq: number },
  live: AgentEventLike[],
  seen?: Set<number>,
): MergeResult {
  const seenSet = seen ?? new Set<number>();
  const ordered: AgentEventLike[] = [];
  let maxAppliedSeq = snapshot.last_seq;
  for (const event of live) {
    if (event.seq <= snapshot.last_seq) continue;
    if (seenSet.has(event.seq)) continue;
    if (event.seq <= maxAppliedSeq) continue;
    seenSet.add(event.seq);
    maxAppliedSeq = event.seq;
    ordered.push(event);
  }
  return { ordered, maxAppliedSeq, seen: seenSet };
}

/**
 * 按 seq 去重：同一 seq 只保留首次出现的事件，结果按 seq 升序。
 *
 * Args:
 *   events: 可能有重复 seq 的事件列表。
 *
 * Returns:
 *   去重后按 seq 升序的新数组（不改入参）。
 */
export function dedupeBySeq(events: AgentEventLike[]): AgentEventLike[] {
  const bySeq = new Map<number, AgentEventLike>();
  for (const event of events) {
    if (!bySeq.has(event.seq)) bySeq.set(event.seq, event);
  }
  return [...bySeq.values()].sort((a, b) => a.seq - b.seq);
}
