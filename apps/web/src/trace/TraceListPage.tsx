/**
 * ADR-028 目标11：跨会话 trace 列表页。
 *
 * GET /api/traces（since/until/session_id/task_id/node_type/importance/limit
 * 多条件筛选）→ 列表；点击条目跳 ?traceId=xxx 详情页。
 */
import { useEffect, useState } from "react";

import { normalizeTraceItems, traceSearchQuery } from "./trace-list-utils.ts";
import type { TraceSearchFilters } from "./trace-list-utils.ts";

const THEME = {
  card: "#ffffff",
  textMain: "#1a1a2e",
  textSub: "#6b7280",
  primary: "#4f46e5",
  radius: 12,
  shadow: "0 1px 4px rgba(0,0,0,0.08)",
};

interface ListError {
  status: number;
  message: string;
}

function authHeaders(): Record<string, string> {
  // 与 useTrace.authHeaders 同款（token 读 localStorage wp_access_token）。
  const token = typeof localStorage !== "undefined"
    ? localStorage.getItem("wp_access_token")
    : null;
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function fetchTraceList(
  filters: TraceSearchFilters,
): Promise<{ items: { traceId: string; sessionId: string }[]; nextCursor: string | null }> {
  const resp = await fetch(`/api/traces?${traceSearchQuery(filters)}`, {
    headers: authHeaders(),
  });
  if (!resp.ok) {
    let message = `HTTP ${resp.status}`;
    try {
      const body = await resp.json();
      if (typeof body?.detail === "string") message = body.detail;
    } catch { /* 非 JSON 错误体 */ }
    throw { status: resp.status, message } as ListError;
  }
  const body = await resp.json();
  return normalizeTraceItems(body?.data ?? body);
}

export default function TraceListPage() {
  const [filters, setFilters] = useState<TraceSearchFilters>({});
  const [items, setItems] = useState<
    { traceId: string; sessionId: string }[]
  >([]);
  const [error, setError] = useState<ListError | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    fetchTraceList(filters)
      .then((r) => {
        if (!alive) return;
        setItems(r.items);
        setError(null);
      })
      .catch((e: ListError) => {
        if (alive) setError(e);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [filters]);

  const set = (patch: Partial<TraceSearchFilters>) =>
    setFilters((prev) => ({ ...prev, ...patch }));

  return (
    <div style={{ minHeight: "100vh", background: "#f5f6fa", padding: 16 }}>
      <div style={{ fontSize: 16, fontWeight: 700, color: THEME.textMain, marginBottom: 12 }}>
        链路追踪 · 跨会话查询
      </div>

      {/* 筛选区（GET /api/traces 多条件） */}
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          gap: 8,
          marginBottom: 12,
          padding: 12,
          background: THEME.card,
          borderRadius: THEME.radius,
          boxShadow: THEME.shadow,
        }}
      >
        <input
          aria-label="trace 时间起点"
          placeholder="since（ISO 日期）"
          value={filters.since ?? ""}
          onChange={(e) => set({ since: e.target.value || undefined })}
          style={inputStyle}
        />
        <input
          aria-label="trace 时间终点"
          placeholder="until（ISO 日期）"
          value={filters.until ?? ""}
          onChange={(e) => set({ until: e.target.value || undefined })}
          style={inputStyle}
        />
        <input
          aria-label="会话 id 筛选"
          placeholder="session_id"
          value={filters.sessionId ?? ""}
          onChange={(e) => set({ sessionId: e.target.value || undefined })}
          style={inputStyle}
        />
        <input
          aria-label="任务 id 筛选"
          placeholder="task_id"
          value={filters.taskId ?? ""}
          onChange={(e) => set({ taskId: e.target.value || undefined })}
          style={inputStyle}
        />
        <select
          aria-label="节点类型筛选"
          value={filters.nodeType ?? ""}
          onChange={(e) => set({ nodeType: e.target.value || undefined })}
          style={inputStyle}
        >
          <option value="">节点类型：全部</option>
          {["HTTP_ENTRY", "DISPATCH", "INTERPRET", "CALL_MODEL", "WRITE_BACK", "TERMINAL"].map(
            (nt) => (
              <option key={nt} value={nt}>{nt}</option>
            ),
          )}
        </select>
        <select
          aria-label="分级筛选"
          value={filters.importance ?? ""}
          onChange={(e) => set({ importance: e.target.value || undefined })}
          style={inputStyle}
        >
          <option value="">分级：全部</option>
          {["P0", "P1", "P2"].map((imp) => (
            <option key={imp} value={imp}>{imp}</option>
          ))}
        </select>
        <button
          type="button"
          aria-label="清空筛选"
          onClick={() => setFilters({})}
          style={{ ...inputStyle, cursor: "pointer" }}
        >
          清空
        </button>
      </div>

      {/* 列表 */}
      {loading && <div style={{ color: THEME.textSub, fontSize: 13 }}>加载中…</div>}
      {error !== null && (
        <div style={{ color: "#c0392b", fontSize: 13 }}>
          查询失败（{error.status}）：{error.message}
        </div>
      )}
      {!loading && error === null && items.length === 0 && (
        <div style={{ color: THEME.textSub, fontSize: 13 }}>无匹配 trace</div>
      )}
      {items.map((it) => (
        <a
          key={it.traceId}
          href={`?traceId=${encodeURIComponent(it.traceId)}`}
          style={{
            display: "block",
            margin: "6px 0",
            padding: "10px 14px",
            background: THEME.card,
            borderRadius: THEME.radius,
            boxShadow: THEME.shadow,
            textDecoration: "none",
            color: THEME.textMain,
            fontSize: 13,
          }}
        >
          <b style={{ color: THEME.primary }}>{it.traceId}</b>
          {it.sessionId !== "" && (
            <span style={{ color: THEME.textSub }}> · 会话 {it.sessionId}</span>
          )}
        </a>
      ))}
    </div>
  );
}

const inputStyle: React.CSSProperties = {
  padding: "6px 10px",
  borderRadius: 8,
  border: "1px solid #d9dbe8",
  fontSize: 13,
  background: "#fff",
  color: THEME.textMain,
};
