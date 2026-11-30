/**
 * ADR-028 目标11：trace 列表页纯函数单测（node:test 零 DOM 依赖）。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { normalizeTraceItems, traceSearchQuery } from "./trace-list-utils.ts";

test("traceSearchQuery：空值省略 / limit 缺省 / 蛇形键对齐后端", () => {
  assert.equal(traceSearchQuery({}), "limit=100");
  assert.equal(
    traceSearchQuery({ sessionId: "s1", taskId: "t-2", importance: "P0" }),
    "session_id=s1&task_id=t-2&importance=P0&limit=100",
  );
  assert.equal(
    traceSearchQuery({ since: "2026-11-30", limit: 20 }),
    "since=2026-11-30&limit=20",
  );
});

test("normalizeTraceItems：合法条目归一 / 非法丢弃 / cursor 透传", () => {
  const r = normalizeTraceItems({
    items: [
      { trace_id: "trace-a", session_id: "s1" },
      { trace_id: "", session_id: "s2" },
      "not-an-object",
      42,
      { session_id: "no-id" },
      { trace_id: "trace-b" },
    ],
    next_cursor: "cur-1",
  });
  assert.deepEqual(r.items, [
    { traceId: "trace-a", sessionId: "s1" },
    { traceId: "trace-b", sessionId: "" },
  ]);
  assert.equal(r.nextCursor, "cur-1");
});

test("normalizeTraceItems：非对象体/无 items 不崩", () => {
  assert.deepEqual(normalizeTraceItems(null), { items: [], nextCursor: null });
  assert.deepEqual(normalizeTraceItems({}), { items: [], nextCursor: null });
  assert.deepEqual(normalizeTraceItems({ items: "not-array" }), { items: [], nextCursor: null });
});
