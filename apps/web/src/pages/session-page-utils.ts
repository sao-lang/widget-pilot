/**
 * M14 §6.3 会话页纯函数工具（零 DOM、零 React、零组件库依赖）。
 *
 * 独立成 .ts 文件的原因：SessionPage.tsx 含 JSX 且 import antd-mobile，
 * node:test（--experimental-strip-types）无法解析 JSX，测试只能加载本文件。
 *
 * - terminalReasonCode：兼容 {terminal:{reason_code}} 嵌套（run.py 终态帧）
 *   与扁平 {code}（validate_chain error 帧）两种 payload 形状
 * - reasonCodeText：17 个 ReasonCode 的中文文案（无裸「失败」）
 * - nextReconnectDelay：指数退避 1s/2s/4s，封顶 8s
 * - accumulateCodePatch：code 事件 patch 文本累积（右轨折叠面板）
 * - askUserView：ask_user payload 防御式归一（run.py 只发 {question}，
 *   dispatcher_events.py 发 {question, choices, missing_slots, ...}）
 */

/** 终态原因码 → 中文文案（packages/contracts/enums.py ReasonCode 17 码全覆盖）。 */
const REASON_TEXTS: Record<string, string> = {
  INPUT_INVALID: "输入不完整或不合规，请检查后重新提交",
  INTENT_OUT_OF_SCOPE: "需求超出控件生成范围，请调整描述",
  GUARD_INPUT_HIT: "描述命中安全护栏，请修改表述后重试",
  GUARD_OUTPUT_HIT: "生成结果未通过安全护栏，已按策略拦截",
  SPEC_CONFLICT: "规格存在冲突（如尺寸与特性不兼容），请调整后重试",
  CAPABILITY_DENIED: "所需能力未开通或无权限，请更换需求或联系管理员",
  CONTRACT_MISMATCH: "生成结果与契约不符，已终止本次执行",
  COMPILE_FAILED: "控件代码未能通过编译，可尝试改写描述",
  SANDBOX_TEST_FAILED: "沙箱自检未通过，产物已隔离，可改写描述重试",
  RETRY_EXHAUSTED: "自动重试次数已用尽，请修改描述后重试",
  BUDGET_EXHAUSTED: "预算额度已用尽，请明日再试或联系管理员",
  SANDBOX_UNAVAILABLE: "沙箱服务暂不可用，请稍后重试",
  HUMAN_REQUIRED: "该需求需要人工介入处理，请等待管理员跟进",
  MODEL_ERROR: "模型服务异常，请稍后重试",
  SPEC_MISSING: "需求缺少必要规格（如尺寸），请补充后重新提交",
  CLARIFICATION_REQUIRED: "需要补充信息，请回答页面中的澄清问题",
  CLARIFICATION_LIMIT: "澄清次数已达上限，请把需求一次性描述完整",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * 从 error / interrupted / done 事件 payload 中提取终态原因码。
 *
 * Args:
 *   payload: 服务端事件 payload（当 unknown 防御式读取）。
 *
 * Returns:
 *   原因码字符串；无法提取时返回 null（调用方回退展示 kind+seq）。
 */
export function terminalReasonCode(payload: unknown): string | null {
  if (!isRecord(payload)) return null;
  // 形状一（run.py / dispatcher_events.py 终态帧）：{terminal: {reason_code, ...}}
  const terminal = payload["terminal"];
  if (isRecord(terminal)) {
    const nested = terminal["reason_code"];
    if (typeof nested === "string" && nested !== "") return nested;
    // done 终态无 reason_code，属正常成功路径
    return null;
  }
  // 形状二（validate_chain error 帧）：{code, evidenceRef}
  const flat = payload["code"];
  if (typeof flat === "string" && flat !== "") return flat;
  // 形状三（interrupted 帧）：{reason_code}
  const reason = payload["reason_code"];
  if (typeof reason === "string" && reason !== "") return reason;
  return null;
}

/**
 * 原因码 → 中文文案。未知码回退为「未知原因（<code>）」，绝不裸展示「失败」。
 *
 * Args:
 *   code: ReasonCode 字符串；允许 null/undefined。
 *
 * Returns:
 *   面向用户的中文说明。
 */
export function reasonCodeText(code: string | null | undefined): string {
  if (code === null || code === undefined || code === "") {
    return "原因未知，请查看证据链了解详情";
  }
  return REASON_TEXTS[code] ?? `未知原因（${code}），请查看证据链了解详情`;
}

/**
 * 第 attempt 次重连的等待毫秒数：1s / 2s / 4s 指数退避，封顶 8s。
 *
 * Args:
 *   attempt: 重连尝试序号（从 1 开始）。
 *
 * Returns:
 *   等待毫秒数；attempt < 1 时按 1 处理。
 */
export function nextReconnectDelay(attempt: number): number {
  const n = Math.max(1, Math.floor(attempt));
  return Math.min(1000 * 2 ** (n - 1), 8000);
}

/**
 * 累积 code 事件 patch 文本（右轨折叠面板）。
 *
 * Args:
 *   prev: 已累积文本。
 *   payload: code 事件 payload（patch/text/code 任一字符串字段）。
 *
 * Returns:
 *   累积后的新文本；payload 无字符串字段时原样返回。
 */
export function accumulateCodePatch(prev: string, payload: unknown): string {
  if (!isRecord(payload)) return prev;
  for (const key of ["patch", "text", "code"]) {
    const v = payload[key];
    if (typeof v === "string" && v !== "") {
      return prev === "" ? v : `${prev}\n${v}`;
    }
  }
  return prev;
}

/** ask_user 防御式归一后的视图（供澄清卡渲染与测试断言）。 */
/** 选任务澄清卡的任务条目（ADR-028 目标11：任务卡片含状态+失败摘要）。 */
export interface AskTaskChoice {
  taskId: string;
  state: string;
  description: string;
  failureSummary: string;
}

/** 附件角色澄清卡条目（ADR-028 目标8：逐附件确认）。 */
export interface AskAttachmentChoice {
  attachmentId: string;
  kind: string;
  mime: string;
  sniffedRole: string | null;
  options: string[];
}

export interface AskUserView {
  /** 服务端未下发 question_id 时由调用方用 seq 合成（ClarificationReq 只作过程标识）。 */
  questionId: string;
  question: string;
  /** 选项按钮候选（run.py 形状无选项 → 空数组走文本输入）。 */
  options: string[];
  /** 澄清种类（slot/target/select_task/attachment_role/…；空=旧载荷）。 */
  questionKind: string;
  /** select_task 澄清的任务卡片（question_kind=select_task 时非空）。 */
  taskChoices: AskTaskChoice[];
  /** attachment_role 澄清的逐附件条目（question_kind=attachment_role 时非空）。 */
  attachmentChoices: AskAttachmentChoice[];
  /** 是否允许文本输入（缺省允许）。 */
  allowText: boolean;
  clarifyCount: number | null;
  clarifyLimit: number | null;
}

/**
 * ask_user payload → 澄清卡视图（两种服务端形状兼容，字段缺失全兜底）。
 *
 * Args:
 *   payload: ask_user 事件 payload。
 *   fallbackQuestionId: 服务端未带 question_id 时的合成值（如 `ask-<seq>`）。
 *
 * Returns:
 *   AskUserView；payload 非对象时返回仅含合成 id 的空问题视图。
 */
export function askUserView(payload: unknown, fallbackQuestionId: string): AskUserView {
  if (!isRecord(payload)) {
    return {
      questionId: fallbackQuestionId,
      question: "",
      options: [],
      questionKind: "",
      taskChoices: [],
      attachmentChoices: [],
      allowText: true,
      clarifyCount: null,
      clarifyLimit: null,
    };
  }
  // 选项：兼容 options（任务书）与 choices（dispatcher_events.py 实际字段）。
  // ADR-028 目标11：choices 条目可为对象——任务卡片（select_task）或附件
  // 角色（attachment_role）；字符串条目维持旧语义。
  const rawOptions = Array.isArray(payload["options"])
    ? payload["options"]
    : Array.isArray(payload["choices"])
      ? payload["choices"]
      : [];
  const options: string[] = [];
  const taskChoices: AskTaskChoice[] = [];
  const attachmentChoices: AskAttachmentChoice[] = [];
  for (const v of rawOptions) {
    if (typeof v === "string" && v !== "") {
      options.push(v);
      continue;
    }
    if (isRecord(v) && typeof v["task_id"] === "string" && v["task_id"] !== "") {
      taskChoices.push({
        taskId: v["task_id"],
        state: typeof v["state"] === "string" ? v["state"] : "",
        description: typeof v["description"] === "string" ? v["description"] : "",
        failureSummary:
          typeof v["failure_summary"] === "string" ? v["failure_summary"] : "",
      });
      continue;
    }
    if (isRecord(v) && typeof v["attachment_id"] === "string" && v["attachment_id"] !== "") {
      attachmentChoices.push({
        attachmentId: v["attachment_id"],
        kind: typeof v["kind"] === "string" ? v["kind"] : "",
        mime: typeof v["mime"] === "string" ? v["mime"] : "",
        sniffedRole:
          typeof v["sniffed_role"] === "string" && v["sniffed_role"] !== ""
            ? v["sniffed_role"]
            : null,
        options: Array.isArray(v["options"])
          ? v["options"].filter((o): o is string => typeof o === "string" && o !== "")
          : [],
      });
    }
  }
  const count = typeof payload["clarify_count"] === "number" ? payload["clarify_count"] : null;
  const limit = typeof payload["clarify_limit"] === "number" ? payload["clarify_limit"] : null;
  return {
    questionId:
      typeof payload["question_id"] === "string" && payload["question_id"] !== ""
        ? payload["question_id"]
        : fallbackQuestionId,
    question: typeof payload["question"] === "string" ? payload["question"] : "",
    options,
    questionKind: typeof payload["question_kind"] === "string" ? payload["question_kind"] : "",
    taskChoices,
    attachmentChoices,
    allowText: payload["allow_text"] === undefined ? true : payload["allow_text"] === true,
    clarifyCount: count,
    clarifyLimit: limit,
  };
}
