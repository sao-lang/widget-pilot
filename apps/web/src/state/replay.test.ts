/** M17 replay 单测（node:test 零新依赖，纯函数无 React）。 */
import assert from "node:assert/strict";
import test from "node:test";

import type { AgentEventLike } from "./session-view.ts";
import { buildTimeline, emptyView, reduceSessionView, replay, replayPrefix } from "./replay.ts";

const ev = (seq: number, kind = "code"): AgentEventLike => ({ seq, kind, payload: {} });

const SAMPLE: AgentEventLike[] = [
  ev(1, "run"),
  ev(2, "spec"),
  { seq: 3, kind: "future_kind", payload: {} },
  ev(4, "code"),
  ev(5, "sandbox"),
  ev(6, "done"),
];


test("replay 幂等：两次回放深度相等", () => {
  const a = replay(SAMPLE);
  const b = replay(SAMPLE);
  assert.deepEqual(a, b);
  // 与逐事件归约也一致
  let stepwise = emptyView("");
  for (const e of [...SAMPLE].sort((x, y) => x.seq - y.seq)) {
    stepwise = reduceSessionView(stepwise, e);
  }
  assert.deepEqual(a, stepwise);
  assert.equal(a.done, true);
});


test("任意前缀 == 逐步归约前 k 个事件", () => {
  for (let k = 0; k <= SAMPLE.length; k++) {
    const sorted = [...SAMPLE].sort((x, y) => x.seq - y.seq);
    let view = emptyView("");
    for (const e of sorted.slice(0, k)) {
      view = reduceSessionView(view, e);
    }
    assert.deepEqual(replayPrefix(SAMPLE, k), view, `k=${k}`);
  }
});


test("未知 kind 忽略：不进事件流也不判终态", () => {
  const view = replay([
    { seq: 1, kind: "future_kind", payload: {} },
    { seq: 2, kind: "code", payload: {} },
  ]);
  assert.equal(view.events.length, 1);
  assert.equal(view.done, false);
});


test("buildTimeline 与已知事件数对应，未知 kind 不追加条目", () => {
  const entries = buildTimeline(SAMPLE);
  const knownCount = SAMPLE.filter((e) => e.kind !== "future_kind").length;
  assert.equal(entries.length, knownCount);
  assert.deepEqual(
    entries.map((e) => e.entryIndex),
    entries.map((_, i) => i),
    "entryIndex 与数组下标一一对应",
  );
  // 快照只引用 SessionViewState 既有字段
  const last = entries[entries.length - 1]!;
  assert.equal(last.done, true);
  assert.equal(last.lastSeq, 6);
  assert.equal(entries[0]!.seq, 1);
});
