/**
 * 用户视图翻译层测试：内部事件不露（routing/reasoning/seq/kind）、
 * 用户语言翻译、进度阶段推断、状态徽章文案。node:test 直接加载纯函数。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  progressStage,
  stateBadgeText,
  userSteps,
  type UserStep,
} from "./user-timeline.ts";

function ev(seq: number, kind: string, payload: unknown = {}) {
  return { seq, kind, payload };
}

function titles(steps: UserStep[]): string[] {
  return steps.map((s) => s.title);
}

test("内部事件（routing/reasoning/run/cost/checkpoint）不出用户条目", () => {
  const steps = userSteps([
    ev(0, "reasoning"),
    ev(1, "routing", { model_tier: "standard", route_layer: "L1" }),
    ev(2, "run", { runId: "r-1" }),
    ev(3, "cost", { budget_used: { tokens: 20 } }),
    ev(4, "checkpoint", { rev: 2 }),
    ev(5, "code", { from_line: 1, text: "const a = 1" }),
  ]);
  assert.deepEqual(steps, []);
});

test("plan/guard/sandbox 翻译为用户语言", () => {
  const steps = userSteps([
    ev(1, "plan", { steps: ["语义校验", "进护栏", "意图裁判（L1 唯一）"] }),
    ev(2, "guard", { stage: "INPUT", passed: true, hits: [] }),
    ev(3, "sandbox", { passed: true }),
  ]);
  assert.deepEqual(titles(steps), [
    "正在规划生成步骤…",
    "安全校验通过",
    "模拟运行测试通过",
  ]);
  // 绝不泄漏内部步骤文案/阶段名
  const joined = JSON.stringify(steps);
  assert.equal(joined.includes("L1"), false);
  assert.equal(joined.includes("INPUT"), false);
  assert.equal(joined.includes("seq"), false);
});

test("validation 翻译为自动修正次数；失败 guard/error/interrupted 为错误/警告调", () => {
  const steps = userSteps([
    ev(1, "validation", {}),
    ev(2, "validation", {}),
    ev(3, "guard", { passed: false }),
    ev(4, "error", { code: "SPEC_CONFLICT" }),
  ]);
  assert.deepEqual(titles(steps), [
    "自动修正中（第 1 次）…",
    "自动修正中（第 2 次）…",
    "安全校验未通过",
    "生成未成功，可调整后重试",
  ]);
  assert.equal(steps[3].tone, "error");
});

test("ask_user / spec_missing 保留 raw 供交互渲染", () => {
  const steps = userSteps([
    ev(1, "ask_user", { question: "附件图片是图标还是截图？" }),
    ev(2, "notice", { spec_missing: { suggest_grid: ["2x2"] } }),
    ev(3, "notice", { message: "预算即将触顶" }),
  ]);
  assert.equal(steps[0].raw?.kind, "ask_user");
  assert.equal(steps[1].raw?.kind, "notice");
  assert.equal(steps[2].title, "预算即将触顶");
  assert.equal(steps[2].raw, undefined);
});

test("进度阶段：无事件=0；plan=1；guard=2；done=3（优先返回）", () => {
  assert.equal(progressStage([]), 0);
  assert.equal(progressStage([ev(0, "reasoning")]), 0);
  assert.equal(progressStage([ev(0, "reasoning"), ev(1, "plan")]), 1);
  assert.equal(progressStage([ev(0, "plan"), ev(1, "guard", { passed: true })]), 2);
  assert.equal(progressStage([ev(0, "plan"), ev(9, "done")]), 3);
});

test("进度阶段：artifact 视为三门禁已过（stage=2）；快照 COMPLETED 直判完成", () => {
  // 2026-11-27 冒烟修复：LLM 物化路径只发 artifact 终态帧，无 guard/sandbox 过程事件
  assert.equal(progressStage([ev(0, "plan"), ev(1, "artifact", { bundle_id: "b1" })]), 2);
  assert.equal(progressStage([ev(0, "plan")], true), 3);
  assert.equal(progressStage([], true), 3);
});

test("终态后规划横幅消失：done/error 事件与快照 COMPLETED 两种口径", () => {
  // done 事件在流里 → plan 条目被移除，done 摘要保留
  const withDone = userSteps([
    ev(1, "plan", {}),
    ev(2, "guard", { passed: true }),
    ev(3, "done", {}),
  ]);
  assert.deepEqual(titles(withDone), ["安全校验通过", "生成完成 🎉"]);
  // 快照 COMPLETED 但事件流丢终态帧 → plan 消失 + 补终态摘要
  const completedNoDone = userSteps([ev(1, "plan", {})], true);
  assert.deepEqual(titles(completedNoDone), ["生成完成 🎉"]);
  assert.equal(completedNoDone[0].tone, "ok");
  // 运行中（无终态、快照非 COMPLETED）→ plan 横幅照常显示
  const running = userSteps([ev(1, "plan", {})]);
  assert.deepEqual(titles(running), ["正在规划生成步骤…"]);
});

test("状态徽章：8 态全中文、未知态空串", () => {
  assert.equal(stateBadgeText("RUNNING"), "生成中");
  assert.equal(stateBadgeText("AWAITING_INPUT"), "等待你补充");
  assert.equal(stateBadgeText("FAILED"), "生成未成功");
  assert.equal(stateBadgeText("COMPLETED"), "已完成");
  assert.equal(stateBadgeText("CANCELED-X"), "");
});
