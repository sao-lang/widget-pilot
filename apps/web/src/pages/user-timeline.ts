/**
 * C 端用户视图翻译层（拷问修复：内部事件流不得直出 C 端）。
 *
 * 设计依据：M14「状态可解释」的正确形态 = 把 Agent 内部事件**翻译成用户语言**
 * 的进度反馈；guard/routing/seq/kind/runId 等内部术语与调试字段一律不露——
 * 内部排障视图归 M18 链路追踪页（?traceId=，运维面）。纯函数、零 DOM 依赖。
 */
import type { AgentEventLike } from "../state/session-view.ts";

/** 用户进度条目的呈现色调。 */
export type UserTone = "info" | "ok" | "warn" | "error";

/** 翻译后的一条用户可见进度。 */
export interface UserStep {
  /** 稳定 key（事件 seq），供 React 列表复用。 */
  key: string;
  tone: UserTone;
  /** 用户语言标题（绝不含 guard/routing/seq/kind 等内部词）。 */
  title: string;
  /** 补充说明（可选）。 */
  detail?: string;
  /** 带交互的原始事件（澄清卡/规格询问由页面渲染）。 */
  raw?: AgentEventLike;
}

/** 四步进度指示器阶段：0 理解 → 1 生成 → 2 校验 → 3 完成。 */
export type ProgressStage = 0 | 1 | 2 | 3;

const STAGE_TITLES = ["理解需求", "生成控件", "安全校验", "完成"] as const;

export function stageTitle(stage: ProgressStage): string {
  return STAGE_TITLES[stage];
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * 事件流 → 用户可见进度序列。
 *
 * 翻译规则：
 * - reasoning / routing / run / cost / checkpoint / spec / code / attachment /
 *   artifact 等内部事件 → 不出条目（它们只参与进度阶段推断）；
 * - plan → 「正在规划生成步骤」；guard/validation 通过 → 「安全校验通过」；
 * - notice → 提示文案翻译（spec_missing 由页面按 raw 渲染规格卡）；
 * - error/interrupted/done → 终态条目（reasonCodeText 文案）；
 * - ask_user → 保留 raw 供澄清卡渲染；
 * - 未知 kind → 静默忽略（绝不渲染调试灰块）。
 */
export function userSteps(events: AgentEventLike[]): UserStep[] {
  const out: UserStep[] = [];
  let repairCount = 0;
  for (const event of events) {
    const payload = asRecord(event.payload);
    const key = `step-${event.seq}`;
    switch (event.kind) {
      case "plan": {
        out.push({ key, tone: "info", title: "正在规划生成步骤…" });
        break;
      }
      case "guard":
      case "validation": {
        if (event.kind === "validation") {
          repairCount += 1;
          out.push({
            key,
            tone: "info",
            title: `自动修正中（第 ${repairCount} 次）…`,
          });
          break;
        }
        const passed = payload?.["passed"] === true;
        out.push(
          passed
            ? { key, tone: "ok", title: "安全校验通过" }
            : { key, tone: "error", title: "安全校验未通过" },
        );
        break;
      }
      case "sandbox": {
        const passed = payload?.["passed"] === true;
        out.push(
          passed
            ? { key, tone: "ok", title: "模拟运行测试通过" }
            : { key, tone: "warn", title: "模拟运行测试未通过，正在修正" },
        );
        break;
      }
      case "notice": {
        const message =
          typeof payload?.["message"] === "string" && payload["message"] !== ""
            ? payload["message"]
            : typeof payload?.["clarify_hint"] === "string"
              ? payload["clarify_hint"]
              : "";
        const hasSpecMissing =
          typeof payload?.["spec_missing"] === "object" && payload["spec_missing"] !== null;
        if (hasSpecMissing) {
          out.push({ key, tone: "warn", title: "还需要确认控件规格", raw: event });
        } else if (message !== "") {
          out.push({ key, tone: "info", title: message });
        }
        break;
      }
      case "ask_user": {
        out.push({ key, tone: "warn", title: "需要你补充信息", raw: event });
        break;
      }
      case "interrupted": {
        out.push({ key, tone: "warn", title: "已暂停，可随时从断点继续" });
        break;
      }
      case "error": {
        out.push({ key, tone: "error", title: "生成未成功，可调整后重试" });
        break;
      }
      case "done": {
        out.push({ key, tone: "ok", title: "生成完成 🎉" });
        break;
      }
      default:
        // reasoning/routing/run/cost/checkpoint/spec/code/artifact/attachment 与
        // 未知 kind：内部事件，C 端一律不出条目
        break;
    }
  }
  return out;
}

/**
 * 四步进度阶段推断（渲染进度指示器用）。
 *
 * 规则：终态 done → 3（完成）；error → 2（校验态，失败以色调区分）；
 * 有 sandbox/guard/validation → 2；有 plan/routing/code/spec → 1；
 * 其余（仅 reasoning/无事件）→ 0（理解中）。
 */
export function progressStage(events: AgentEventLike[]): ProgressStage {
  let stage: ProgressStage = 0;
  for (const event of events) {
    switch (event.kind) {
      case "done":
        return 3;
      case "sandbox":
      case "guard":
      case "validation":
        stage = Math.max(stage, 2) as ProgressStage;
        break;
      case "plan":
      case "routing":
      case "code":
      case "spec":
        stage = Math.max(stage, 1) as ProgressStage;
        break;
      default:
        break;
    }
  }
  return stage;
}

/** 会话状态 → 用户可见的状态徽章文案（C 端不出现内部枚举）。 */
export function stateBadgeText(state: string): string {
  switch (state) {
    case "DRAFT":
      return "待描述";
    case "RUNNING":
      return "生成中";
    case "PAUSED":
      return "已暂停";
    case "AWAITING_INPUT":
      return "等待你补充";
    case "VALIDATING":
      return "校验中";
    case "COMPLETED":
      return "已完成";
    case "FAILED":
      return "生成未成功";
    case "CANCELLED":
      return "已取消";
    default:
      return "";
  }
}
