/**
 * P1 成本报表页纯函数单测（node:test 零 DOM 依赖）。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { fmtFloat, fmtInt, normalizeDaily, toBarHeights } from "./cost-report-utils.ts";

test("fmtInt：千分位 / 负数取整", () => {
  assert.equal(fmtInt(1234567), "1,234,567");
  assert.equal(fmtInt(999.6), "1,000");
  assert.equal(fmtInt(0), "0");
});

test("fmtFloat：一位小数", () => {
  assert.equal(fmtFloat(1.25), "1.3");
  assert.equal(fmtFloat(0), "0.0");
});

test("toBarHeights：最大值归一 / 全 0 不渲染假柱", () => {
  assert.deepEqual(toBarHeights([10, 20, 40]), [25, 50, 100]);
  assert.deepEqual(toBarHeights([0, 0]), [0, 0]);
  assert.deepEqual(toBarHeights([]), []);
  assert.deepEqual(toBarHeights([-1, 5]), [0, 100]);
});

test("normalizeDaily：合法归一 / 非法丢弃 / 非数组返回空", () => {
  assert.deepEqual(
    normalizeDaily([
      { day: "12-01", tokens: 100, runs: 2 },
      { day: "", tokens: 5, runs: 1 },
      { day: "12-02", tokens: "x", runs: 1 },
      { day: "12-03", tokens: 7, runs: NaN },
      "junk",
      null,
    ]),
    [{ day: "12-01", tokens: 100, runs: 2 }],
  );
  assert.deepEqual(normalizeDaily(undefined), []);
  assert.deepEqual(normalizeDaily("nope"), []);
});
