/**
 * M11 §9.4 SLO 面 / M17 MetricChart 数据源：指标趋势页（图表形式看趋势）。
 *
 * 维度：tokens / iterations / tool_calls / sandbox_minutes（成本账，按天 P50/P95/均值）
 * 与 span_duration_ms（span 时延）。权限 curator/admin（治理面同款）。
 */
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import MetricChart, { type MetricCi, type MetricSeries } from "../../state/metrics/MetricChart";

const ACCESS_TOKEN_KEY = "wp_access_token";

export interface TrendsData {
  metric: string;
  range: string;
  days: string[];
  series: MetricSeries[];
  samples: number[];
  ci: MetricCi[];
  n: number;
}

class TrendsApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function fetchTrends(metric: string, range: string): Promise<TrendsData> {
  const resp = await fetch(
    `/api/metrics/trends?metric=${encodeURIComponent(metric)}&range=${encodeURIComponent(range)}`,
    { headers: { Authorization: `Bearer ${localStorage.getItem(ACCESS_TOKEN_KEY) ?? ""}` } },
  );
  const body = (await resp.json()) as { code: string; message: string; data?: TrendsData };
  if (!resp.ok || body.code !== "OK" || !body.data) {
    throw new TrendsApiError(resp.status, body.message || `HTTP ${resp.status}`);
  }
  return body.data;
}

const METRICS = [
  { key: "tokens", label: "Token 消耗" },
  { key: "iterations", label: "迭代轮次" },
  { key: "tool_calls", label: "工具调用" },
  { key: "sandbox_minutes", label: "沙箱分钟" },
  { key: "span_duration_ms", label: "Span 时延 ms" },
] as const;

const RANGES = ["7d", "30d"] as const;

export default function MetricsTrendPage() {
  const [metric, setMetric] = useState<string>("tokens");
  const [range, setRange] = useState<string>("7d");
  const query = useQuery({
    queryKey: ["metrics-trends", metric, range],
    queryFn: () => fetchTrends(metric, range),
  });

  return (
    <div style={{ padding: 16, fontFamily: "system-ui, sans-serif" }}>
      <h2 style={{ margin: "0 0 12px" }}>指标趋势（按天分桶）</h2>
      <div style={{ display: "flex", gap: 8, marginBottom: 12 }}>
        <select value={metric} onChange={(e) => setMetric(e.target.value)}
                aria-label="指标维度">
          {METRICS.map((m) => (
            <option key={m.key} value={m.key}>{m.label}</option>
          ))}
        </select>
        <select value={range} onChange={(e) => setRange(e.target.value)} aria-label="时间窗口">
          {RANGES.map((r) => <option key={r} value={r}>{r}</option>)}
        </select>
      </div>
      {query.isError && (
        <div role="alert">
          加载失败：{(query.error as TrendsApiError).message}
          {query.error instanceof TrendsApiError && query.error.status === 403 && "（需 curator/admin）"}
        </div>
      )}
      {query.data && (
        <>
          <div style={{ color: "#6b7280", marginBottom: 8 }}>
            窗口 {query.data.range} · 样本 n={query.data.n} ·
            全窗 P50={query.data.ci[0]?.p50.toFixed(1)} /
            CI[{query.data.ci[0]?.lo.toFixed(1)}, {query.data.ci[0]?.hi.toFixed(1)}]
          </div>
          <MetricChart series={query.data.series} ci={query.data.ci} />
          <table style={{ marginTop: 16, borderCollapse: "collapse" }}>
            <thead>
              <tr>
                {["日期", "P50", "P95", "均值"].map((h) => (
                  <th key={h} style={{ borderBottom: "1px solid #d1d5db", padding: "4px 10px" }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {query.data.days.map((d, i) => (
                <tr key={d}>
                  <td style={{ padding: "4px 10px" }}>{d}</td>
                  {query.data.series.map((s) => (
                    <td key={s.name} style={{ padding: "4px 10px" }}>
                      {s.points[i]?.toFixed(1)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </div>
  );
}
