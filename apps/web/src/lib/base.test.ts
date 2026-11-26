/**
 * M12 底座测试：SSE 分帧（UTF-8 跨帧/半帧/心跳/done/error）、apiClient 解包、
 * rafBatch 节流、windowedLog 窗口化。运行：node:test --experimental-strip-types。
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { TextEncoder } from "node:util";

import { FrameDecoder, parseFrameText } from "./sse.ts";
import { createRafBatch, windowedLog } from "./perf.ts";

test("frameDecoder: UTF-8 多字节字符跨帧零损坏", () => {
  const decoder = new FrameDecoder();
  const enc = new TextEncoder();
  const frameText =
    'id: 1\nevent: spec\ndata: {"intent":"月视图日历","grid":"2x2"}\n\n';
  const bytes = enc.encode(frameText);
  // 把「月」字（3 字节）切在两块之间
  const cut = frameText.indexOf("月") + 1; // 切在「月」的中间字节
  const frames1 = decoder.push(bytes.slice(0, cut));
  const frames2 = decoder.push(bytes.slice(cut));
  const frames = [...frames1, ...frames2];
  assert.equal(frames.length, 1);
  assert.equal(frames[0].type, "event");
  if (frames[0].type === "event") {
    const payload = JSON.parse(frames[0].data) as { intent: string };
    assert.equal(payload.intent, "月视图日历");
  }
});

test("frameDecoder: 半帧缓存拼接 + 心跳不进业务帧", () => {
  const decoder = new FrameDecoder();
  const f1 = decoder.push(new TextEncoder().encode('id: 2\nevent: cost\ndata: {"total"'));
  assert.deepEqual(f1, []); // 半帧不产出
  const f2 = decoder.push(new TextEncoder().encode(':1}\n\n: keepalive\n\n'));
  assert.equal(f2.length, 2);
  assert.equal(f2[0].type, "event");
  assert.equal(f2[1].type, "heartbeat");
});

test("frameDecoder: 超大帧丢弃不抛异常且流继续", () => {
  const decoder = new FrameDecoder();
  const big = "x".repeat(300 * 1024);
  const f1 = decoder.push(new TextEncoder().encode(`data: ${big}\n\n`));
  assert.deepEqual(f1, []);
  assert.equal(decoder.droppedFrames, 1);
  const f2 = decoder.push(new TextEncoder().encode("id: 3\nevent: done\ndata: {}\n\n"));
  assert.equal(f2.length, 1);
  assert.equal(f2[0].type, "done");
});

test("parseFrameText: done/error/事件分类", () => {
  assert.equal(parseFrameText("event: done\ndata: {}")?.type, "done");
  const err = parseFrameText('event: error\ndata: {"code":"SPEC_CONFLICT"}');
  assert.equal(err?.type, "error");
  const ev = parseFrameText("id: 7\nevent: guard\ndata: {\"passed\":true}");
  assert.ok(ev && ev.type === "event" && ev.id === 7 && ev.kind === "guard");
});

test("windowedLog: 只保留最近 N 行 + 关键词命中区间", () => {
  const lines = Array.from({ length: 30 }, (_, i) => `line ${i} error-${i % 5}`);
  const view = windowedLog(lines, 10, ["error-3"]);
  assert.equal(view.length, 10);
  assert.equal(view[9].text.startsWith("line 29"), true);
  assert.ok(view.some((l) => l.hits.length > 0));
  const noHit = windowedLog(["plain"], 10, ["error-3"]);
  assert.deepEqual(noHit[0].hits, []);
});

test("rafBatch: 同帧多次 schedule 只 flush 一次", () => {
  let flushes = 0;
  const batch = createRafBatch(() => {
    flushes += 1;
  });
  batch.schedule();
  batch.schedule();
  batch.schedule();
  return new Promise<void>((resolve) => {
    setTimeout(() => {
      assert.equal(flushes, 1);
      batch.cancel();
      resolve();
    }, 50);
  });
});
