/** M17 seq-merge 单测（node:test 零新依赖，纯函数无 React）。 */
import assert from "node:assert/strict";
import test from "node:test";

import type { AgentEventLike } from "./session-view.ts";
import { dedupeBySeq, mergeSnapshotAndEvents } from "./seq-merge.ts";

const ev = (seq: number, kind = "code"): AgentEventLike => ({
  seq,
  kind,
  payload: {},
});


test("seq<=last_seq 丢弃（快照已包含）", () => {
  const r = mergeSnapshotAndEvents({ last_seq: 5 }, [ev(4), ev(5), ev(6)]);
  assert.deepEqual(r.ordered.map((e) => e.seq), [6]);
  assert.equal(r.maxAppliedSeq, 6);
});


test("已见 seq 丢弃（重复投递）", () => {
  const seen = new Set([7]);
  const r = mergeSnapshotAndEvents({ last_seq: 5 }, [ev(7), ev(8)], seen);
  assert.deepEqual(r.ordered.map((e) => e.seq), [8]);
  assert.ok(seen.has(8), "seen 集合被就地扩充");
});


test("非严格递增丢弃（乱序/回退），其余按 seq 升序", () => {
  const r = mergeSnapshotAndEvents({ last_seq: 0 }, [ev(5), ev(3), ev(7), ev(7)]);
  assert.deepEqual(r.ordered.map((e) => e.seq), [5, 7], "3 回退与 7 重复均丢弃");
  assert.equal(r.maxAppliedSeq, 7);
});


test("无增量时 maxAppliedSeq 等于 last_seq，seen 原样返回", () => {
  const seen = new Set<number>([1]);
  const r = mergeSnapshotAndEvents({ last_seq: 10 }, [], seen);
  assert.equal(r.ordered.length, 0);
  assert.equal(r.maxAppliedSeq, 10);
  assert.equal(r.seen, seen, "传入的 seen 引用原样返回");
});


test("dedupeBySeq：同 seq 保首次出现，结果升序", () => {
  const first = ev(3, "a");
  const dup = ev(3, "b");
  const out = dedupeBySeq([ev(9), first, dup, ev(1)]);
  assert.deepEqual(out.map((e) => e.seq), [1, 3, 9]);
  assert.equal(out.find((e) => e.seq === 3), first, "保留首次出现");
});
