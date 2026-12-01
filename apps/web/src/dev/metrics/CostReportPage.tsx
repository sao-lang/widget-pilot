/**
 * P1 成本报表页（2026-12-01 成本可视化收口，呼应市场要求 #8）：
 * GET /api/metrics/cost-report → 账面汇总卡 + 每日 tokens 柱图 +
 * 供应商/档位/生成路径/会话四个聚合表。权限 curator/admin（治理面同款）。
 */
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { fmtFloat, fmtInt, normalizeDaily, toBarHeights } from "./cost-report-utils.ts";
import { apiFetch } from "../../lib/apiClient.ts";

export interface DimRow {
  key: string;
  runs: number;
  tokens: number;
  iterations: number;
  tool_calls: number;
  sandbox_minutes: number;
}

export interface ProviderRow {
  provider: string;
  calls: number;
  tokens: number;
  avg_latency_ms: number;
}

export interface SessionRow {
  session_id: string;
  title: string;
  runs: number;
  tokens: number;
  last_at: string | null;
}

export interface CostReportData {
  range: string;
  summary: {
    runs: number;
    tokens: number;
    iterations: number;
    tool_calls: number;
    sandbox_minutes: number;
  };
  daily: { day: string; tokens: number; runs: number }[];
  by_tier: DimRow[];
  by_path: DimRow[];
  by_provider: ProviderRow[];
  top_sessions: SessionRow[];
}

const RANGES = ["7d", "30d"] as const;

const TH_STYLE: React.CSSProperties = {
  borderBottom: "1px solid #d1d5db", padding: "4px 10px", textAlign: "left",
};
const TD_STYLE: React.CSSProperties = { padding: "4px 10px" };

function DimTable({ title, rows }: { title: string; rows: DimRow[] }) {
  return (
    <section>
      <h3 style={{ margin: "16px 0 6px" }}>{title}</h3>
      <table style={{ borderCollapse: "collapse" }}>
        <thead>
          <tr>
            {["维度", "runs", "tokens", "迭代", "工具调用", "沙箱分钟"].map((h) => (
              <th key={h} style={TH_STYLE}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 && (
            <tr><td style={TD_STYLE} colSpan={6}>窗口内无数据</td></tr>
          )}
          {rows.map((r) => (
            <tr key={r.key}>
              <td style={TD_STYLE}>{r.key}</td>
              <td style={TD_STYLE}>{fmtInt(r.runs)}</td>
              <td style={TD_STYLE}>{fmtInt(r.tokens)}</td>
              <td style={TD_STYLE}>{fmtInt(r.iterations)}</td>
              <td style={TD_STYLE}>{fmtInt(r.tool_calls)}</td>
              <td style={TD_STYLE}>{fmtFloat(r.sandbox_minutes)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

export default function CostReportPage() {
  const [range, setRange] = useState<string>("7d");
  const query = useQuery({
    queryKey: ["cost-report", range],
    queryFn: () => apiFetch<CostReportData>(`/api/metrics/cost-report?range=${encodeURIComponent(range)}`),
  });

  const data = query.data;
  const daily = data ? normalizeDaily(data.daily) : [];
  const barHeights = toBarHeights(daily.map((d) => d.tokens));
  

  return (
    <div style={{ padding: 16, fontFamily: "system-ui, sans-serif" }}>
      <h2 style={{ margin: "0 0 12px" }}>成本报表（账面四维 + 供应商口径）</h2>
      <div style={{ display: "flex", gap: 8, marginBottom: 12 }}>
        <select value={range} onChange={(e) => setRange(e.target.value)} aria-label="时间窗口">
          {RANGES.map((r) => <option key={r} value={r}>{r}</option>)}
        </select>
      </div>
      {query.isError && (
        <div role="alert">
          加载失败：{(query.error as Error).message}
          {typeof (query.error as { status?: number }).status === "number"
            && (query.error as { status?: number }).status === 403 && "（需 curator/admin）"}
        </div>
      )}
      {data && (
        <>
          <div style={{ display: "flex", gap: 12, flexWrap: "wrap", marginBottom: 8 }}>
            {[
              ["生成 runs", fmtInt(data.summary.runs)],
              ["Tokens", fmtInt(data.summary.tokens)],
              ["迭代轮次", fmtInt(data.summary.iterations)],
              ["工具调用", fmtInt(data.summary.tool_calls)],
              ["沙箱分钟", fmtFloat(data.summary.sandbox_minutes)],
            ].map(([label, value]) => (
              <div key={label}
                   style={{ border: "1px solid #d1d5db", borderRadius: 8, padding: "8px 14px", minWidth: 120 }}>
                <div style={{ color: "#6b7280", fontSize: 12 }}>{label}</div>
                <div style={{ fontSize: 20, fontWeight: 600 }}>{value}</div>
              </div>
            ))}
          </div>

          <h3 style={{ margin: "16px 0 6px" }}>每日 Tokens（按天合计）</h3>
          {daily.length === 0 ? (
            <div style={{ color: "#6b7280" }}>窗口内无数据</div>
          ) : (
            <div style={{ display: "flex", alignItems: "flex-end", gap: 6, height: 120, marginBottom: 4 }}
                 aria-label="每日 tokens 柱图">
              {daily.map((d, i) => (
                <div key={d.day} style={{ display: "flex", flexDirection: "column", alignItems: "center" }}
                     title={`${d.day}: ${fmtInt(d.tokens)} tokens / ${d.runs} runs`}>
                  <div style={{
                    width: 28, height: Math.max(barHeights[i] ?? 0, 2),
                    background: "#3b82f6", borderRadius: 3,
                  }} />
                  <span style={{ fontSize: 10, color: "#6b7280" }}>{d.day}</span>
                </div>
              ))}
            </div>
          )}

          <DimTable title="按模型档位（model_tier）" rows={data.by_tier} />
          <DimTable title="按生成路径（generation_path）" rows={data.by_path} />

          <h3 style={{ margin: "16px 0 6px" }}>按供应商（CALL_MODEL span 口径）</h3>
          <table style={{ borderCollapse: "collapse" }}>
            <thead>
              <tr>
                {["供应商", "调用次数", "tokens", "平均时延 ms"].map((h) => (
                  <th key={h} style={TH_STYLE}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.by_provider.length === 0 && (
                <tr><td style={TD_STYLE} colSpan={4}>窗口内无模型调用</td></tr>
              )}
              {data.by_provider.map((r) => (
                <tr key={r.provider}>
                  <td style={TD_STYLE}>{r.provider}</td>
                  <td style={TD_STYLE}>{fmtInt(r.calls)}</td>
                  <td style={TD_STYLE}>{fmtInt(r.tokens)}</td>
                  <td style={TD_STYLE}>{fmtFloat(r.avg_latency_ms)}</td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3 style={{ margin: "16px 0 6px" }}>会话 Top 10（按 tokens）</h3>
          <table style={{ borderCollapse: "collapse" }}>
            <thead>
              <tr>
                {["会话", "runs", "tokens", "最近活动"].map((h) => (
                  <th key={h} style={TH_STYLE}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.top_sessions.length === 0 && (
                <tr><td style={TD_STYLE} colSpan={4}>窗口内无数据</td></tr>
              )}
              {data.top_sessions.map((r) => (
                <tr key={r.session_id}>
                  <td style={TD_STYLE}>{r.title}</td>
                  <td style={TD_STYLE}>{fmtInt(r.runs)}</td>
                  <td style={TD_STYLE}>{fmtInt(r.tokens)}</td>
                  <td style={TD_STYLE}>{r.last_at ? r.last_at.slice(0, 19).replace("T", " ") : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </div>
  );
}
