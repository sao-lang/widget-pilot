/**
 * WidgetPilot 会话页切片（ADR-008 §7A / ADR-012 §7）。
 *
 * 进页：GET 最新一屏历史 + SSE 续 tail；上滑：IntersectionObserver 哨兵按
 * before_seq 向前分页 + scrollTop 差额补偿（滚动锚定）；历史 turn 编辑 + 分支切换。
 * 状态归约在 state/session-view.ts（纯函数、单测覆盖）；本组件只管 UI 与 IO。
 */
import { useCallback, useEffect, useRef, useState } from "react";

import ReasoningPanel from "./components/ReasoningPanel.tsx";
import TurnBranchPanel, { type BranchInfo } from "./components/TurnBranchPanel.tsx";
import TracePage from "./trace/TracePage.tsx";
import MetricsTrendPage from "./metrics/MetricsTrendPage.tsx";
import {
  type AgentEventLike,
  type SessionViewState,
  attachSseListeners,
  createSessionView,
  prependHistory,
  reduceSessionView,
} from "./state/session-view.ts";

const HISTORY_LIMIT = 50;

interface SessionRow {
  id: string;
  title: string;
}

interface TurnRow {
  id: string;
  turn_index: number;
  user_intent: string;
  state: string;
}

export default function App() {
  // M18 最小接线：URL ?traceId= 存在时整页渲染链路追踪（不动下方会话渲染分支）
  // M11 趋势看板：URL ?view=metrics 时整页渲染指标趋势（M17 MetricChart 复用）
  const urlParams = new URLSearchParams(window.location.search);
  const traceId = urlParams.get("traceId");
  const showMetrics = urlParams.get("view") === "metrics";
  const [sessions, setSessions] = useState<SessionRow[]>([]);
  const [sessionId, setSessionId] = useState<string>("");
  const [view, setView] = useState<SessionViewState>(() => createSessionView(""));
  const [hasMore, setHasMore] = useState(false);
  const [branches, setBranches] = useState<BranchInfo[]>([]);
  const [turns, setTurns] = useState<TurnRow[]>([]);
  const [selectedTurnId, setSelectedTurnId] = useState<string | null>(null);
  const [health, setHealth] = useState("checking...");
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const loadingRef = useRef(false);
  const minSeqRef = useRef<number | null>(null);

  useEffect(() => {
    fetch("/api/bff/health")
      .then((r) => (r.ok ? "control-plane OK" : `HTTP ${r.status}`))
      .catch((e) => `unreachable: ${e}`)
      .then(setHealth);
    fetch("/api/sessions")
      .then((r) => (r.ok ? r.json() : null))
      .then((body) => setSessions((body?.data?.items ?? body?.data ?? []) as SessionRow[]))
      .catch(() => setSessions([]));
  }, []);

  const loadHistory = useCallback(async (sid: string, beforeSeq?: number) => {
    if (loadingRef.current) return;
    loadingRef.current = true;
    try {
      const params = new URLSearchParams({ limit: String(HISTORY_LIMIT) });
      if (beforeSeq !== undefined) params.set("beforeSeq", String(beforeSeq));
      const resp = await fetch(
        `/api/sessions/${encodeURIComponent(sid)}/events/history?${params}`,
      );
      if (!resp.ok) return;
      const body = await resp.json();
      const items = (body?.data?.items ?? []) as AgentEventLike[];
      const oldHeight = listRef.current?.scrollHeight ?? 0;
      setView((prev) => prependHistory(prev, items));
      setHasMore(body?.data?.has_more === true);
      const seqs = items.map((e) => e.seq).filter((n) => typeof n === "number");
      if (seqs.length > 0) {
        minSeqRef.current = Math.min(minSeqRef.current ?? Infinity, ...seqs);
      }
      // 滚动锚定：prepend 后补偿 scrollTop，视口不跳（M15 R6 对称实现）
      requestAnimationFrame(() => {
        const el = listRef.current;
        if (el && beforeSeq !== undefined) {
          el.scrollTop += el.scrollHeight - oldHeight;
        }
      });
    } finally {
      loadingRef.current = false;
    }
  }, []);

  // 进会话：拉最新一屏 + 连 SSE 续 tail（以最新 seq 为续传锚点）
  useEffect(() => {
    if (!sessionId) return;
    let es: EventSource | null = null;
    setView(createSessionView(sessionId));
    minSeqRef.current = null;
    (async () => {
      await loadHistory(sessionId);
      setView((prev) => {
        es = new EventSource(
          `/api/sessions/${encodeURIComponent(sessionId)}/events`,
        );
        // 服务端每帧带 event: {kind}；按具名监听器消费（B4），不用 onmessage
        attachSseListeners(
          es,
          (event) => setView((s) => reduceSessionView(s, [event])),
          () => 0,
        );
        return prev;
      });
    })();
    return () => { es?.close(); };
  }, [sessionId, loadHistory]);

  // 上滑哨兵：有 has_more 时向前分页
  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!sentinel || !hasMore || !sessionId) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries[0]?.isIntersecting && minSeqRef.current !== null) {
        void loadHistory(sessionId, minSeqRef.current);
      }
    });
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMore, sessionId, loadHistory]);

  const loadBranches = useCallback(async () => {
    if (!sessionId) return;
    const taskId = sessionId; // ADR-012 D4：task 内分支；单任务时 task_id=session 锚点
    const [branchesResp, turnsResp] = await Promise.all([
      fetch(`/api/tasks/${encodeURIComponent(taskId)}/branches`),
      fetch(`/api/tasks/${encodeURIComponent(taskId)}/turns`),
    ]);
    if (branchesResp.ok) {
      const body = await branchesResp.json();
      setBranches((body?.data?.branches ?? []) as BranchInfo[]);
    }
    if (turnsResp.ok) {
      const body = await turnsResp.json();
      setTurns((body?.data?.turns ?? []) as TurnRow[]);
    }
  }, [sessionId]);

  useEffect(() => { void loadBranches(); }, [loadBranches]);

  if (traceId) return <TracePage traceId={traceId} />;
  if (showMetrics) return <MetricsTrendPage />;

  const editTurn = async (turnId: string, description: string) => {
    const resp = await fetch(
      `/api/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/edit`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ description }),
      },
    );
    if (resp.ok) { await loadBranches(); setSelectedTurnId(null); }
  };

  const activateBranch = async (branchId: string) => {
    const taskId = sessionId;
    const resp = await fetch(
      `/api/tasks/${encodeURIComponent(taskId)}/branches/${encodeURIComponent(branchId)}/activate`,
      { method: "POST" },
    );
    if (resp.ok) await loadBranches();
  };

  return (
    <main style={{ fontFamily: "system-ui", padding: 24 }}>
      <h1>WidgetPilot</h1>
      <p>control-plane /healthz: <code>{health}</code></p>
      <label htmlFor="session-select">会话：</label>
      <select
        id="session-select"
        value={sessionId}
        onChange={(e) => setSessionId(e.target.value)}
      >
        <option value="">请选择</option>
        {sessions.map((s) => (
          <option key={s.id} value={s.id}>{s.title || s.id}</option>
        ))}
      </select>

      {sessionId && (
        <div style={{ display: "grid", gridTemplateColumns: "1fr 320px", gap: 16 }}>
          <div ref={listRef} style={{ maxHeight: 480, overflowY: "auto", border: "1px solid #ddd" }}>
            <div ref={sentinelRef} aria-hidden="true" />
            {view.events.map((event) => (
              <div key={event.seq} data-seq={event.seq} data-branch={event.branchId ?? "main"}>
                <code>{event.kind}</code> {event.seq}
              </div>
            ))}
            {hasMore && <p>上滑加载更早…</p>}
            <hr />
            <h3>历史轮次（编辑并重新生成）</h3>
            {turns.map((turn) => (
              <div key={turn.id} data-turn-id={turn.id}>
                <button
                  type="button"
                  onClick={() => setSelectedTurnId(turn.id)}
                  aria-pressed={selectedTurnId === turn.id}
                >
                  第 {turn.turn_index} 轮 · {turn.state} · 编辑
                </button>{" "}
                <span>{turn.user_intent}</span>
              </div>
            ))}
          </div>
          <aside>
            <ReasoningPanel view={view.reasoning} />
            <TurnBranchPanel
              branches={branches}
              selectedTurnId={selectedTurnId}
              onEdit={editTurn}
              onActivate={activateBranch}
            />
          </aside>
        </div>
      )}
    </main>
  );
}
