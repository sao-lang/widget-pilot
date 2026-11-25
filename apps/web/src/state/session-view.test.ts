/** ADR-008/012 前端 reducer 单测（node:test 零新依赖，纯函数无 React）。 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  type AgentEventLike,
  type ReasoningView,
  type SessionViewState,
  createSessionView,
  reduceSessionView,
  prependHistory,
  attachSseListeners,
  segmentReasoning,
  shouldAutoExpand,
} from "./session-view.ts";


const reasoning = (
  seq: number,
  segmentId: string,
  text: string,
  source: "PROVIDER_SUMMARY" | "HARNESS_DETERMINISTIC" = "PROVIDER_SUMMARY",
  final = false,
): AgentEventLike => ({
  seq,
  kind: "reasoning",
  branchId: "main",
  payload: { kind: "reasoning", segment_id: segmentId, stage: "INTENT", source, text, final },
});


test("ADR-008 §7：reasoning 按 segment_id 聚合，L1 默认折叠 L2 可见", () => {
  const events = [
    reasoning(1, "s1", "先识别意图"),
    reasoning(2, "s1", "这是日历控件", "PROVIDER_SUMMARY", true),
    reasoning(3, "harness-1", "规格冲突，已询问用户", "HARNESS_DETERMINISTIC", true),
  ];
  const view = segmentReasoning(events);
  assert.equal(view.segments.size, 2);
  const l1 = view.segments.get("s1")!;
  assert.equal(l1.text, "先识别意图这是日历控件");
  assert.equal(l1.source, "PROVIDER_SUMMARY");
  assert.equal(l1.final, true);
  assert.equal(shouldAutoExpand(l1), false, "历史 L1 默认折叠");
  const l2 = view.segments.get("harness-1")!;
  assert.equal(l2.source, "HARNESS_DETERMINISTIC");
  assert.equal(shouldAutoExpand(l2), true, "L2 默认可见");
});


test("C02：未知 kind 被忽略，done 仍判终态", () => {
  const events: AgentEventLike[] = [
    { seq: 1, kind: "future_kind", payload: {} },
    { seq: 2, kind: "done", payload: {} },
  ];
  const view = reduceSessionView(createSessionView("s1"), events);
  assert.equal(view.done, true);
  assert.equal(view.events.length, 1, "未知 kind 不进可见事件流");
});


test("seq 去重 + 乱序丢弃", () => {
  const view = reduceSessionView(createSessionView("s1"), [reasoning(5, "a", "x")]);
  const next = reduceSessionView(view, [reasoning(5, "a", "dup"), reasoning(3, "b", "old")]);
  assert.equal(next.events.length, 1, "重复 seq 与更旧 seq 都丢弃");
  assert.equal(next.lastSeq, 5);
});


test("C12/C13：上滑 prepend 历史与 SSE tail 追加按 seq 全局有序去重", () => {
  const live = reduceSessionView(createSessionView("s1"), [reasoning(10, "live", "new")]);
  const withHistory = prependHistory(live, [reasoning(3, "hist", "old"), reasoning(4, "hist", "older")]);
  assert.deepEqual(withHistory.events.map((e) => e.seq), [3, 4, 10], "历史 prepend 后仍按 seq 升序");
});


test("_ADR-012：branchId 分叉按分支归约，旧分支视图保留", () => {
  const fork = reasoning(6, "fork-seg", "编辑后", "PROVIDER_SUMMARY");
  fork.branchId = "b-000001";
  const view = reduceSessionView(createSessionView("s1"), [reasoning(1, "main-seg", "原始"), fork]);
  assert.equal(view.events.length, 2);
  assert.equal(view.events[1]!.branchId, "b-000001");
  const mainOnly = view.events.filter((e) => (e.branchId ?? "main") === "main");
  assert.equal(mainOnly.length, 1, "旧分支事件仍在，可按 branchId 过滤");
});


test("redacted/truncated 展示位", () => {
  const e = reasoning(1, "s", "x", "PROVIDER_SUMMARY");
  e.payload = { ...e.payload, redacted: true, truncated: true, text: "<redacted:REASONING>" };
  const view = segmentReasoning([e]);
  const seg = view.segments.get("s")!;
  assert.equal(seg.redacted, true);
  assert.equal(seg.truncated, true);
});


test("B4：服务端具名 event 帧（event: reasoning/done）被监听器消费", () => {
  const listeners = new Map<string, (ev: MessageEvent<string>) => void>();
  const source = {
    addEventListener(kind: string, fn: (ev: MessageEvent<string>) => void) {
      listeners.set(kind, fn);
    },
  };
  const received: AgentEventLike[] = [];
  attachSseListeners(source, (e) => received.push(e), () => 0);
  assert.ok(listeners.has("reasoning"));
  assert.ok(listeners.has("done"));
  // 模拟服务端 event: reasoning + id: 7 + data
  listeners.get("reasoning")!({
    data: JSON.stringify({ kind: "reasoning", segment_id: "s", source: "HARNESS_DETERMINISTIC", text: "hi", final: true }),
    lastEventId: "7",
  } as MessageEvent<string>);
  assert.equal(received.length, 1);
  assert.equal(received[0]!.kind, "reasoning", "kind 取 ev.type 而非 payload.kind");
  assert.equal(received[0]!.seq, 7);
});
