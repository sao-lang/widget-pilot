/**
 * M13 会话中心纯函数单测（node:test 零新依赖，无 React/antd-mobile/DOM 依赖）。
 * 被测模块：session-utils.ts（formatTimeWithZone / relativeTime / reasonCodeText /
 * SESSION_STATES）。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  SESSION_STATES,
  formatTimeWithZone,
  reasonCodeText,
  relativeTime,
} from "./session-utils.ts";

// ---------- formatTimeWithZone：时区换算 ----------

test("formatTimeWithZone：UTC+8 换算正确（2026-11-26 06:30Z → 14:30）", () => {
  assert.equal(formatTimeWithZone("2026-11-26T06:30:00Z", -480), "2026-11-26 14:30 (UTC+8)");
});

test("formatTimeWithZone：UTC+0 原样显示", () => {
  assert.equal(formatTimeWithZone("2026-11-26T06:30:00Z", 0), "2026-11-26 06:30 (UTC+0)");
});

test("formatTimeWithZone：UTC-5 西半球换算（06:30Z → 01:30，跨日不涉及）", () => {
  assert.equal(formatTimeWithZone("2026-11-26T06:30:00Z", 300), "2026-11-26 01:30 (UTC-5)");
});

test("formatTimeWithZone：半小时时区 UTC+5:30 与跨日进位", () => {
  assert.equal(formatTimeWithZone("2026-01-01T20:00:00Z", -330), "2026-01-02 01:30 (UTC+5:30)");
});

test("formatTimeWithZone：秒被裁剪（只显示到分钟）", () => {
  assert.equal(formatTimeWithZone("2026-11-26T06:30:45Z", -480), "2026-11-26 14:30 (UTC+8)");
});

test("formatTimeWithZone：缺省偏移取运行环境本地时区", () => {
  const iso = "2026-11-26T06:30:00Z";
  assert.equal(
    formatTimeWithZone(iso),
    formatTimeWithZone(iso, new Date().getTimezoneOffset()),
  );
});

test("formatTimeWithZone：非法 ISO 返回占位符", () => {
  assert.equal(formatTimeWithZone("not-a-date", -480), "—");
});

// ---------- relativeTime：相对时间 ----------

test("relativeTime：恰好 7 天差 → 「7 天前」（now 可注入固定值）", () => {
  assert.equal(relativeTime("2026-11-19T00:00:00Z", "2026-11-26T00:00:00Z"), "7 天前");
});

test("relativeTime：60 秒内 → 「刚刚」", () => {
  assert.equal(relativeTime("2026-11-26T00:00:30Z", "2026-11-26T00:01:00Z"), "刚刚");
  assert.equal(relativeTime("2026-11-26T00:02:00Z", "2026-11-26T00:00:00Z"), "刚刚", "未来时间也归入刚刚");
});

test("relativeTime：分钟与小时档位", () => {
  assert.equal(relativeTime("2026-11-26T00:00:00Z", "2026-11-26T00:05:00Z"), "5 分钟前");
  assert.equal(relativeTime("2026-11-26T00:00:00Z", "2026-11-26T03:30:00Z"), "3 小时前");
});

test("relativeTime：月 / 年档位", () => {
  assert.equal(relativeTime("2026-05-01T00:00:00Z", "2026-11-26T00:00:00Z"), "6 个月前");
  assert.equal(relativeTime("2020-01-01T00:00:00Z", "2026-11-26T00:00:00Z"), "6 年前");
});

test("relativeTime：非法输入返回占位符", () => {
  assert.equal(relativeTime("bad", "2026-11-26T00:00:00Z"), "—");
});

// ---------- reasonCodeText：17 码全覆盖，无裸「失败」 ----------

const ALL_REASON_CODES = [
  "INPUT_INVALID",
  "INTENT_OUT_OF_SCOPE",
  "GUARD_INPUT_HIT",
  "GUARD_OUTPUT_HIT",
  "SPEC_CONFLICT",
  "SPEC_MISSING",
  "CAPABILITY_DENIED",
  "CONTRACT_MISMATCH",
  "COMPILE_FAILED",
  "SANDBOX_TEST_FAILED",
  "RETRY_EXHAUSTED",
  "BUDGET_EXHAUSTED",
  "SANDBOX_UNAVAILABLE",
  "HUMAN_REQUIRED",
  "MODEL_ERROR",
  "CLARIFICATION_REQUIRED",
  "CLARIFICATION_LIMIT",
] as const;

test("reasonCodeText：17 个 ReasonCode 全覆盖且各有独立中文文案", () => {
  const texts = ALL_REASON_CODES.map((code) => reasonCodeText(code));
  for (const text of texts) {
    assert.notEqual(text, "", "文案非空");
    assert.notEqual(text, "失败", "绝不显示裸「失败」");
    assert.ok(!text.includes("失败"), "文案不包含「失败」字样");
    assert.ok(!text.includes("_"), "文案为中文而非裸码");
  }
  assert.equal(new Set(texts).size, ALL_REASON_CODES.length, "各码文案互不相同");
});

test("reasonCodeText：未知码与空码返回兜底「未知原因」而非裸「失败」", () => {
  assert.equal(reasonCodeText("NOT_A_CODE"), "未知原因（NOT_A_CODE）");
  assert.equal(reasonCodeText(""), "未知原因");
  assert.ok(!reasonCodeText("NOT_A_CODE").includes("失败"));
});

// ---------- SESSION_STATES：8 态词表 ----------

test("SESSION_STATES：8 种状态全覆盖（与 contracts enums.py 同源）", () => {
  assert.deepEqual([...SESSION_STATES], [
    "DRAFT",
    "RUNNING",
    "PAUSED",
    "AWAITING_INPUT",
    "VALIDATING",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
  ]);
});
