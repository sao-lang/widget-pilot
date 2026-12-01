/**
 * M18 §链路追踪：Span 瀑布图（@tanstack/react-virtual 虚拟化）。
 *
 * 每行 = span 条：start_ts / duration_ms 归一化到公共时间轴；
 * 行上显示 segment + name + duration + status 色条；选中行高亮。
 */
import { useRef } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";

import { statusColor, type SpanNode } from "./types.ts";

interface Props {
  spans: SpanNode[];
  selectedSpanId?: string | null;
  onSelect: (spanId: string) => void;
  className?: string;
}

const ROW_HEIGHT = 32;

/** ISO 时间戳 → ms；解析失败返回 NaN（渲染时兜底为最小条）。 */
function toMs(ts: string): number {
  return Date.parse(ts);
}

export default function SpanWaterfall({ spans, selectedSpanId, onSelect, className }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  const starts = spans.map((s) => toMs(s.start_ts)).filter((n) => Number.isFinite(n));
  const ends = spans.map((s) => {
    const end = s.end_ts ? toMs(s.end_ts) : NaN;
    const dur = typeof s.duration_ms === "number" ? s.duration_ms : NaN;
    const st = toMs(s.start_ts);
    if (Number.isFinite(end)) return end;
    if (Number.isFinite(st) && Number.isFinite(dur)) return st + dur;
    return NaN;
  }).filter((n) => Number.isFinite(n));

  const t0 = starts.length > 0 ? Math.min(...starts) : 0;
  const t1 = ends.length > 0 ? Math.max(...ends) : t0 + 1;
  const span = Math.max(1, t1 - t0);

  const virtualizer = useVirtualizer({
    count: spans.length,
    getScrollElement: () => containerRef.current,
    estimateSize: () => ROW_HEIGHT,
    overscan: 10,
  });

  return (
    <div className={className} aria-label="Span 瀑布图">
      <div
        ref={containerRef}
        style={{ height: Math.min(320, Math.max(spans.length * ROW_HEIGHT, ROW_HEIGHT)), overflowY: "auto", position: "relative" }}
      >
        <div style={{ height: virtualizer.getTotalSize(), position: "relative" }}>
          {virtualizer.getVirtualItems().map((vRow) => {
            const s = spans[vRow.index]!;
            const st = toMs(s.start_ts);
            const dur = typeof s.duration_ms === "number" ? s.duration_ms : null;
            const left = Number.isFinite(st) ? ((st - t0) / span) * 100 : 0;
            const widthPct = dur !== null && dur > 0 ? (dur / span) * 100 : 0.5;
            const color = statusColor(s.status);
            const selected = selectedSpanId === s.span_id;
            return (
              <div
                key={s.span_id}
                data-span-id={s.span_id}
                role="button"
                tabIndex={0}
                aria-label={`${s.segment} ${s.name} ${s.status}`}
                aria-current={selected ? "true" : undefined}
                onClick={() => onSelect(s.span_id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") onSelect(s.span_id);
                }}
                style={{
                  position: "absolute",
                  top: 0,
                  left: 0,
                  width: "100%",
                  height: ROW_HEIGHT,
                  transform: `translateY(${vRow.start}px)`,
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  paddingInline: 4,
                  background: selected ? "#eef" : "transparent",
                  cursor: "pointer",
                  boxSizing: "border-box",
                }}
              >
                <span style={{ width: 180, flexShrink: 0, fontSize: 12, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  <code>{s.segment}</code> · {s.name}
                </span>
                <span style={{ position: "relative", flex: 1, height: 12, background: "#f4f4f4", borderRadius: 3 }}>
                  <span
                    style={{
                      position: "absolute",
                      left: `${Math.min(left, 99.5)}%`,
                      width: `${widthPct}%`,
                      height: "100%",
                      background: color,
                      borderRadius: 3,
                    }}
                    title={`${s.status}${dur !== null ? ` · ${dur}ms` : ""}`}
                  />
                </span>
                <span style={{ width: 72, flexShrink: 0, fontSize: 12, textAlign: "right" }}>
                  {dur !== null ? `${dur}ms` : "—"}
                </span>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
