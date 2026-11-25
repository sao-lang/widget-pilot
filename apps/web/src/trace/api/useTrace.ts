/**
 * M18 §链路追踪：trace 查询 API（TanStack Query 封装）。
 *
 * - GET /api/traces/{traceId}：单条 TraceView；
 * - GET /api/sessions/{id}/traces：会话 trace 列表；
 * - GET /api/traces/{traceId}/export：导出（422 hash 校验失败 / 503 存储不可用）。
 * 状态机：IDLE | LOADING | READY | EMPTY | ERROR（span 数 = 0 → EMPTY，非错误）。
 */
import { useQuery, type UseQueryResult } from "@tanstack/react-query";

import type { TraceView } from "../types.ts";

/**
 * 读取访问令牌并构造 Authorization 头。
 *
 * App.tsx 既有 fetch 均为匿名请求（无既有 token 封装），
 * 此处按约定读取 localStorage key "wp_access_token"；无令牌时返回空头。
 */
function authHeaders(): Record<string, string> {
  const token = typeof localStorage !== "undefined"
    ? localStorage.getItem("wp_access_token")
    : null;
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** 统一错误：携带 HTTP 状态码与后端 message（403/404/422/503 透出）。 */
export class TraceApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function parseError(resp: Response): Promise<TraceApiError> {
  let message = `HTTP ${resp.status}`;
  try {
    const body = await resp.json();
    if (typeof body?.message === "string") message = body.message;
    else if (typeof body?.detail === "string") message = body.detail;
  } catch { /* 非 JSON 错误体，保留默认 message */ }
  return new TraceApiError(resp.status, message);
}

/**
 * 拉取单条 TraceView。
 *
 * Args:
 *   traceId: trace 标识。
 *
 * Returns:
 *   TraceView；403/404/422/503 抛 TraceApiError（透出后端 message）。
 */
export async function fetchTrace(traceId: string): Promise<TraceView> {
  const resp = await fetch(`/api/traces/${encodeURIComponent(traceId)}`, {
    headers: authHeaders(),
  });
  if (!resp.ok) throw await parseError(resp);
  const body = await resp.json();
  return (body?.data ?? body) as TraceView;
}

/**
 * 拉取会话 trace 列表。
 *
 * Args:
 *   sessionId: 会话 ID。
 *
 * Returns:
 *   TraceView 数组。
 */
export async function fetchSessionTraces(sessionId: string): Promise<TraceView[]> {
  const resp = await fetch(
    `/api/sessions/${encodeURIComponent(sessionId)}/traces`,
    { headers: authHeaders() },
  );
  if (!resp.ok) throw await parseError(resp);
  const body = await resp.json();
  const items = body?.data?.items ?? body?.data ?? [];
  return Array.isArray(items) ? (items as TraceView[]) : [];
}

export interface TraceExportResult {
  export_ref: string;
}

/**
 * 触发 trace 导出。
 *
 * Args:
 *   traceId: trace 标识。
 *
 * Returns:
 *   TraceExportResult（含 export_ref）；
 *   403/404 透出后端 message，422 hash 校验失败，503 存储不可用。
 */
export async function fetchTraceExport(traceId: string): Promise<TraceExportResult> {
  const resp = await fetch(`/api/traces/${encodeURIComponent(traceId)}/export`, {
    headers: authHeaders(),
  });
  if (!resp.ok) {
    const err = await parseError(resp);
    if (resp.status === 422) throw new TraceApiError(422, "hash 校验失败");
    if (resp.status === 503) throw new TraceApiError(503, "存储不可用，稍后重试");
    throw err;
  }
  const body = await resp.json();
  return (body?.data ?? body) as TraceExportResult;
}

export type TraceState = "IDLE" | "LOADING" | "READY" | "EMPTY" | "ERROR";

export interface TraceQueryResult {
  view: TraceView | null;
  state: TraceState;
  error: Error | null;
  refetch: () => void;
}

/**
 * trace 查询状态机（span 数 = 0 → EMPTY，EMPTY 不是错误）。
 *
 * Args:
 *   traceId: trace 标识；空串视为 IDLE 不发请求。
 *
 * Returns:
 *   { view, state, error, refetch }。
 */
export function useTrace(traceId: string): TraceQueryResult {
  const query = useQuery<TraceView, Error>({
    queryKey: ["trace", traceId],
    enabled: traceId !== "",
    queryFn: () => fetchTrace(traceId),
  }) as UseQueryResult<TraceView, Error>;

  const refetch = () => { void query.refetch(); };

  if (traceId === "") {
    return { view: null, state: "IDLE", error: null, refetch };
  }
  if (query.isPending) {
    return { view: null, state: "LOADING", error: null, refetch };
  }
  if (query.isError) {
    return { view: null, state: "ERROR", error: query.error, refetch };
  }
  if (query.data.spans.length === 0) {
    return { view: query.data, state: "EMPTY", error: null, refetch };
  }
  return { view: query.data, state: "READY", error: null, refetch };
}
