/**
 * M14 生成会话页（C 端用户视图，拷问重设计 2026-11-26）。
 *
 * 设计原则（拷问结论）：内部事件流不得直出 C 端——guard/routing/seq/kind/
 * runId/checkpointRev 等内部术语与调试字段一律经 `user-timeline.ts` 翻译成
 * 用户友好的进度反馈；内部排障视图归 M18 链路追踪页（?traceId=，运维面）。
 *
 * 结构（对话式生成工作台）：
 * ① 渐变头部：状态徽章（用户语言）+ 规格
 * ② 四步进度指示器（理解→生成→校验→完成，事件派生）
 * ③ 对话时间线：用户描述气泡（右）+ 系统进度卡（左）+ 澄清/规格询问卡
 * ④ 异常卡：中文原因 + 动作（继续/重试/查看产物），不裸「失败」
 * ⑤ 控制条：生成中停止 / 暂停继续 / 取消（不乐观切态）
 * ⑥ 历史版本（折叠）：轮次编辑 + 分支切换
 * ⑦ 输入卡：描述 + 规格选择 + 提交（202 已受理 ≠ 完成）
 *
 * 纯函数在 session-page-utils.ts / user-timeline.ts（node:test 可加载）。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, NavBar, TextArea, Toast } from "antd-mobile";

import ReasoningPanel from "../components/ReasoningPanel.tsx";
import TurnBranchPanel, { type BranchInfo } from "../components/TurnBranchPanel.tsx";
import { apiFetch, apiPost, uploadAttachment } from "../lib/apiClient.ts";
import { useEventStream } from "../lib/useEventStream.ts";
import type { AgentEventLike } from "../state/session-view.ts";
import { useUiStore } from "../state/ui-store.ts";
import {
  accumulateCodePatch,
  askUserView,
  reasonCodeText,
} from "./session-page-utils.ts";
import {
  progressStage,
  stateBadgeText,
  userSteps,
  type ProgressStage,
  type UserStep,
} from "./user-timeline.ts";

/** 可选 grid 规格（packages/contracts/enums.py GridSpec 值域）。 */
const GRID_OPTIONS = [
  "2x1", "1x2", "2x2", "2x3", "2x4", "3x2", "4x2", "4x3", "4x4", "5x3",
] as const;

/** 允许提交描述的会话状态（ADR-028：终态降任务级——FAILED/CANCELLED 同样可续做，不再禁用输入）。 */
const SUBMITTABLE_STATES = new Set([
  "DRAFT",
  "AWAITING_INPUT",
  "PAUSED",
  "COMPLETED",
  "FAILED",
  "CANCELLED",
]);

/** 终态集合（取消入口在此隐藏）。 */
const TERMINAL_STATES = new Set(["COMPLETED", "FAILED", "CANCELLED"]);

/** 主题常量（视觉单一事实来源）。 */
const THEME = {
  gradient: "linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)",
  bg: "#f5f6fa",
  card: "#ffffff",
  radius: 16,
  shadow: "0 2px 10px rgba(79, 70, 229, 0.08)",
  primary: "#4f46e5",
  textMain: "#1f2333",
  textSub: "#8a8f9f",
} as const;

interface TurnRow {
  id: string;
  turn_index: number;
  user_intent: string;
  state: string;
}

/** 统一错误提示（C 端只给可读文案；traceId 等诊断信息归运维面，不直出）。 */
function toastError(err: unknown): void {
  const message = err instanceof Error ? err.message : "请求失败，请稍后重试";
  Toast.show({ content: message });
}

/** 防御式读取 payload 记录形状。 */
function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/* ---------------- 进度指示器（事件派生，纯展示） ---------------- */

const STEPPER = ["理解需求", "生成控件", "安全校验", "完成"] as const;

function ProgressIndicator({
  stage,
  failed,
  running,
}: {
  stage: ProgressStage;
  failed: boolean;
  running: boolean;
}) {
  return (
    <div
      aria-label="生成进度"
      style={{
        display: "flex",
        justifyContent: "space-between",
        marginTop: 12,
        padding: "10px 14px",
        background: "rgba(255,255,255,0.12)",
        borderRadius: 12,
      }}
    >
      {STEPPER.map((title, i) => {
        const reached = i <= stage;
        const isCurrent = i === stage && running && !failed;
        return (
          <div key={title} style={{ display: "flex", alignItems: "center", flex: 1 }}>
            <div style={{ display: "flex", flexDirection: "column", alignItems: "center", flex: "0 0 auto" }}>
              <div
                style={{
                  width: 20,
                  height: 20,
                  borderRadius: "50%",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  fontSize: 11,
                  background: failed && i === stage
                    ? "#fecaca"
                    : reached
                      ? "#ffffff"
                      : "rgba(255,255,255,0.25)",
                  color: failed && i === stage
                    ? "#dc2626"
                    : reached
                      ? THEME.primary
                      : "rgba(255,255,255,0.7)",
                  fontWeight: 700,
                  boxShadow: reached ? "0 1px 4px rgba(0,0,0,0.15)" : "none",
                }}
              >
                {reached && !(failed && i === stage) ? "✓" : i + 1}
              </div>
              <span
                style={{
                  fontSize: 10,
                  marginTop: 3,
                  color: reached ? "#ffffff" : "rgba(255,255,255,0.6)",
                  fontWeight: isCurrent ? 600 : 400,
                }}
              >
                {title}
              </span>
            </div>
            {i < STEPPER.length - 1 && (
              <div
                style={{
                  flex: 1,
                  height: 2,
                  margin: "0 4px 14px",
                  background: i < stage ? "#ffffff" : "rgba(255,255,255,0.25)",
                }}
              />
            )}
          </div>
        );
      })}
    </div>
  );
}

/* ---------------- 时间线渲染（用户气泡 + 系统进度卡 + 交互卡） ---------------- */

/** 用户消息气泡（右对齐，渐变底）。 */
function UserBubble({ text }: { text: string }) {
  return (
    <div data-kind="user-msg" style={{ display: "flex", justifyContent: "flex-end", margin: "10px 0" }}>
      <div
        style={{
          maxWidth: "80%",
          padding: "10px 14px",
          background: THEME.gradient,
          color: "#fff",
          borderRadius: "16px 16px 4px 16px",
          fontSize: 14,
          lineHeight: 1.5,
          boxShadow: "0 2px 8px rgba(79,70,229,0.25)",
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
        }}
      >
        {text}
      </div>
    </div>
  );
}

const TONE_STYLE: Record<UserStep["tone"], { bg: string; border: string; icon: string; color: string }> = {
  info: { bg: "#eef2ff", border: "#6366f1", icon: "⏳", color: "#4338ca" },
  ok: { bg: "#ecfdf5", border: "#10b981", icon: "✅", color: "#047857" },
  warn: { bg: "#fffbeb", border: "#f59e0b", icon: "⚠️", color: "#b45309" },
  error: { bg: "#fef2f2", border: "#ef4444", icon: "❌", color: "#b91c1c" },
};

/** 系统进度卡（左对齐；用户语言，无内部术语）。 */
function StepCard({ step }: { step: UserStep }) {
  const s = TONE_STYLE[step.tone];
  return (
    <div
      data-kind="step"
      data-tone={step.tone}
      style={{
        maxWidth: "86%",
        margin: "8px 0",
        padding: "10px 14px",
        background: s.bg,
        borderLeft: `3px solid ${s.border}`,
        borderRadius: "4px 16px 16px 16px",
        fontSize: 14,
        color: s.color,
        lineHeight: 1.5,
      }}
    >
      <span style={{ marginRight: 6 }}>{s.icon}</span>
      {step.title}
      {step.detail !== undefined && (
        <div style={{ fontSize: 12, color: THEME.textSub, marginTop: 2 }}>{step.detail}</div>
      )}
    </div>
  );
}

/** 澄清卡：ask_user 事件 → 选项按钮 / 文本输入。 */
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
      <div
        data-kind="ask_user"
        style={{
          margin: "8px 0",
          padding: "10px 14px",
          background: "#f0f0f5",
          borderRadius: "4px 16px 16px 16px",
          color: THEME.textSub,
          fontSize: 13,
        }}
      >
        已回答：{av.question}
      </div>
    );
  }
  return (
    <div
      data-kind="ask_user"
      style={{
        margin: "8px 0",
        maxWidth: "92%",
        padding: 14,
        background: "#eef2ff",
        borderRadius: "4px 16px 16px 16px",
        border: "1px solid #c7d2fe",
      }}
    >
      <div style={{ fontWeight: 700, color: THEME.primary, marginBottom: 6 }}>需要你补充信息</div>
      <div style={{ fontSize: 14, marginBottom: 10, color: THEME.textMain, lineHeight: 1.5 }}>
        {av.question}
      </div>
      {av.taskChoices.map((tc) => (
        <div
          key={tc.taskId}
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            marginBottom: 8,
            padding: "8px 10px",
            background: "#fff",
            borderRadius: 10,
            border: `1px solid ${THEME.primary}`,
          }}
        >
          <span style={{ fontSize: 13, color: THEME.textMain, flex: 1 }}>
            <b style={{ color: tc.state === "FAILED" ? "#c0392b" : tc.state === "CANCELLED" ? "#b8860b" : "#1e8e3e" }}>
              {tc.state === "DONE" ? "已完成" : tc.state === "FAILED" ? "失败" : tc.state === "CANCELLED" ? "已取消" : tc.state}
            </b>
            {" "}
            {tc.description}
            {tc.failureSummary !== "" && (
              <span style={{ color: "#c0392b" }}>（{tc.failureSummary}）</span>
            )}
          </span>
          <Button
            size="mini"
            color="primary"
            disabled={busy}
            onClick={() => onAnswer(av.questionId, `继续做任务 ${tc.taskId}`)}
            style={{ borderRadius: 10 }}
          >
            续做
          </Button>
        </div>
      ))}
      {av.attachmentChoices.map((ac) => (
        <div
          key={ac.attachmentId}
          style={{
            marginBottom: 8,
            padding: "8px 10px",
            background: "#fff",
            borderRadius: 10,
            border: "1px solid #c7d2fe",
          }}
        >
          <div style={{ fontSize: 13, color: THEME.textMain, marginBottom: 6 }}>
            附件 <b>{ac.attachmentId}</b>
            {ac.mime !== "" && <span style={{ color: THEME.textSub }}>（{ac.mime}）</span>}
            {ac.sniffedRole !== null && (
              <span style={{ color: THEME.textSub }}>· 疑似 {ac.sniffedRole}</span>
            )}
            的用途是？
          </div>
          {ac.options.map((role) => (
            <Button
              key={role}
              size="mini"
              style={{
                marginRight: 8,
                marginBottom: 4,
                borderRadius: 999,
                border: `1px solid ${THEME.primary}`,
                color: THEME.primary,
                background: "#fff",
              }}
              disabled={busy}
              onClick={() => onAnswer(av.questionId, `${ac.attachmentId}:${role}`)}
            >
              {role}
            </Button>
          ))}
        </div>
      ))}
      {av.options.map((option) => (
        <Button
          key={option}
          size="mini"
          style={{
            marginRight: 8,
            marginBottom: 8,
            borderRadius: 999,
            border: `1px solid ${THEME.primary}`,
            color: THEME.primary,
            background: "#fff",
          }}
          disabled={busy}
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
            style={{ flex: 1, background: "#fff", borderRadius: 10 }}
          />
          <Button
            size="mini"
            color="primary"
            disabled={busy || text.trim() === ""}
            onClick={() => onAnswer(av.questionId, text.trim())}
            style={{ borderRadius: 10 }}
          >
            提交
          </Button>
        </div>
      )}
      {av.clarifyCount !== null && av.clarifyLimit !== null && (
        <div style={{ fontSize: 12, color: THEME.textSub, marginTop: 6 }}>
          剩余补充次数：{Math.max(0, av.clarifyLimit - av.clarifyCount)}
        </div>
      )}
    </div>
  );
}

/** 规格询问卡（notice.spec_missing 建议项一次点选）。 */
function SpecAskCard({
  grids,
  busyGrid,
  onPick,
}: {
  grids: string[];
  busyGrid: string | null;
  onPick: (grid: string) => void;
}) {
  return (
    <div
      data-kind="spec-ask"
      style={{
        margin: "8px 0",
        maxWidth: "92%",
        padding: 14,
        background: "#fff7ed",
        borderRadius: "4px 16px 16px 16px",
        border: "1px solid #fed7aa",
      }}
    >
      <div style={{ fontWeight: 700, color: "#c2410c", marginBottom: 6 }}>选择控件尺寸</div>
      <div style={{ fontSize: 13, color: THEME.textMain, marginBottom: 10 }}>
        这个需求适合哪种尺寸？点选一个继续。
      </div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        {grids.map((grid) => (
          <Button
            key={grid}
            size="mini"
            disabled={busyGrid !== null}
            onClick={() => onPick(grid)}
            style={{
              borderRadius: 999,
              border: "1px solid #ea580c",
              color: "#ea580c",
              background: "#fff",
            }}
          >
            {grid}
          </Button>
        ))}
      </div>
    </div>
  );
}

/* ---------------- 主组件 ---------------- */

export default function SessionPage({ sessionId }: { sessionId: string }) {
  const stream = useEventStream(sessionId);
  const { view, snapshot, truncated, hasMore, frameError } = stream;
  const draft = useUiStore((s) => s.draft);
  const setDraft = useUiStore((s) => s.setDraft);

  // 输入区 / 受理指示
  const [gridDraft, setGridDraft] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  // ADR-024 N1 前端上传 UI：附件先传 /api/attachments，随消息提交 attachment_ids
  const [pendingAttachments, setPendingAttachments] = useState<{ id: string; name: string }[]>([]);
  const [uploadingCount, setUploadingCount] = useState(0);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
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
  // 本会话用户提交记录（气泡用；刷新后由 turns 的 user_intent 承接历史）
  const [myMessages, setMyMessages] = useState<string[]>([]);
  // 历史版本折叠面板开合
  const historyOpen = useUiStore((s) => s.panels["session-history"] ?? false);
  const toggleHistory = useUiStore((s) => s.togglePanel);
  // 代码折叠面板（面板开合走 ui-store）
  const codeOpen = useUiStore((s) => s.panels["session-code"] ?? false);
  const toggleCodePanel = useUiStore((s) => s.togglePanel);

  // 上滑历史：滚动容器 + 顶部哨兵
  const listRef = useRef<HTMLDivElement | null>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);

  const sessionState = snapshot?.state ?? (pendingRun ? "RUNNING" : "");
  const canSubmit = SUBMITTABLE_STATES.has(sessionState)
    && (draft.trim() !== "" || pendingAttachments.length > 0);
  // 快照级异常（O15 用户可见面）：终态/挂起且带原因码时展示异常卡；
  // 事件流里已有 error/interrupted 终态条目时不重复展示。
  const hasStreamTerminal = view.events.some(
    (e) => e.kind === "error" || e.kind === "interrupted",
  );
  const snapshotReason = typeof snapshot?.reason_code === "string" && snapshot.reason_code !== ""
    ? snapshot.reason_code
    : null;
  const hasSnapshotAbnormal =
    !hasStreamTerminal &&
    snapshotReason !== null &&
    (sessionState === "FAILED" || sessionState === "AWAITING_INPUT");

  /* ---- 从事件流防御式派生展示数据（useMemo，渲染期不做 IO） ---- */

  const derived = useMemo(() => {
    let bundleRef = "";
    let codeText = "";
    let lastAskUser: AgentEventLike | null = null;
    let specMissingNotice: AgentEventLike | null = null;
    for (const event of view.events) {
      const payload = asRecord(event.payload);
      switch (event.kind) {
        case "code":
          codeText = accumulateCodePatch(codeText, event.payload);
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
    return { bundleRef, codeText, lastAskUser, specMissingNotice };
  }, [view.events]);

  const effectiveBundleRef = derived.bundleRef || snapshot?.bundle_ref || "";

  /* ---- IO 动作（全部显式等待响应，不乐观切换不可逆状态） ---- */

  /** 选择文件 → 逐个上传（multipart 直传 /api/attachments），失败即报错不静默。 */
  const onFilesPicked = useCallback(async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setUploadingCount((n) => n + files.length);
    try {
      for (const file of Array.from(files)) {
        const uploaded = await uploadAttachment(sessionId, file, `附件 ${file.name}`);
        setPendingAttachments((prev) => [...prev, { id: uploaded.attachmentId, name: file.name }]);
      }
      Toast.show({ content: "附件已上传" });
    } catch (err) {
      toastError(err);
    } finally {
      setUploadingCount((n) => Math.max(0, n - files.length));
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  }, [sessionId]);

  /** 提交描述：202 已受理 → 清空草稿、切等待指示、重连 SSE 收事件。 */
  const submit = useCallback(async () => {
    if (!canSubmit || submitting) return;
    setSubmitting(true);
    try {
      await apiPost<{ runId?: unknown; state?: unknown }>(
        `/api/sessions/${encodeURIComponent(sessionId)}/messages`,
        {
          description: draft.trim() || "按我上传的附件生成控件",
          grid: gridDraft === null ? undefined : gridDraft,
          attachment_ids: pendingAttachments.map((a) => a.id),
        },
      );
      // 202 ≠ 成功：绝不显示「完成」，只标记受理并等待事件流
      Toast.show({ content: "已收到你的需求，开始生成" });
      submitBaselineSeqRef.current = view.lastSeq;
      setMyMessages((prev) => [...prev, draft.trim() || `[附件] ${pendingAttachments.map((a) => a.name).join("、")}`]);
      setPendingRun(true);
      setDraft("");
      setPendingAttachments([]);
      stream.reconnect();
    } catch (err) {
      toastError(err);
    } finally {
      setSubmitting(false);
    }
  }, [canSubmit, submitting, sessionId, draft, gridDraft, view.lastSeq, setDraft, stream, pendingAttachments]);

  /** 任务面板发起续做（ADR-028 目标11）：直接提交显式任务引用消息。 */
  const continueTask = useCallback(
    async (message: string) => {
      if (submitting) return;
      setSubmitting(true);
      try {
        await apiPost<{ runId?: unknown; state?: unknown }>(
          `/api/sessions/${encodeURIComponent(sessionId)}/messages`,
          { description: message, attachment_ids: [] },
        );
        Toast.show({ content: "已发起续做" });
        submitBaselineSeqRef.current = view.lastSeq;
        setMyMessages((prev) => [...prev, message]);
        setPendingRun(true);
        stream.reconnect();
      } catch (err) {
        toastError(err);
      } finally {
        setSubmitting(false);
      }
    },
    [submitting, sessionId, view.lastSeq, stream],
  );

  // 首个新事件到达即撤掉受理指示（真实事件接管进度展示）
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
      Toast.show({ content: "已请求暂停，稍等片刻" });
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
      Toast.show({ content: "已从暂停处继续" });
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

  /** notice.spec_missing 规格建议：一次点选填入输入区规格，等用户确认描述后重新提交。 */
  const pickSuggestedGrid = useCallback(
    (grid: string) => {
      setGridDraft(grid);
      Toast.show({ content: `已选择 ${grid}，请确认描述后发送` });
    },
    [],
  );

  /** 历史轮次与分支（拷问修复 B2：session_id ≠ task_id，从快照 tasks[] 取真实 id）。 */
  const loadBranches = useCallback(async () => {
    const snapTasks = Array.isArray(snapshot?.tasks) ? snapshot.tasks : [];
    const taskIds = snapTasks
      .map((t) => (typeof t["task_id"] === "string" ? (t["task_id"] as string) : ""))
      .filter((id) => id !== "");
    if (taskIds.length === 0) {
      setBranches([]);
      setTurns([]);
      return;
    }
    try {
      const branchLists = await Promise.all(
        taskIds.map(async (tid) => {
          try {
            const b = await apiFetch<{ branches?: BranchInfo[] }>(
              `/api/tasks/${encodeURIComponent(tid)}/branches`,
            );
            return Array.isArray(b?.branches) ? b.branches : [];
          } catch {
            return [] as BranchInfo[];
          }
        }),
      );
      setBranches(branchLists.flat());
    } catch {
      setBranches([]);
    }
    try {
      const turnLists = await Promise.all(
        taskIds.map(async (tid) => {
          try {
            const t = await apiFetch<{ turns?: TurnRow[] }>(
              `/api/tasks/${encodeURIComponent(tid)}/turns`,
            );
            return Array.isArray(t?.turns) ? t.turns : [];
          } catch {
            return [] as TurnRow[];
          }
        }),
      );
      setTurns(turnLists.flat());
    } catch {
      setTurns([]);
    }
  }, [snapshot]);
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
    [sessionId, loadBranches, stream],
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

  /* ---- 派生用户视图（拷问核心：内部事件 → 用户语言） ---- */

  const steps = useMemo(
    () => userSteps(view.events, sessionState === "COMPLETED"),
    [view.events, sessionState],
  );
  const stage = useMemo(
    () => progressStage(view.events, sessionState === "COMPLETED"),
    [view.events, sessionState],
  );
  const running = sessionState === "RUNNING" || pendingRun;
  // ADR-028 目标11：会话任务面板数据（快照 tasks[] 含描述与失败摘要）。
  const taskPanelItems = useMemo(() => {
    const snapTasks = Array.isArray(snapshot?.tasks) ? snapshot.tasks : [];
    return snapTasks
      .map((t) => ({
        taskId: typeof t["task_id"] === "string" ? t["task_id"] : "",
        state: typeof t["state"] === "string" ? t["state"] : "",
        description: typeof t["description"] === "string" ? t["description"] : "",
        reasonCode: typeof t["reason_code"] === "string" ? t["reason_code"] : "",
      }))
      .filter((t) => t.taskId !== "" && t.description !== "");
  }, [snapshot]);
  const failed = sessionState === "FAILED";
  const stateText = pendingRun ? "生成中" : stateBadgeText(sessionState);

  // 规格建议项（notice.spec_missing.suggest_grid）
  const specMissing = asRecord(asRecord(derived.specMissingNotice?.payload)?.["spec_missing"]);
  const suggestGrids = Array.isArray(specMissing?.["suggest_grid"])
    ? specMissing["suggest_grid"].filter((g): g is string => typeof g === "string")
    : [];

  // 历史用户消息（轮次的 user_intent）+ 本会话提交记录 → 气泡序列
  const userBubbles = useMemo(() => {
    const history = turns
      .slice()
      .sort((a, b) => a.turn_index - b.turn_index)
      .map((t) => t.user_intent)
      .filter((t) => typeof t === "string" && t !== "");
    return [...history, ...myMessages];
  }, [turns, myMessages]);

  const codeText = derived.codeText;
  const spec = snapshot?.grid ?? gridDraft;

  return (
    <main style={{ display: "flex", flexDirection: "column", minHeight: "100dvh", background: THEME.bg }}>
      {/* ① 渐变头部：状态徽章 + 进度指示器（内部字段一概不露） */}
      <header
        style={{
          background: THEME.gradient,
          padding: "16px 16px 14px",
          borderRadius: "0 0 24px 24px",
          color: "#fff",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <span style={{ fontSize: 17, fontWeight: 700 }}>控件生成</span>
            {stateText !== "" && (
              <span
                data-testid="state-badge"
                style={{
                  fontSize: 12,
                  padding: "3px 10px",
                  borderRadius: 999,
                  background: "rgba(255,255,255,0.2)",
                }}
              >
                {stateText}
              </span>
            )}
          </div>
          {spec !== null && spec !== undefined && (
            <span
              style={{
                fontSize: 12,
                padding: "3px 10px",
                borderRadius: 999,
                background: "rgba(255,255,255,0.2)",
              }}
            >
              规格 {spec}
            </span>
          )}
        </div>
        <ProgressIndicator stage={stage} failed={failed} running={running} />
      </header>

      {/* ③ 对话时间线 */}
      <div
        ref={listRef}
        aria-label="生成进度"
        style={{ flex: 1, overflowY: "auto", padding: "12px 14px 0", maxHeight: "62dvh" }}
      >
        {/* 上滑历史哨兵（置顶，IntersectionObserver 触发向前分页） */}
        <div ref={sentinelRef} aria-hidden="true" style={{ height: 1 }} />
        {hasMore && (
          <div style={{ textAlign: "center", fontSize: 12, color: THEME.textSub, padding: 6 }}>
            上滑查看更早的记录
          </div>
        )}

        {/* 用户消息气泡（历史轮次 + 本会话提交） */}
        {userBubbles.map((text, i) => (
          <UserBubble key={`msg-${i}`} text={text} />
        ))}

        {/* 系统进度卡（用户语言翻译层输出；内部事件不渲染） */}
        {steps.map((step) =>
          step.raw?.kind === "ask_user" ? (
            <ClarifyCard
              key={step.key}
              event={step.raw}
              answered={
                askUserView(step.raw.payload, "x").questionId !== "" &&
                answeredQuestions.has(askUserView(step.raw.payload, "x").questionId)
              }
              busy={clarifyingId !== null}
              onAnswer={answerClarification}
            />
          ) : step.raw?.kind === "notice" && step.raw === derived.specMissingNotice ? (
            <SpecAskCard
              key={step.key}
              grids={suggestGrids}
              busyGrid={null}
              onPick={pickSuggestedGrid}
            />
          ) : (
            <StepCard key={step.key} step={step} />
          ),
        )}

        {/* 规格建议卡兜底：spec_missing 事件被上游翻译层吞掉时仍可点选 */}
        {steps.length === 0 && suggestGrids.length > 0 && (
          <SpecAskCard grids={suggestGrids} busyGrid={null} onPick={pickSuggestedGrid} />
        )}

        {/* 受理指示（202 后、首个事件前） */}
        {pendingRun && (
          <StepCard step={{ key: "pending", tone: "info", title: "已收到需求，正在排队执行…" }} />
        )}

        {/* 快照级异常卡：dispatcher 硬拒绝/挂起不产 error 事件（O15），仅快照带
            reason_code——用户语言呈现 + 动作，绝不裸「失败」。 */}
        {hasSnapshotAbnormal && (
          <div
            data-testid="snapshot-abnormal"
            style={{
              margin: "8px 0",
              maxWidth: "86%",
              padding: 14,
              background: TONE_STYLE.error.bg,
              borderLeft: `3px solid ${TONE_STYLE.error.border}`,
              borderRadius: "4px 16px 16px 16px",
            }}
          >
            <div style={{ fontWeight: 700, color: TONE_STYLE.error.color, marginBottom: 4 }}>
              这次没有生成成功
            </div>
            <div style={{ fontSize: 13, color: THEME.textMain, marginBottom: 10 }}>
              {reasonCodeText(snapshotReason ?? "")}
            </div>
            <div style={{ display: "flex", gap: 8 }}>
              {sessionState === "AWAITING_INPUT" && (
                <Button size="mini" color="primary" fill="outline" onClick={resume}>
                  从断点继续
                </Button>
              )}
              <Button size="mini" fill="outline" onClick={retryDescribe}>
                改描述重试
              </Button>
            </div>
          </div>
        )}

        {/* 断流轻提示（用户语言；内部重连策略不展示） */}
        {truncated && !running && (
          <div style={{ textAlign: "center", fontSize: 12, color: THEME.textSub, padding: 8 }}>
            网络有点波动，已自动恢复同步
          </div>
        )}
        {frameError !== null && (
          <div style={{ textAlign: "center", fontSize: 12, color: THEME.textSub, padding: 6 }}>
            同步出现了一点问题，正在重试
          </div>
        )}

        {/* 生成产物入口（done/artifact 帧或快照带 bundle_ref） */}
        {effectiveBundleRef !== "" && (
          <div style={{ textAlign: "center", margin: "10px 0" }}>
            <Button
              color="primary"
              size="small"
              onClick={openArtifact}
              style={{ borderRadius: 999, paddingInline: 18 }}
            >
              查看生成的控件 →
            </Button>
          </div>
        )}

        {/* 代码预览（折叠；内部 TSX 代码对 C 端用户默认隐藏，主动展开才看） */}
        {codeText !== "" && (
          <div style={{ margin: "10px 0" }}>
            <button
              type="button"
              aria-expanded={codeOpen}
              onClick={() => toggleCodePanel("session-code")}
              style={{
                background: "none",
                border: "none",
                padding: 0,
                color: THEME.primary,
                fontSize: 13,
              }}
            >
              {codeOpen ? "收起生成代码 ▲" : "查看生成代码 ▼"}
            </button>
            {codeOpen && (
              <pre
                style={{
                  marginTop: 8,
                  padding: 12,
                  background: "#0f172a",
                  color: "#e2e8f0",
                  borderRadius: 12,
                  fontSize: 12,
                  overflowX: "auto",
                  maxHeight: 260,
                  textAlign: "left",
                }}
              >
                {codeText}
              </pre>
            )}
          </div>
        )}

        {/* 推理过程（ADR-008 受控摘要；折叠面板，主动展开才看） */}
        {view.reasoning.segments.size > 0 && (
          <div style={{ margin: "10px 0" }}>
            <ReasoningPanel view={view.reasoning} />
          </div>
        )}

        {/* ⑥ 历史版本（折叠：轮次编辑 + 分支切换） */}
        {(turns.length > 0 || branches.length > 0) && (
          <div style={{ margin: "10px 0 16px" }}>
            <button
              type="button"
              aria-expanded={historyOpen}
              onClick={() => toggleHistory("session-history")}
              style={{
                background: "none",
                border: "none",
                padding: 0,
                color: THEME.primary,
                fontSize: 13,
              }}
            >
              {historyOpen ? "收起历史版本 ▲" : "历史版本与重新生成 ▼"}
            </button>
            {historyOpen && (
              <div
                style={{
                  marginTop: 8,
                  padding: 12,
                  background: THEME.card,
                  borderRadius: THEME.radius,
                  boxShadow: THEME.shadow,
                }}
              >
                <TurnBranchPanel
                  branches={branches}
                  selectedTurnId={selectedTurnId}
                  onEdit={editTurn}
                  onActivate={activateBranch}
                />
              </div>
            )}
          </div>
        )}
      </div>

      {/* ⑤ 控制条（运行中停止 / 暂停继续 / 取消） */}
      <div
        style={{
          display: "flex",
          gap: 10,
          padding: "8px 14px",
          justifyContent: "center",
        }}
      >
        {sessionState === "RUNNING" && (
          <Button
            size="small"
            onClick={stop}
            disabled={busyControl}
            style={{ borderRadius: 999, paddingInline: 18 }}
          >
            暂停生成
          </Button>
        )}
        {sessionState === "PAUSED" && (
          <Button
            size="small"
            color="primary"
            onClick={resume}
            disabled={busyControl}
            style={{ borderRadius: 999, paddingInline: 18 }}
          >
            继续生成
          </Button>
        )}
        {!TERMINAL_STATES.has(sessionState) && sessionState !== "" && (
          <Button
            size="small"
            fill="none"
            onClick={cancel}
            disabled={busyControl}
            style={{ color: THEME.textSub }}
          >
            取消任务
          </Button>
        )}
      </div>

      {/* ⑥.5 会话任务面板（ADR-028 目标11）：本会话全部任务可点选发起续做 */}
      {taskPanelItems.length > 0 && (
        <div
          aria-label="会话任务面板"
          style={{
            margin: "6px 14px",
            padding: 12,
            background: THEME.card,
            borderRadius: THEME.radius,
            boxShadow: THEME.shadow,
          }}
        >
          <div style={{ fontSize: 13, fontWeight: 700, color: THEME.textSub, marginBottom: 8 }}>
            本会话任务
          </div>
          {taskPanelItems.map((t) => (
            <div
              key={t.taskId}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                marginBottom: 6,
                fontSize: 13,
                color: THEME.textMain,
              }}
            >
              <b
                style={{
                  color:
                    t.state === "FAILED"
                      ? "#c0392b"
                      : t.state === "CANCELLED"
                        ? "#b8860b"
                        : t.state === "DONE"
                          ? "#1e8e3e"
                          : THEME.textSub,
                }}
              >
                {t.state === "DONE" ? "已完成" : t.state === "FAILED" ? "失败" : t.state === "CANCELLED" ? "已取消" : t.state}
              </b>
              <span style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                {t.description}
                {t.reasonCode !== "" && (
                  <span style={{ color: "#c0392b" }}>（{t.reasonCode}）</span>
                )}
              </span>
              {t.state !== "RUNNING" && (
                <Button
                  size="mini"
                  color="primary"
                  disabled={submitting}
                  onClick={() => continueTask(`继续做任务 ${t.taskId}`)}
                  style={{ borderRadius: 10 }}
                >
                  续做
                </Button>
              )}
            </div>
          ))}
        </div>
      )}

      {/* ⑦ 输入卡 */}
      <div
        ref={inputRef}
        aria-label="需求输入"
        style={{
          margin: "6px 14px 14px",
          padding: 14,
          background: THEME.card,
          borderRadius: THEME.radius,
          boxShadow: THEME.shadow,
        }}
      >
        {/* 附件上传（ADR-024 N1）：图片/视频/CSV/JSON/文本，随消息提交 */}
        <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 8, alignItems: "center" }}>
          <button
            type="button"
            aria-label="添加附件"
            onClick={() => fileInputRef.current?.click()}
            disabled={uploadingCount > 0}
            style={{
              padding: "5px 12px", borderRadius: 999, fontSize: 13,
              border: "1px solid #d9dbe8", background: "#fff", color: THEME.textMain,
            }}
          >
            {uploadingCount > 0 ? `上传中…` : "+ 附件"}
          </button>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            accept="image/*,video/mp4,text/csv,application/json,text/plain"
            style={{ display: "none" }}
            onChange={(e) => void onFilesPicked(e.target.files)}
          />
          {pendingAttachments.map((a) => (
            <span
              key={a.id}
              style={{
                display: "inline-flex", alignItems: "center", gap: 4,
                padding: "3px 10px", borderRadius: 999, fontSize: 12,
                background: "#eef1fb", color: THEME.primary,
              }}
            >
              {a.name}
              <button
                type="button"
                aria-label={`移除附件 ${a.name}`}
                onClick={() => setPendingAttachments((prev) => prev.filter((x) => x.id !== a.id))}
                style={{ border: "none", background: "none", color: THEME.textSub, cursor: "pointer", padding: 0 }}
              >
                ×
              </button>
            </span>
          ))}
        </div>
        <TextArea
          placeholder="描述你想要的桌面控件，例如：做一个 4x4 月视图日历，能翻月"
          value={draft}
          onChange={setDraft}
          maxLength={2000}
          rows={3}
          style={{ "--background-color": "#f5f6fa", borderRadius: 12 } as React.CSSProperties}
        />
        <div style={{ marginTop: 10 }}>
          <div style={{ fontSize: 12, color: THEME.textSub, marginBottom: 6 }}>规格（可选，不确定就交给系统询问）</div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
            {GRID_OPTIONS.map((g) => {
              const active = gridDraft === g;
              return (
                <button
                  key={g}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setGridDraft(active ? null : g)}
                  style={{
                    padding: "5px 14px",
                    borderRadius: 999,
                    fontSize: 13,
                    border: `1px solid ${active ? THEME.primary : "#d9dbe8"}`,
                    background: active ? THEME.primary : "#fff",
                    color: active ? "#fff" : THEME.textMain,
                    fontWeight: active ? 600 : 400,
                  }}
                >
                  {g}
                </button>
              );
            })}
          </div>
        </div>
        <Button
          block
          color="primary"
          disabled={!canSubmit}
          loading={submitting}
          onClick={() => void submit()}
          style={{
            marginTop: 12,
            borderRadius: 999,
            height: 44,
            fontSize: 16,
            fontWeight: 600,
            background: THEME.gradient,
            border: "none",
          }}
        >
          {sessionState === "COMPLETED" ? "追加新需求（新一轮）" : "开始生成"}
        </Button>
      </div>
    </main>
  );
}
