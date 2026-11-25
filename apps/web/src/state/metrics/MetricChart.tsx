/**
 * M17 §指标：分布可视化（Recharts）——报分布不报单点。
 *
 * 散点呈现样本分布；置信区间（p50/lo/hi）画水平参考线；
 * 无样本时渲染「暂无样本」占位，不渲染空图。
 */
import {
  CartesianGrid,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

export interface MetricSeries {
  name: string;
  points: number[];
}

export interface MetricCi {
  /** 中位数 */
  p50: number;
  /** 区间下界 */
  lo: number;
  /** 区间上界 */
  hi: number;
}

interface Props {
  series: MetricSeries[];
  ci?: MetricCi[];
  className?: string;
}

const SERIES_COLORS = ["#3b82f6", "#10b981", "#f59e0b", "#ef4444"];

export default function MetricChart({ series, ci, className }: Props) {
  const hasSamples = series.some((s) => s.points.length > 0);
  if (!hasSamples) {
    return <div className={className}>暂无样本</div>;
  }

  // 散点数据：x = 样本序号，y = 样本值（每条 series 独立着色）
  const scatterData = series.flatMap((s, si) =>
    s.points.map((y, i) => ({ x: i, y, series: s.name, fill: SERIES_COLORS[si % SERIES_COLORS.length] })),
  );

  return (
    <div className={className} style={{ width: "100%", height: 240 }} aria-label="指标分布">
      <ResponsiveContainer>
        <ScatterChart margin={{ top: 12, right: 16, bottom: 8, left: 8 }}>
          <CartesianGrid strokeDasharray="3 3" />
          <XAxis dataKey="x" name="样本序号" allowDecimals={false} />
          <YAxis dataKey="y" name="值" />
          <Tooltip />
          <Scatter name={series.map((s) => s.name).join("/")} data={scatterData} fill="#3b82f6" />
          {(ci ?? []).map((c, i) => (
            // 每条 CI 画三根参考线：p50 实线、lo/hi 虚线（报区间不报单点）
            [
              <ReferenceLine key={`p50-${i}`} y={c.p50} stroke="#dc2626" label={`p50=${c.p50}`} />,
              <ReferenceLine key={`lo-${i}`} y={c.lo} stroke="#dc2626" strokeDasharray="4 4" label={`lo=${c.lo}`} />,
              <ReferenceLine key={`hi-${i}`} y={c.hi} stroke="#dc2626" strokeDasharray="4 4" label={`hi=${c.hi}`} />,
            ]
          ))}
        </ScatterChart>
      </ResponsiveContainer>
    </div>
  );
}
