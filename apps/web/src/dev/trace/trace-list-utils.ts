/**
 * ADR-028 目标11：跨会话 trace 列表页纯函数（node:test 零 DOM 依赖）。
 *
 * 被测对象：筛选参数构造 + 列表归一（GET /api/traces 多条件筛选语义的
 * 前端侧对齐）。
 */

export interface TraceSearchFilters {
  since?: string;
  until?: string;
  sessionId?: string;
  taskId?: string;
  nodeType?: string;
  importance?: string;
  limit?: number;
}

/** 构造查询串（空值省略；limit 缺省 100）。 */
export function traceSearchQuery(filters: TraceSearchFilters): string {
  const params = new URLSearchParams();
  if (filters.since) params.set("since", filters.since);
  if (filters.until) params.set("until", filters.until);
  if (filters.sessionId) params.set("session_id", filters.sessionId);
  if (filters.taskId) params.set("task_id", filters.taskId);
  if (filters.nodeType) params.set("node_type", filters.nodeType);
  if (filters.importance) params.set("importance", filters.importance);
  params.set("limit", String(filters.limit ?? 100));
  return params.toString();
}

export interface TraceListItem {
  traceId: string;
  sessionId: string;
}

/**
 * 归一响应 items（后端 {items: [{trace_id, session_id}], next_cursor}）；
 * 非 record / 缺 id 条目丢弃，不编造。
 */
export function normalizeTraceItems(
  body: unknown,
): { items: TraceListItem[]; nextCursor: string | null } {
  const raw = (body as { items?: unknown; next_cursor?: unknown }) ?? {};
  const items: TraceListItem[] = [];
  if (Array.isArray(raw.items)) {
    for (const it of raw.items) {
      if (
        it !== null && typeof it === "object" &&
        typeof (it as Record<string, unknown>).trace_id === "string" &&
        (it as Record<string, unknown>).trace_id !== ""
      ) {
        const rec = it as Record<string, unknown>;
        items.push({
          traceId: rec.trace_id as string,
          sessionId: typeof rec.session_id === "string" ? rec.session_id : "",
        });
      }
    }
  }
  const nextCursor =
    typeof raw.next_cursor === "string" && raw.next_cursor !== ""
      ? raw.next_cursor
      : null;
  return { items, nextCursor };
}
