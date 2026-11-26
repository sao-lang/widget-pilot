/**
 * M14 §6.3：会话事件流 hook（历史首屏 + SSE tail + 截断重连 + 上滑分页）。
 *
 * 职责（IO 生命周期，渲染逻辑全部在 SessionPage）：
 * 1. 进页：GET 会话快照 → GET 最新一屏历史（50 条）→ prependHistory →
 *    以 max(快照 last_seq, 历史最大 seq) 为 Last-Event-ID 连 SSE；
 * 2. 事件经 reduceSessionView 归约进 React state（seq 去重 + 乱序丢弃）；
 * 3. 流被截断（无 done 帧即断）→ 指数退避重连 ≤3 次（nextReconnectDelay），
 *    续传游标取当前 lastSeq；done 帧到达即停止；
 * 4. AbortController + 组件卸载 abort；首个业务事件 track("sse_first_event")；
 * 5. 上滑历史：loadOlder() 以当前最小 seq 向前分页（prependHistory），调用方
 *    负责 scrollTop 差额补偿（本 hook 不碰 DOM）。
 */
import { useCallback, useEffect, useRef, useState } from "react";

import { apiFetch } from "./apiClient.ts";
import { track } from "./perf.ts";
import { streamEvents, type StreamEvent } from "./sse.ts";
import {
  type AgentEventLike,
  type SessionViewState,
  createSessionView,
  prependHistory,
  reduceSessionView,
} from "../state/session-view.ts";
import { nextReconnectDelay } from "../pages/session-page-utils.ts";

/** 截断重连最大尝试次数（超过即进入 offline，由用户手动恢复）。 */
export const RECONNECT_MAX_ATTEMPTS = 3;

/** 历史分页每屏条数（与旧实现一致）。 */
export const HISTORY_LIMIT = 50;

/** 连接状态（顶部状态条与异常态展示依据）。 */
export type ConnectionStatus =
  | "connecting" // 建连中（含重连等待）
  | "live" // 已收到首个业务事件
  | "done" // 服务端 done 帧，流正常关闭
  | "truncated" // 流被截断且重连次数用尽
  | "offline"; // 打开失败/重试用尽

/** 会话快照（GET /api/sessions/{id}，_session_view + tasks 摘要）。 */
export interface SessionSnapshot {
  id: string;
  state: string;
  grid: string | null;
  last_seq: number;
  checkpoint_rev: number;
  reason_code: string | null;
  evidence_ref: string | null;
  bundle_ref: string | null;
  tasks?: Record<string, unknown>[];
}

/** 历史分页结果（GET /api/sessions/{id}/events/history）。 */
export interface HistoryPage {
  items: AgentEventLike[];
  nextBeforeSeq: number | null;
  hasMore: boolean;
}

/**
 * 拉取一页历史事件（防御式：items 字段形状由服务端保证，这里只挑必需键）。
 *
 * Args:
 *   sessionId: 会话 id。
 *   beforeSeq: 向前翻页游标；缺省取最新一屏。
 *
 * Returns:
 *   HistoryPage；请求失败时返回空页（不抛异常，主链路不因历史失败中断）。
 */
export async function loadHistoryPage(
  sessionId: string,
  beforeSeq?: number,
): Promise<HistoryPage> {
  const params = new URLSearchParams({ limit: String(HISTORY_LIMIT) });
  if (beforeSeq !== undefined) params.set("beforeSeq", String(beforeSeq));
  try {
    const data = await apiFetch<{
      items: unknown;
      next_before_seq: unknown;
      has_more: unknown;
    }>(`/api/sessions/${encodeURIComponent(sessionId)}/events/history?${params}`);
    const rawItems = Array.isArray(data?.items) ? data.items : [];
    const items: AgentEventLike[] = [];
    for (const raw of rawItems) {
      if (typeof raw !== "object" || raw === null) continue;
      const rec = raw as Record<string, unknown>;
      if (typeof rec["seq"] !== "number" || typeof rec["kind"] !== "string") continue;
      items.push({ seq: rec.seq, kind: rec.kind, payload: rec["payload"] });
    }
    const next =
      typeof data?.next_before_seq === "number" ? data.next_before_seq : null;
    return { items, nextBeforeSeq: next, hasMore: data?.has_more === true };
  } catch {
    return { items: [], nextBeforeSeq: null, hasMore: false };
  }
}

/** hook 返回句柄。 */
export interface EventStreamHandle {
  /** 归约后的会话视图（事件按 seq 升序、reasoning 聚合）。 */
  view: SessionViewState;
  /** 会话快照（进页拉取；refresh 后更新）。 */
  snapshot: SessionSnapshot | null;
  /** 连接状态。 */
  connection: ConnectionStatus;
  /** 本次会话是否发生过流截断（异常态提示用）。 */
  truncated: boolean;
  /** 上滑分页是否还有更多。 */
  hasMore: boolean;
  /** SSE 层透传的错误帧文本（seq=-1 的 error 帧 reducer 会丢弃，这里兜底展示）。 */
  frameError: string | null;
  /** 上滑加载更早一屏；返回是否真正追加了数据（供滚动锚定判断）。 */
  loadOlder(): Promise<boolean>;
  /** 轻量重连：以当前 lastSeq 为续传游标重开 SSE（提交/澄清/继续后调用）。 */
  reconnect(): void;
  /** 全量刷新：重拉快照 + 最新一屏历史 + SSE（取消等不可逆操作后调用）。 */
  refresh(): void;
}

/** abort 可中断的延时（卸载/重入时立即返回，避免悬挂重连）。 */
function abortableSleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) return resolve();
    const timer = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => {
      clearTimeout(timer);
      resolve();
    }, { once: true });
  });
}

/** 类型守卫：流层控制帧（__done/__truncated）之外的业务事件。 */
function isBusinessEvent(
  ev: StreamEvent | { kind: "__done" } | { kind: "__truncated" },
): ev is StreamEvent {
  return ev.kind !== "__done" && ev.kind !== "__truncated";
}

/**
 * 会话事件流主 hook。
 *
 * Args:
 *   sessionId: 会话 id（空串时不做任何 IO）。
 *
 * Returns:
 *   EventStreamHandle。
 */
export function useEventStream(sessionId: string): EventStreamHandle {
  const [view, setView] = useState<SessionViewState>(() => createSessionView(sessionId));
  const [snapshot, setSnapshot] = useState<SessionSnapshot | null>(null);
  const [connection, setConnection] = useState<ConnectionStatus>("connecting");
  const [truncated, setTruncated] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const [frameError, setFrameError] = useState<string | null>(null);
  // 重连/刷新令牌：reconnect() 只重开 SSE；refresh() 全量重拉
  const [nonce, setNonce] = useState(0);
  const fullRef = useRef(true);
  const prevSessionRef = useRef<string>(sessionId);

  // 最近游标与分页游标（ref：连接循环与 IntersectionObserver 回调里都要读最新值）
  const lastSeqRef = useRef(0);
  const minSeqRef = useRef<number | null>(null);
  const loadingOlderRef = useRef(false);
  const hasMoreRef = useRef(false);
  const firstEventRef = useRef(false);

  // 主生命周期：进页（或 reconnect/refresh）→（必要时引导）→ SSE 连接循环
  useEffect(() => {
    if (sessionId === "") return;
    const controller = new AbortController();
    let cancelled = false;
    // sessionId 变化必须全量引导；reconnect/refresh 由 fullRef 决定
    const sessionChanged = prevSessionRef.current !== sessionId;
    prevSessionRef.current = sessionId;
    const full = fullRef.current || sessionChanged;
    fullRef.current = false;
    setConnection("connecting");

    const applyEvent = (ev: StreamEvent): void => {
      // SSE 层把错误帧作为业务事件产出（seq=-1）；reducer 按 seq 丢弃，
      // 这里兜底留存给 UI 展示（M15 §4.4「错误作为流事件，不是静默断连」）。
      if (ev.seq === -1) {
        const payload = ev.payload;
        const message =
          typeof payload === "object" && payload !== null &&
          typeof (payload as Record<string, unknown>)["message"] === "string"
            ? ((payload as Record<string, unknown>)["message"] as string)
            : "服务端推送了一条错误帧";
        setFrameError(message);
        return;
      }
      if (!firstEventRef.current) {
        firstEventRef.current = true;
        track("sse_first_event", ev.seq, { sessionId, runId: "", traceId: "" });
        setConnection("live");
      }
      lastSeqRef.current = Math.max(lastSeqRef.current, ev.seq);
      setView((prev) => reduceSessionView(prev, [ev]));
    };

    /** SSE 连接循环：截断/异常按指数退避重连 ≤3 次，done 帧即止。 */
    const runStream = async (): Promise<void> => {
      let attempt = 0;
      for (;;) {
        if (cancelled) return;
        if (attempt > 0) {
          setConnection("connecting");
          await abortableSleep(nextReconnectDelay(attempt), controller.signal);
          if (cancelled) return;
        }
        try {
          for await (const ev of streamEvents({
            sessionId,
            lastEventId: lastSeqRef.current,
            signal: controller.signal,
          })) {
            if (cancelled) return;
            if (ev.kind === "__done") {
              setConnection("done");
              return;
            }
            if (ev.kind === "__truncated") break;
            // StreamEvent.kind 是宽 string，TS 无法按字面量判别；显式类型守卫收窄
            if (!isBusinessEvent(ev)) continue;
            applyEvent(ev);
          }
          // 流结束但未见 done 帧 → 视为截断（M15 §4.5 续传语义）
        } catch {
          if (cancelled || controller.signal.aborted) return;
          // 打开失败 / 读取异常：与截断同路径退避重连
        }
        attempt += 1;
        setTruncated(true);
        if (attempt > RECONNECT_MAX_ATTEMPTS) {
          setConnection("truncated");
          return;
        }
      }
    };

    /** 全量引导：快照 → 最新一屏历史 → SSE。 */
    const bootstrap = async (): Promise<void> => {
      setView(createSessionView(sessionId));
      lastSeqRef.current = 0;
      minSeqRef.current = null;
      firstEventRef.current = false;
      setFrameError(null);
      try {
        const snap = await apiFetch<SessionSnapshot>(
          `/api/sessions/${encodeURIComponent(sessionId)}`,
        );
        if (cancelled) return;
        setSnapshot(snap);
      } catch (err) {
        // 快照失败不阻断历史与 SSE，但必须诚实呈现（不静默吞掉——诊断可见）
        const msg = err instanceof Error ? err.message : String(err);
        setFrameError("快照加载失败：" + msg);
      }
      const page = await loadHistoryPage(sessionId);
      if (cancelled) return;
      setView((prev) => prependHistory(prev, page.items));
      setHasMore(page.hasMore);
      hasMoreRef.current = page.hasMore;
      const seqs = page.items.map((e) => e.seq);
      if (seqs.length > 0) {
        minSeqRef.current = Math.min(...seqs);
        lastSeqRef.current = Math.max(lastSeqRef.current, ...seqs);
      }
      await runStream();
    };

    /** 轻量续传：跳过引导，直接以当前 lastSeq 重开 SSE。 */
    const resumeStream = async (): Promise<void> => {
      firstEventRef.current = false;
      await runStream();
    };

    void (full ? bootstrap() : resumeStream());
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [sessionId, nonce]);

  /** 上滑向前分页：以当前最小 seq 为 beforeSeq；返回是否追加了数据。 */
  const loadOlder = useCallback(async (): Promise<boolean> => {
    if (loadingOlderRef.current || sessionId === "") return false;
    const before = minSeqRef.current;
    if (before === null || !hasMoreRef.current) return false;
    loadingOlderRef.current = true;
    try {
      const page = await loadHistoryPage(sessionId, before);
      if (page.items.length > 0) {
        setView((prev) => prependHistory(prev, page.items));
        const seqs = page.items.map((e) => e.seq);
        minSeqRef.current = Math.min(minSeqRef.current ?? Infinity, ...seqs);
      }
      hasMoreRef.current = page.hasMore;
      setHasMore(page.hasMore);
      return page.items.length > 0;
    } finally {
      loadingOlderRef.current = false;
    }
  }, [sessionId]);

  /** 轻量重连（提交/澄清/继续后）：以最新 lastSeq 续传，不重拉历史。 */
  const reconnect = useCallback(() => {
    fullRef.current = false;
    setNonce((n) => n + 1);
  }, []);

  /** 全量刷新（取消等不可逆操作后）：重拉快照 + 历史最新一屏。 */
  const refresh = useCallback(() => {
    fullRef.current = true;
    setNonce((n) => n + 1);
  }, []);

  return {
    view,
    snapshot,
    connection,
    truncated,
    hasMore,
    frameError,
    loadOlder,
    reconnect,
    refresh,
  };
}
