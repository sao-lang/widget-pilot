/**
 * M14 §6.3 生成会话页（用户与 Agent 交互的唯一主界面，移动端单列布局）。
 *
 * 七区域（Card 分隔）：
 * ① 顶部状态条：state/grid/runId/lastSeq/checkpointRev/成本 + 一键复制证据链
 * ② 输入区：描述 TextArea + 可选 grid Selector + 提交（202 已受理 ≠ 完成）
 * ③ 事件时间线：按 seq 升序渲染事件块（plan/guard/notice/routing/终态…）
 * ④ 澄清卡：ask_user 选项/文本回答 + notice.spec_missing 规格点选
 * ⑤ 控制条：RUNNING 停止 / PAUSED 继续 / 终态前取消（取消不乐观切态）
 * ⑥ 多轮/编辑：历史轮次列表 + TurnBranchPanel（编辑重生成 + 分支切换）
 * ⑦ 代码/产物双轨（简化右轨）：code patch 累积折叠面板 + 查看产物入口
 *
 * 纯函数在 session-page-utils.ts（node:test 可加载）；本组件只管 UI 与 IO。
 * 纪律：202 ≠ 成功；不可逆操作（取消/编辑/切分支）不乐观更新，等事件/快照确认。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, NavBar, Selector, Tag, TextArea, Toast } from "antd-mobile";

import ReasoningPanel from "../components/ReasoningPanel.tsx";
import TurnBranchPanel, { type BranchInfo } from "../components/TurnBranchPanel.tsx";
import { ApiError, apiFetch, apiPost } from "../lib/apiClient.ts";
import { useEventStream } from "../lib/useEventStream.ts";
import type { AgentEventLike } from "../state/session-view.ts";
import { useUiStore } from "../state/ui-store.ts";
import {
  accumulateCodePatch,
  askUserView,
  reasonCodeText,
  terminalReasonCode,
} from "./session-page-utils.ts";

/** 可选 grid 规格（packages/contracts/enums.py GridSpec 值域）。 */
const GRID_OPTIONS = [
  "2x1", "1x2", "2x2", "2x3", "2x4", "3x2", "4x2", "4x3", "4x4", "5x3",
] as const;

/** 允许提交描述的会话状态（多轮：COMPLETED 可再次提交，ADR-009）。 */
const SUBMITTABLE_STATES = new Set(["DRAFT", "AWAITING_INPUT", "PAUSED", "COMPLETED"]);

/** 终态集合（取消入口在此隐藏）。 */
const TERMINAL_STATES = new Set(["COMPLETED", "FAILED", "CANCELLED"]);

interface TurnRow {
  id: string;
  turn_index: number;
  user_intent: string;
  state: string;
}

/** 统一错误提示（ApiError 带 traceId/evidenceRef 时一并列出，便于反馈）。 */
function toastError(err: unknown): void {
  const message = err instanceof Error ? err.message : "请求失败，请稍后重试";
  const traceId = err instanceof ApiError && err.traceId !== "" ? err.traceId : null;
  Toast.show({ content: traceId ? `${message}（traceId: ${traceId}）` : message });
}

/** 防御式读取 payload 记录形状。 */
function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/* ---------------- 区域 ③：事件块渲染（无业务纯逻辑，只做展示） ---------------- */

/** plan 事件：折叠步骤条（payload {steps: string[]}）。 */
function PlanBlock({ event }: { event: AgentEventLike }) {
  const [open, setOpen] = useState(false);
  const payload = asRecord(event.payload);
  const steps = Array.isArray(payload?.["steps"])
    ? payload["steps"].filter((s): s is string => typeof s === "string")
    : [];
  return (
    <div data-kind="plan" style={{ padding: "6px 0" }}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        style={{ background: "none", border: "none", padding: 0, color: "#1677ff" }}
      >
        执行计划（{steps.length} 步）{open ? "▲" : "▼"}
      </button>
      {open && (
        <ol style={{ margin: "6px 0 0", paddingLeft: 20, fontSize: 13, color: "#555" }}>
          {steps.map((step, i) => (
            <li key={i}>{step}</li>
          ))}
        </ol>
      )}
    </div>
  );
}

/** guard / validation 事件：分步清单 + passed 着色。 */
function CheckBlock({ event }: { event: AgentEventLike }) {
  const payload = asRecord(event.payload);
  const passed = payload?.["passed"] === true;
  const stage = typeof payload?.["stage"] === "string" ? payload["stage"] : "";
  const hits = Array.isArray(payload?.["hits"]) ? payload["hits"] : [];
  return (
    <div data-kind={event.kind} style={{ padding: "6px 0" }}>
      <Tag color={passed ? "success" : "danger"}>{passed ? "通过" : "未通过"}</Tag>{" "}
      <span style={{ fontSize: 13 }}>
        {event.kind === "guard" ? `护栏${stage ? `·${stage}` : ""}` : "校验"}
        {hits.length > 0 && `（命中 ${hits.length} 条）`}
      </span>
    </div>
  );
}

/** notice 事件：提示条（message/clarify_hint；spec_missing 规格卡在区域 ④ 单独渲染）。 */
function NoticeBlock({ event }: { event: AgentEventLike }) {
  const payload = asRecord(event.payload);
  const message =
    typeof payload?.["message"] === "string" && payload["message"] !== ""
      ? payload["message"]
      : typeof payload?.["clarify_hint"] === "string"
        ? payload["clarify_hint"]
        : "收到一条提示";
  return (
    <div
      data-kind="notice"
      style={{
        padding: "8px 10px",
        background: "#fff7e6",
        borderLeft: "3px solid #faad14",
        fontSize: 13,
      }}
    >
      {message}
    </div>
  );
}

/** routing 事件：模型档位等小标签。 */
function RoutingBlock({ event }: { event: AgentEventLike }) {
  const payload = asRecord(event.payload);
  const tier = typeof payload?.["model_tier"] === "string" ? payload["model_tier"] : "";
  const widgetType =
    typeof payload?.["widget_type"] === "string" ? payload["widget_type"] : "";
  return (
    <div data-kind="routing" style={{ padding: "4px 0" }}>
      <Tag color="primary">路由</Tag>
      {tier !== "" && <Tag>{tier}</Tag>}
      {widgetType !== "" && <Tag>{widgetType}</Tag>}
    </div>
  );
}

/** run 事件：runId/phase 小标签（当前管线可能不发，留默认渲染分支）。 */
function RunBlock({ event }: { event: AgentEventLike }) {
  const payload = asRecord(event.payload);
  const runId =
    typeof payload?.["runId"] === "string"
      ? payload["runId"]
      : typeof payload?.["run_id"] === "string"
        ? payload["run_id"]
        : "";
  const phase = typeof payload?.["phase"] === "string" ? payload["phase"] : "";
  return (
    <div data-kind="run" style={{ padding: "4px 0" }}>
      <Tag color="primary">执行</Tag>
      {runId !== "" && <span style={{ fontSize: 12, color: "#888" }}> {runId}</span>}
      {phase !== "" && <Tag>{phase}</Tag>}
    </div>
  );
}

/** cost / checkpoint / sandbox / spec / attachment / artifact 等其它已知 kind：灰块兜底。 */
function DefaultBlock({ event }: { event: AgentEventLike }) {
  return (
    <div
      data-kind={event.kind}
      data-seq={event.seq}
      style={{ padding: "6px 8px", background: "#f5f5f5", fontSize: 12, color: "#999" }}
    >
      {event.kind} · seq {event.seq}
    </div>
  );
}

/** 单个事件 → 对应渲染分支（未知 payload 落灰块，未知 kind 已被 reducer 丢弃）。 */
function EventBlock({
  event,
  onResume,
  onRetryDescribe,
  onOpenArtifact,
}: {
  event: AgentEventLike;
  onResume: () => void;
  onRetryDescribe: () => void;
  onOpenArtifact: () => void;
}) {
  switch (event.kind) {
    case "plan":
      return <PlanBlock event={event} />;
    case "guard":
    case "validation":
      return <CheckBlock event={event} />;
    case "notice":
      return <NoticeBlock event={event} />;
    case "routing":
      return <RoutingBlock event={event} />;
    case "run":
      return <RunBlock event={event} />;
    case "error":
    case "interrupted":
    case "done":
      return (
        <TerminalBlock
          event={event}
          onResume={onResume}
          onRetryDescribe={onRetryDescribe}
          onOpenArtifact={onOpenArtifact}
        />
      );
    default:
      return <DefaultBlock event={event} />;
  }
}

/** error / interrupted / done 状态块：异常态绝不裸「失败」，中文原因 + 证据 + 动作。 */
function TerminalBlock({
  event,
  onResume,
  onRetryDescribe,
  onOpenArtifact,
}: {
  event: AgentEventLike;
  onResume: () => void;
  onRetryDescribe: () => void;
  onOpenArtifact: () => void;
}) {
  const payload = asRecord(event.payload);
  const code = terminalReasonCode(event.payload);
  // 证据引用：终态帧嵌套 evidence_ref / error 帧扁平 evidenceRef / 快照级 ref
  const evidence =
    typeof payload?.["terminal"] === "object" && payload["terminal"] !== null
      ? (payload["terminal"] as Record<string, unknown>)["evidence_ref"]
      : payload?.["evidenceRef"];
  const bundle =
    typeof payload?.["terminal"] === "object" && payload["terminal"] !== null
      ? (payload["terminal"] as Record<string, unknown>)["bundle_ref"]
      : payload?.["bundle_id"];

  const copyEvidence = async () => {
    try {
      await navigator.clipboard.writeText(String(evidence ?? ""));
      Toast.show({ content: "证据引用已复制" });
    } catch {
      Toast.show({ content: "复制失败，请手动选择文本" });
    }
  };

  if (event.kind === "done") {
    return (
      <div
        data-kind="done"
        style={{ padding: "10px", background: "#f6ffed", borderLeft: "3px solid #52c41a" }}
      >
        <strong>生成完成</strong>
        {(typeof bundle === "string" && bundle !== "") ||
        (typeof payload?.["bundle_id"] === "string" && payload["bundle_id"] !== "") ? (
          <Button size="mini" fill="outline" style={{ marginLeft: 8 }} onClick={onOpenArtifact}>
            查看产物
          </Button>
        ) : null}
      </div>
    );
  }

  const isInterrupted = event.kind === "interrupted";
  return (
    <div
      data-kind={event.kind}
      style={{
        padding: 10,
        background: isInterrupted ? "#fffbe6" : "#fff2f0",
        borderLeft: `3px solid ${isInterrupted ? "#faad14" : "#ff4d4f"}`,
      }}
    >
      <div style={{ fontWeight: 600, marginBottom: 4 }}>
        {isInterrupted ? "执行已暂停" : "执行终止"}
      </div>
      <div style={{ fontSize: 13, color: "#555", marginBottom: 6 }}>
        {reasonCodeText(code)}
        {code !== null && <code style={{ marginLeft: 6, fontSize: 12 }}>{code}</code>}
      </div>
      {typeof evidence === "string" && evidence !== "" && (
        <div style={{ fontSize: 12, marginBottom: 6 }}>
          <button
            type="button"
            onClick={copyEvidence}
            style={{ background: "none", border: "none", padding: 0, color: "#1677ff" }}
          >
            查看证据
          </button>
          <code style={{ marginLeft: 8, color: "#999" }}>{evidence}</code>
        </div>
      )}
      <div style={{ display: "flex", gap: 8 }}>
        {/* 「从断点继续」仅 interrupted 可用：错误终态无断点，resume 必 409，不误导 */}
        {isInterrupted && (
          <Button size="mini" color="primary" fill="outline" onClick={onResume}>
            从断点继续
          </Button>
        )}
        <Button size="mini" fill="outline" onClick={onRetryDescribe}>
          改描述重试
        </Button>
      </div>
    </div>
  );
}

/** 澄清卡（区域 ④）：ask_user 事件 → 选项按钮 / 文本输入 + 剩余次数。 */
function ClarifyCard({
  event,
  answered,
  busy,
  onAnswer,
}: {
  event: AgentEventLike;
  answered: boolean;
  busy: boolean;
  onAnswer: (questionId: string, answer: string) => void;
}) {
  const av = askUserView(event.payload, `ask-${event.seq}`);
  const [text, setText] = useState("");
  if (answered) {
    return (
      <div data-kind="ask_user" style={{ padding: "6px 0", color: "#999", fontSize: 13 }}>
        澄清问题已回答：{av.question}
      </div>
    );
  }
  return (
    <div
      data-kind="ask_user"
      style={{ padding: 10, background: "#e6f4ff", borderRadius: 8, margin: "6px 0" }}
    >
      <div style={{ fontWeight: 600, marginBottom: 6 }}>需要你补充信息</div>
      <div style={{ fontSize: 14, marginBottom: 8 }}>{av.question}</div>
      {av.options.map((option) => (
        <Button
          key={option}
          size="mini"
          fill="outline"
          disabled={busy}
          style={{ marginRight: 8, marginBottom: 6 }}
          onClick={() => onAnswer(av.questionId, option)}
        >
          {option}
        </Button>
      ))}
      {av.allowText && (
        <div style={{ display: "flex", gap: 8, marginTop: av.options.length > 0 ? 4 : 0 }}>
          <TextArea
            placeholder="或输入文字回答"
            value={text}
            onChange={setText}
            maxLength={200}
            style={{ flex: 1, background: "#fff" }}
          />
          <Button
            size="mini"
            color="primary"
            disabled={busy || text.trim() === ""}
            onClick={() => onAnswer(av.questionId, text.trim())}
          >
            提交
          </Button>
        </div>
      )}
      {av.clarifyCount !== null && av.clarifyLimit !== null && (
        <div style={{ fontSize: 12, color: "#888", marginTop: 6 }}>
          剩余澄清次数：{Math.max(0, av.clarifyLimit - av.clarifyCount)}
        </div>
      )}
    </div>
  );
}

/* ---------------- 主组件 ---------------- */

export default function SessionPage({ sessionId }: { sessionId: string }) {
  const stream = useEventStream(sessionId);
  const { view, snapshot, connection, truncated, hasMore, frameError } = stream;
  const draft = useUiStore((s) => s.draft);
  const setDraft = useUiStore((s) => s.setDraft);

  // 输入区 / 受理指示
  const [gridDraft, setGridDraft] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [pendingRun, setPendingRun] = useState(false); // 202 后的受理指示（非乐观切态）
  const submitBaselineSeqRef = useRef(0);
  const inputRef = useRef<HTMLDivElement | null>(null);

  // 控制条 / 澄清 / 多轮
  const [busyControl, setBusyControl] = useState(false);
  const [clarifyingId, setClarifyingId] = useState<string | null>(null);
  const [answeredQuestions, setAnsweredQuestions] = useState<Set<string>>(new Set());
  const [branches, setBranches] = useState<BranchInfo[]>([]);
  const [turns, setTurns] = useState<TurnRow[]>([]);
  const [selectedTurnId, setSelectedTurnId] = useState<string | null>(null);

  // 代码右轨折叠面板（面板开合走 ui-store）
  const codeOpen = useUiStore((s) => s.panels["session-code"] ?? false);
  const toggleCodePanel = useUiStore((s) => s.togglePanel);

  // 上滑历史：滚动容器 + 顶部哨兵
  const listRef = useRef<HTMLDivElement | null>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);

  const sessionState = snapshot?.state ?? (pendingRun ? "RUNNING" : "");
  const canSubmit = SUBMITTABLE_STATES.has(sessionState) && draft.trim() !== "";
  // 快照级异常（O15 用户可见面）：终态/挂起且带原因码时展示异常卡；
  // 事件流里已有 error/interrupted 终态块时不重复展示（TerminalBlock 优先）。
  const hasStreamTerminal = view.events.some(
    (e) => e.kind === "error" || e.kind === "interrupted",
  );
  const snapshotReason = typeof snapshot?.reason_code === "string" && snapshot.reason_code !== ""
    ? snapshot.reason_code
    : null;
  const snapshotEvidence =
    typeof snapshot?.evidence_ref === "string" && snapshot.evidence_ref !== ""
      ? snapshot.evidence_ref
      : null;
  const hasSnapshotAbnormal =
    !hasStreamTerminal &&
    snapshotReason !== null &&
    (sessionState === "FAILED" || sessionState === "AWAITING_INPUT");

  /* ---- 从事件流防御式派生展示数据（useMemo，渲染期不做 IO） ---- */

  const derived = useMemo(() => {
    let runId = "";
    let bundleRef = "";
    let codeText = "";
    let lastErrorEvent: AgentEventLike | null = null;
    let lastAskUser: AgentEventLike | null = null;
    let specMissingNotice: AgentEventLike | null = null;
    let costEntries: [string, unknown][] = [];
    let checkpointRevFromEvent: number | null = null;
    for (const event of view.events) {
      const payload = asRecord(event.payload);
      switch (event.kind) {
        case "run": {
          const rid = payload?.["runId"] ?? payload?.["run_id"];
          if (typeof rid === "string") runId = rid;
          break;
        }
        case "cost": {
          const used = payload?.["budget_used"];
          if (typeof used === "object" && used !== null) {
            costEntries = Object.entries(used as Record<string, unknown>);
          }
          break;
        }
        case "checkpoint": {
          const rev = payload?.["rev"];
          if (typeof rev === "number") checkpointRevFromEvent = rev;
          break;
        }
        case "code":
          codeText = accumulateCodePatch(codeText, event.payload);
          break;
        case "error":
        case "interrupted":
          lastErrorEvent = event;
          break;
        case "ask_user":
          lastAskUser = event;
          break;
        case "notice": {
          const missing = payload?.["spec_missing"];
          if (
            typeof missing === "object" && missing !== null &&
            Array.isArray((missing as Record<string, unknown>)["suggest_grid"])
          ) {
            specMissingNotice = event;
          }
          break;
        }
        case "artifact": {
          const ref = payload?.["bundle_id"] ?? payload?.["bundle_ref"];
          if (typeof ref === "string") bundleRef = ref;
          break;
        }
        case "done": {
          const terminal = asRecord(payload?.["terminal"]);
          const ref = terminal?.["bundle_ref"] ?? payload?.["bundle_id"];
          if (typeof ref === "string") bundleRef = ref;
          break;
        }
        default:
          break;
      }
    }
    return {
      runId,
      bundleRef,
      codeText,
      lastErrorEvent,
      lastAskUser,
      specMissingNotice,
      costEntries,
      checkpointRevFromEvent,
    };
  }, [view.events]);

  // 202 响应带回 runId（多轮 ADR-009：服务端分配新 run_id）
  const [submittedRunId, setSubmittedRunId] = useState("");
  const effectiveRunId = derived.runId || submittedRunId;

  // 产物引用：事件流 done/artifact 帧优先，快照 bundle_ref 兜底
  const effectiveBundleRef = derived.bundleRef || snapshot?.bundle_ref || "";
  const checkpointRev = snapshot?.checkpoint_rev ?? derived.checkpointRevFromEvent;

  /* ---- IO 动作（全部显式等待响应，不乐观切换不可逆状态） ---- */

  /** 提交描述：202 已受理 → 清空草稿、切等待指示、重连 SSE 收事件。 */
  const submit = useCallback(async () => {
    if (!canSubmit || submitting) return;
    setSubmitting(true);
    try {
      const resp = await apiPost<{ runId?: unknown; state?: unknown }>(
        `/api/sessions/${encodeURIComponent(sessionId)}/messages`,
        { description: draft.trim(), grid: gridDraft === null ? undefined : gridDraft },
      );
      // 202 ≠ 成功：绝不显示「完成」，只标记受理并等待事件流
      Toast.show({ content: "已受理，等待执行" });
      setSubmittedRunId(typeof resp?.runId === "string" ? resp.runId : "");
      submitBaselineSeqRef.current = view.lastSeq;
      setPendingRun(true);
      setDraft("");
      stream.reconnect();
    } catch (err) {
      toastError(err);
    } finally {
      setSubmitting(false);
    }
  }, [canSubmit, submitting, sessionId, draft, gridDraft, view.lastSeq, setDraft, stream]);

  // 首个新事件到达即撤掉受理指示（真实 run 事件接管状态展示）
  useEffect(() => {
    if (pendingRun && view.lastSeq > submitBaselineSeqRef.current) {
      setPendingRun(false);
    }
  }, [pendingRun, view.lastSeq]);

  /** RUNNING → 停止：SSE 断开（reconnect 触发 abort）+ POST interrupt（幂等）。 */
  const stop = useCallback(async () => {
    if (busyControl) return;
    setBusyControl(true);
    try {
      await apiPost(`/api/sessions/${encodeURIComponent(sessionId)}/interrupt`);
      Toast.show({ content: "已请求停止，等待确认" });
      stream.reconnect();
    } catch (err) {
      toastError(err);
    } finally {
      setBusyControl(false);
    }
  }, [busyControl, sessionId, stream]);

  /** PAUSED → 继续：POST resume 后以 checkpoint 后 last_seq 重连 SSE。 */
  const resume = useCallback(async () => {
    if (busyControl) return;
    setBusyControl(true);
    try {
      await apiPost(`/api/sessions/${encodeURIComponent(sessionId)}/resume`);
      Toast.show({ content: "已从断点继续" });
      stream.reconnect();
    } catch (err) {
      toastError(err);
    } finally {
      setBusyControl(false);
    }
  }, [busyControl, sessionId, stream]);

  /** 非终态 → 取消：POST cancel 不乐观切态，全量刷新等快照确认。 */
  const cancel = useCallback(async () => {
    if (busyControl) return;
    setBusyControl(true);
    try {
      await apiPost(`/api/sessions/${encodeURIComponent(sessionId)}/cancel`);
      Toast.show({ content: "已请求取消" });
      stream.refresh();
    } catch (err) {
      toastError(err);
    } finally {
      setBusyControl(false);
    }
  }, [busyControl, sessionId, stream]);

  /** 回答澄清：POST clarifications（202）→ 标记已答 → 重连接收续跑事件。 */
  const answerClarification = useCallback(
    async (questionId: string, answer: string) => {
      if (clarifyingId !== null) return; // 提交一次即进入等待态
      setClarifyingId(questionId);
      try {
        await apiPost(`/api/sessions/${encodeURIComponent(sessionId)}/clarifications`, {
          question_id: questionId,
          answer,
        });
        setAnsweredQuestions((prev) => new Set(prev).add(questionId));
        Toast.show({ content: "回答已提交" });
        stream.reconnect();
      } catch (err) {
        toastError(err);
      } finally {
        setClarifyingId(null);
      }
    },
    [clarifyingId, sessionId, stream],
  );

  /** notice.spec_missing 规格建议：一次点选填入输入区 grid，等用户确认描述后重新提交。 */
  const pickSuggestedGrid = useCallback(
    (grid: string) => {
      setGridDraft(grid);
      Toast.show({ content: `已选择规格 ${grid}，请确认描述后重新提交` });
    },
    [],
  );

  /** 历史轮次与分支（task_id=session 锚点，ADR-012 D4；404 = 无历史轮次）。 */
  const loadBranches = useCallback(async () => {
    try {
      const b = await apiFetch<{ branches?: BranchInfo[] }>(
        `/api/tasks/${encodeURIComponent(sessionId)}/branches`,
      );
      setBranches(Array.isArray(b?.branches) ? b.branches : []);
    } catch {
      setBranches([]);
    }
    try {
      const t = await apiFetch<{ turns?: TurnRow[] }>(
        `/api/tasks/${encodeURIComponent(sessionId)}/turns`,
      );
      setTurns(Array.isArray(t?.turns) ? t.turns : []);
    } catch {
      setTurns([]);
    }
  }, [sessionId]);
  useEffect(() => {
    void loadBranches();
  }, [loadBranches]);

  /** 编辑历史轮次（ADR-012）：POST turns/{id}/edit → 刷新分支/轮次 → 重连收新分支事件。 */
  const editTurn = useCallback(
    async (turnId: string, description: string) => {
      try {
        await apiPost(
          `/api/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/edit`,
          { description },
        );
        Toast.show({ content: "已提交编辑，正在重新生成" });
        setSelectedTurnId(null);
        await loadBranches();
        stream.refresh();
      } catch (err) {
        toastError(err);
      }
    },
    [sessionId, snapshot, loadBranches, stream],
  );

  /** 切换活动分支：POST activate → 全量刷新从该分支事件重放。 */
  const activateBranch = useCallback(
    async (branchId: string) => {
      // 真实 task 锚点（拷问修复同 loadBranches）：session_id ≠ task_id
      const snapTasks = Array.isArray(snapshot?.tasks) ? snapshot.tasks : [];
      const anchorTask =
        typeof snapTasks[0]?.["task_id"] === "string"
          ? (snapTasks[0]["task_id"] as string)
          : sessionId;
      try {
        await apiPost(
          `/api/tasks/${encodeURIComponent(anchorTask)}/branches/${encodeURIComponent(branchId)}/activate`,
        );
        await loadBranches();
        stream.refresh();
      } catch (err) {
        toastError(err);
      }
    },
    [sessionId, snapshot, loadBranches, stream],
  );

  /** 一键复制证据链（runId/seq/checkpoint_rev/evidenceRef/sessionId JSON）。 */
  const copyEvidenceChain = useCallback(async () => {
    const evidence = {
      sessionId,
      runId: effectiveRunId,
      seq: view.lastSeq,
      checkpointRev: snapshot?.checkpoint_rev ?? null,
      evidenceRef: snapshot?.evidence_ref ?? null,
      // traceId 控制面未在会话视图下发（仅错误响应携带），置空占位
      traceId: "",
    };
    try {
      await navigator.clipboard.writeText(JSON.stringify(evidence, null, 2));
      Toast.show({ content: "证据链已复制" });
    } catch {
      Toast.show({ content: "复制失败，请手动选择文本" });
    }
  }, [sessionId, effectiveRunId, view.lastSeq, snapshot]);

  /** 查看产物 → 控件墙（App.tsx ?view=widgets 路由）。 */
  const openArtifact = useCallback(() => {
    window.location.search = "?view=widgets";
  }, []);

  /** 异常态「改描述重试」：滚回输入区并聚焦。 */
  const retryDescribe = useCallback(() => {
    inputRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
  }, []);

  /** 上滑历史：prepend 后 scrollTop 差额补偿，视口不跳。 */
  const loadOlderWithCompensation = useCallback(async () => {
    const el = listRef.current;
    const beforeHeight = el?.scrollHeight ?? 0;
    const beforeTop = el?.scrollTop ?? 0;
    const appended = await stream.loadOlder();
    if (!appended) return;
    requestAnimationFrame(() => {
      const el2 = listRef.current;
      if (el2) el2.scrollTop = beforeTop + (el2.scrollHeight - beforeHeight);
    });
  }, [stream]);

  // 顶部哨兵：有更多历史且哨兵进入视口时向前分页
  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!sentinel || !hasMore) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries[0]?.isIntersecting) void loadOlderWithCompensation();
    });
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMore, loadOlderWithCompensation]);

  /* ---- 渲染 ---- */

  const connectionText =
    connection === "live" ? "实时"
      : connection === "connecting" ? "连接中"
        : connection === "done" ? "已结束"
          : connection === "truncated" ? "连接中断"
            : "离线";

  // 规格建议项（notice.spec_missing.suggest_grid）
  const specMissing = asRecord(asRecord(derived.specMissingNotice?.payload)?.["spec_missing"]);
  const suggestGrids = Array.isArray(specMissing?.["suggest_grid"])
    ? specMissing["suggest_grid"].filter((g): g is string => typeof g === "string")
    : [];

  return (
    <main style={{ display: "flex", flexDirection: "column", minHeight: "100dvh" }}>
      <NavBar backArrow={false} style={{ background: "#fff", borderBottom: "1px solid #eee" }}>
        生成会话
      </NavBar>

      {/* ① 顶部状态条 */}
      <section
        aria-label="会话状态"
        style={{ padding: 10, background: "#fff", borderBottom: "1px solid #eee" }}
      >
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
          {sessionState !== "" && (
            <Tag color={TERMINAL_STATES.has(sessionState) ? "default" : "primary"}>
              {sessionState}
            </Tag>
          )}
          {pendingRun && <Tag color="warning">已受理·等待事件</Tag>}
          <Tag color={connection === "live" ? "success" : "default"}>{connectionText}</Tag>
          {(snapshot?.grid ?? gridDraft) !== null && (
            <Tag>grid: {snapshot?.grid ?? gridDraft}</Tag>
          )}
          <Button size="mini" fill="none" onClick={copyEvidenceChain}>
            复制证据链
          </Button>
        </div>
        <div style={{ fontSize: 12, color: "#888", marginTop: 4 }}>
          runId: {effectiveRunId || "-"} · lastSeq: {view.lastSeq} ·
          checkpointRev: {checkpointRev ?? "-"}
          {derived.costEntries.length > 0 &&
            ` · 成本: ${derived.costEntries.map(([k, v]) => `${k}=${String(v)}`).join(" ")}`}
        </div>
        {truncated && connection !== "live" && (
          <div style={{ fontSize: 12, color: "#faad14", marginTop: 4 }}>
            事件流曾中断，正在按退避策略重连；若持续中断请刷新页面。
          </div>
        )}
        {frameError !== null && (
          <div style={{ fontSize: 12, color: "#ff4d4f", marginTop: 4 }}>
            流错误帧：{frameError}
          </div>
        )}
      </section>

      <div
        ref={listRef}
        aria-label="会话时间线"
        style={{ flex: 1, overflowY: "auto", padding: "0 10px", maxHeight: "60dvh" }}
      >
        {/* 上滑历史哨兵（置顶，IntersectionObserver 触发向前分页） */}
        <div ref={sentinelRef} aria-hidden="true" style={{ height: 1 }} />

        {/* 快照级异常卡：dispatcher 硬拒绝/挂起（守卫拒绝、产物未经验证）不产
            error 事件（O15 登记），仅快照带 reason_code/evidence_ref——此处诚实
            呈现，避免「已结束」却看不到任何原因。事件流的 TerminalBlock 优先。 */}
        {hasSnapshotAbnormal && (
          <div
            data-testid="snapshot-abnormal"
            style={{
              padding: 10,
              background: "#fff2f0",
              borderLeft: "3px solid #ff4d4f",
              marginBottom: 8,
            }}
          >
            <div style={{ fontWeight: 600, marginBottom: 4 }}>执行终止</div>
            <div style={{ fontSize: 13, color: "#555", marginBottom: 6 }}>
              {reasonCodeText(snapshotReason ?? "")}
              {snapshotReason !== null && (
                <code style={{ marginLeft: 6, fontSize: 12 }}>{snapshotReason}</code>
              )}
            </div>
            {snapshotEvidence !== null && (
              <div style={{ fontSize: 12, color: "#999" }}>
                <button
                  type="button"
                  onClick={() => {
                    void navigator.clipboard.writeText(snapshotEvidence ?? "");
                  }}
                  style={{ background: "none", border: "none", padding: 0, color: "#1677ff" }}
                >
                  查看证据
                </button>
                <code style={{ marginLeft: 8 }}>{snapshotEvidence}</code>
              </div>
            )}
          </div>
        )}

        {/* ③ 事件时间线 */}
        {view.events.map((event) => (
          <div key={event.seq} data-seq={event.seq} data-branch={event.branchId ?? "main"}>
            <EventBlock
              event={event}
              onResume={resume}
              onRetryDescribe={retryDescribe}
              onOpenArtifact={openArtifact}
            />
          </div>
        ))}
        {view.events.length === 0 && (
          <div style={{ padding: 20, textAlign: "center", color: "#999", fontSize: 13 }}>
            暂无事件，请在下方描述你的控件需求
          </div>
        )}

        {/* reasoning 聚合面板（L1 折叠 / L2 可见） */}
        <ReasoningPanel view={view.reasoning} />

        {/* ④ 澄清卡：最新一条未回答的 ask_user */}
        {derived.lastAskUser !== null && (
          <ClarifyCard
            event={derived.lastAskUser}
            answered={answeredQuestions.has(
              askUserView(derived.lastAskUser.payload, `ask-${derived.lastAskUser.seq}`).questionId,
            )}
            busy={clarifyingId !== null}
            onAnswer={(qid, answer) => void answerClarification(qid, answer)}
          />
        )}

        {/* ④ 规格询问卡：notice.spec_missing.suggest_grid 一次点选 */}
        {derived.specMissingNotice !== null && suggestGrids.length > 0 && (
          <div
            data-kind="spec_missing"
            style={{ padding: 10, background: "#f0f5ff", borderRadius: 8, margin: "6px 0" }}
          >
            <div style={{ fontWeight: 600, fontSize: 14, marginBottom: 6 }}>
              建议的控件规格（点选即填入）
            </div>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              {suggestGrids.map((grid) => (
                <Button
                  key={grid}
                  size="mini"
                  fill="outline"
                  onClick={() => pickSuggestedGrid(grid)}
                >
                  {grid}
                </Button>
              ))}
            </div>
          </div>
        )}
      </div>

      <div style={{ padding: "0 10px 10px", background: "#fff" }}>
        {/* ⑤ 控制条 */}
        <section
          aria-label="执行控制"
          style={{ display: "flex", gap: 8, paddingTop: 8, borderTop: "1px solid #f0f0f0" }}
        >
          {sessionState === "RUNNING" && (
            <Button size="mini" color="danger" fill="outline" loading={busyControl} onClick={() => void stop()}>
              停止
            </Button>
          )}
          {sessionState === "PAUSED" && (
            <Button size="mini" color="primary" loading={busyControl} onClick={() => void resume()}>
              继续
            </Button>
          )}
          {sessionState !== "" && !TERMINAL_STATES.has(sessionState) && (
            <Button size="mini" fill="outline" loading={busyControl} onClick={() => void cancel()}>
              取消
            </Button>
          )}
          {hasMore && (
            <Button size="mini" fill="none" onClick={() => void loadOlderWithCompensation()}>
              加载更早事件
            </Button>
          )}
        </section>

        {/* ② 输入区 */}
        <section ref={inputRef} aria-label="需求输入" style={{ paddingTop: 8 }}>
          <TextArea
            placeholder="描述你想要的桌面控件，例如：做一个显示北京天气的四行四列控件"
            value={draft}
            onChange={setDraft}
            maxLength={2000}
            rows={3}
            style={{ background: "#f5f5f5" }}
          />
          <div style={{ marginTop: 8 }}>
            <div style={{ fontSize: 12, color: "#888", marginBottom: 4 }}>规格（可选）</div>
            <Selector
              options={GRID_OPTIONS.map((g) => ({ title: g, value: g }))}
              value={gridDraft === null ? [] : [gridDraft]}
              onChange={(v) => setGridDraft(v.length > 0 ? v[v.length - 1] : null)}
              columns={5}
              style={{ "--background-color": "#f5f5f5" } as React.CSSProperties}
            />
          </div>
          <Button
            block
            color="primary"
            disabled={!canSubmit}
            loading={submitting}
            onClick={() => void submit()}
            style={{ marginTop: 8 }}
          >
            {sessionState === "COMPLETED" ? "追加新需求（新一轮）" : "提交需求"}
          </Button>
        </section>

        {/* ⑥ 多轮 / 编辑：历史轮次 + 分支切换 */}
        <section aria-label="历史轮次与分支" style={{ paddingTop: 10, borderTop: "1px solid #f0f0f0" }}>
          {turns.length > 0 && (
            <div style={{ fontSize: 13, color: "#555", paddingBottom: 6 }}>
              历史轮次（{turns.length}）：
              {turns.map((turn) => (
                <Tag
                  key={turn.id}
                  fill="outline"
                  style={{ marginRight: 6, marginBottom: 4 }}
                  onClick={() => setSelectedTurnId(turn.id)}
                >
                  第 {turn.turn_index} 轮 · {turn.state}
                </Tag>
              ))}
            </div>
          )}
          {(branches.length > 0 || selectedTurnId !== null) && (
            <TurnBranchPanel
              branches={branches}
              selectedTurnId={selectedTurnId}
              onEdit={editTurn}
              onActivate={activateBranch}
            />
          )}
        </section>

        {/* ⑦ 代码 / 产物双轨（简化右轨：折叠面板 + 产物入口） */}
        <section aria-label="代码与产物" style={{ paddingTop: 10, borderTop: "1px solid #f0f0f0" }}>
          {derived.codeText !== "" && (
            <div style={{ paddingBottom: 6 }}>
              <Button size="mini" fill="none" onClick={() => toggleCodePanel("session-code")}>
                代码补丁（{derived.codeText.length} 字符）{codeOpen ? "▲" : "▼"}
              </Button>
              {codeOpen && (
                <pre
                  style={{
                    maxHeight: 200,
                    overflow: "auto",
                    background: "#f5f5f5",
                    fontSize: 12,
                    padding: 8,
                    whiteSpace: "pre-wrap",
                  }}
                >
                  {derived.codeText}
                </pre>
              )}
            </div>
          )}
          {effectiveBundleRef !== "" && (
            <Button size="mini" fill="outline" onClick={openArtifact}>
              查看产物
            </Button>
          )}
        </section>
      </div>
    </main>
  );
}
