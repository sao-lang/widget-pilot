/**
 * M14 会话页纯函数单测（node:test，零 antd-mobile / 零 React / 零 DOM 依赖）。
 *
 * 被测对象：pages/session-page-utils.ts（独立 .ts 便于 node --experimental-strip-types
 * 加载；SessionPage.tsx 含 JSX 无法被 node:test 解析）。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  accumulateCodePatch,
  askUserView,
  nextReconnectDelay,
  reasonCodeText,
  terminalReasonCode,
} from "./session-page-utils.ts";

/** packages/contracts/enums.py ReasonCode 全部 17 个原因码。 */
const ALL_REASON_CODES = [
  "INPUT_INVALID",
  "INTENT_OUT_OF_SCOPE",
  "GUARD_INPUT_HIT",
  "GUARD_OUTPUT_HIT",
  "SPEC_CONFLICT",
  "CAPABILITY_DENIED",
  "CONTRACT_MISMATCH",
  "COMPILE_FAILED",
  "SANDBOX_TEST_FAILED",
  "RETRY_EXHAUSTED",
  "BUDGET_EXHAUSTED",
  "SANDBOX_UNAVAILABLE",
  "HUMAN_REQUIRED",
  "MODEL_ERROR",
  "SPEC_MISSING",
  "CLARIFICATION_REQUIRED",
  "CLARIFICATION_LIMIT",
] as const;


test("terminalReasonCode：兼容 run.py 终态帧嵌套 {terminal:{reason_code}} 形状", () => {
  const payload = {
    terminal: {
      kind: "FAILED",
      reason_code: "BUDGET_EXHAUSTED",
      bundle_ref: null,
      evidence_ref: "ev/123",
      finished_at: "2026-11-26T00:00:00Z",
    },
  };
  assert.equal(terminalReasonCode(payload), "BUDGET_EXHAUSTED");
});


test("terminalReasonCode：兼容 validate_chain error 帧扁平 {code} 形状", () => {
  assert.equal(
    terminalReasonCode({ code: "INTENT_OUT_OF_SCOPE", evidenceRef: "ref/1" }),
    "INTENT_OUT_OF_SCOPE",
  );
});


test("terminalReasonCode：兼容 interrupted 帧 {reason_code} 形状与非对象输入", () => {
  assert.equal(terminalReasonCode({ reason_code: "MODEL_ERROR" }), "MODEL_ERROR");
  assert.equal(terminalReasonCode(null), null);
  assert.equal(terminalReasonCode("oops"), null);
  assert.equal(terminalReasonCode({ terminal: null }), null);
  assert.equal(terminalReasonCode({}), null, "空对象无原因码");
  // done 终态帧无 reason_code → null（成功路径，不算异常）
  assert.equal(
    terminalReasonCode({ terminal: { kind: "DONE", bundle_ref: "b/1", reason_code: null } }),
    null,
  );
});


test("reasonCodeText：17 个原因码全覆盖且无裸「失败」文案", () => {
  for (const code of ALL_REASON_CODES) {
    const text = reasonCodeText(code);
    assert.ok(text.length > 0, `${code} 文案非空`);
    assert.notEqual(text, "失败", `${code} 不得裸展示「失败」`);
    assert.ok(!text.includes(code), `${code} 文案对用户应可读，不含原始码`);
  }
});


test("reasonCodeText：未知码与空值回退为可读文案", () => {
  assert.equal(reasonCodeText("SOMETHING_NEW"), "未知原因（SOMETHING_NEW），请查看证据链了解详情");
  assert.equal(reasonCodeText(null), "原因未知，请查看证据链了解详情");
  assert.equal(reasonCodeText(undefined), "原因未知，请查看证据链了解详情");
  assert.equal(reasonCodeText(""), "原因未知，请查看证据链了解详情");
});


test("nextReconnectDelay：指数退避 1s/2s/4s 封顶 8s", () => {
  assert.equal(nextReconnectDelay(1), 1000);
  assert.equal(nextReconnectDelay(2), 2000);
  assert.equal(nextReconnectDelay(3), 4000);
  assert.equal(nextReconnectDelay(4), 8000, "第 4 次起封顶 8s");
  assert.equal(nextReconnectDelay(10), 8000);
  assert.equal(nextReconnectDelay(0), 1000, "非正数按 1 处理");
  assert.equal(nextReconnectDelay(-3), 1000);
});


test("accumulateCodePatch：code 事件 patch 文本累积", () => {
  assert.equal(accumulateCodePatch("", { patch: "const a = 1;" }), "const a = 1;");
  assert.equal(
    accumulateCodePatch("const a = 1;", { patch: "const b = 2;" }),
    "const a = 1;\nconst b = 2;",
  );
  assert.equal(
    accumulateCodePatch("x", { text: "y" }),
    "x\ny",
    "兼容 text 字段",
  );
  assert.equal(accumulateCodePatch("x", { code: "y" }), "x\ny", "兼容 code 字段");
  assert.equal(accumulateCodePatch("keep", {}), "keep", "无字符串字段原样返回");
  assert.equal(accumulateCodePatch("keep", null), "keep", "非对象 payload 原样返回");
  assert.equal(accumulateCodePatch("keep", { patch: 42 }), "keep", "非字符串值忽略");
  assert.equal(accumulateCodePatch("", { patch: "" }), "", "空串不追加");
});


test("askUserView：dispatcher_events.py 形状 {question, choices, ...} 归一", () => {
  const view = askUserView(
    {
      question: "控件放在哪里？",
      question_kind: "GRID",
      choices: ["四行四列", "两行两列"],
      missing_slots: ["grid"],
      evidence_ref: "{}",
    },
    "ask-7",
  );
  assert.equal(view.questionId, "ask-7", "服务端未带 question_id 时用合成值");
  assert.equal(view.question, "控件放在哪里？");
  assert.deepEqual(view.options, ["四行四列", "两行两列"]);
  assert.equal(view.allowText, true, "缺省允许文本输入");
  assert.equal(view.clarifyCount, null);
  assert.equal(view.clarifyLimit, null);
});


test("askUserView：任务书形状 {question_id, options, allow_text, clarify_*} 归一", () => {
  const view = askUserView(
    {
      question_id: "q-1",
      question: "需要几行几列？",
      options: ["4x4", "2x2"],
      allow_text: false,
      clarify_count: 1,
      clarify_limit: 2,
    },
    "ask-1",
  );
  assert.equal(view.questionId, "q-1");
  assert.deepEqual(view.options, ["4x4", "2x2"]);
  assert.equal(view.allowText, false);
  assert.equal(view.clarifyCount, 1);
  assert.equal(view.clarifyLimit, 2);
});


test("askUserView：run.py 最小形状 {question} 与非对象 payload 兜底", () => {
  const minimal = askUserView({ question: "需要补充信息" }, "ask-3");
  assert.equal(minimal.question, "需要补充信息");
  assert.deepEqual(minimal.options, []);
  assert.equal(minimal.questionId, "ask-3");
  assert.equal(minimal.allowText, true);

  const empty = askUserView(null, "ask-0");
  assert.equal(empty.questionId, "ask-0");
  assert.equal(empty.question, "");
  assert.deepEqual(empty.options, []);
  // 非字符串选项被过滤
  const dirty = askUserView({ question: "q", options: ["ok", 42, null, ""] }, "ask-2");
  assert.deepEqual(dirty.options, ["ok"]);
});

// ---- ADR-028 目标11：澄清卡对象 choices（选任务 / 附件角色） ----

test("askUserView：select_task 任务卡片 choices 解析（状态+失败摘要）", () => {
  const view = askUserView(
    {
      question: "要继续哪个任务？",
      question_kind: "select_task",
      choices: [
        { task_id: "t-1", state: "DONE", description: "做一个 2x2 时钟", failure_summary: "" },
        { task_id: "t-2", state: "FAILED", description: "做一个日历", failure_summary: "MODEL_ERROR" },
        "旧字符串选项",
      ],
    },
    "ask-x",
  );
  assert.equal(view.questionKind, "select_task");
  assert.equal(view.taskChoices.length, 2);
  assert.equal(view.taskChoices[0].taskId, "t-1");
  assert.equal(view.taskChoices[1].failureSummary, "MODEL_ERROR");
  assert.deepEqual(view.options, ["旧字符串选项"]); // 字符串条目维持旧语义
  assert.equal(view.attachmentChoices.length, 0);
});

test("askUserView：attachment_role 逐附件条目解析（sniffed 先验+角色选项）", () => {
  const view = askUserView(
    {
      question: "附件用途？",
      question_kind: "attachment_role",
      choices: [
        {
          attachment_id: "a1",
          kind: "text",
          mime: "text/css",
          sniffed_role: "style_reference",
          options: ["data_source", "style_reference", "config", "ignore"],
        },
      ],
    },
    "ask-y",
  );
  assert.equal(view.questionKind, "attachment_role");
  assert.equal(view.attachmentChoices.length, 1);
  assert.equal(view.attachmentChoices[0].sniffedRole, "style_reference");
  assert.deepEqual(view.attachmentChoices[0].options, [
    "data_source",
    "style_reference",
    "config",
    "ignore",
  ]);
  assert.equal(view.taskChoices.length, 0);
});

test("askUserView：旧形状载荷（无 question_kind）零回归", () => {
  const view = askUserView({ question: "缺 grid", choices: ["2x2", "4x4"] }, "ask-z");
  assert.equal(view.questionKind, "");
  assert.deepEqual(view.options, ["2x2", "4x4"]);
  assert.equal(view.taskChoices.length, 0);
  assert.equal(view.attachmentChoices.length, 0);
});
