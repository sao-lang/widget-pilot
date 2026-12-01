/**
 * M18 §链路追踪：事件摘要行列表（seq + kind + phase）。
 *
 * - 未知 kind 渲染灰块「未知类型」（I9，不吞事件）；
 * - scrubberSeq 缺省从 ui-store 读，选中行高亮；
 * - 点击行写回 ui-store.setScrubberSeq 并回调 onSelect —— 与
 *   PipelineGraph/SpanWaterfall 组成 seq↔span 双向联动（I3）。
 */
import { useState } from "react";

import { KNOWN_KINDS } from "../../state/session-view.ts";
import { useUiStore } from "../../state/ui-store.ts";
import type { AgentEventSummary, AlignEntry } from "./types.ts";

interface Props {
  events: AgentEventSummary[];
  alignment: AlignEntry[];
  /** 覆盖 ui-store 的 scrubberSeq（受控用法）；缺省读 store */
  scrubberSeq?: number | null;
  onSelect?: (seq: number) => void;
  className?: string;
}

export default function TraceTimeline({
  events,
  alignment,
  scrubberSeq,
  onSelect,
  className,
}: Props) {
  const storeSeq = useUiStore((s) => s.scrubberSeq);
  const setScrubberSeq = useUiStore((s) => s.setScrubberSeq);
  const [localSeq, setLocalSeq] = useState<number | null>(null);

  const active = scrubberSeq !== undefined ? scrubberSeq : (storeSeq ?? localSeq);

  const spanBySeq = new Map<number, string | null>();
  for (const a of alignment) spanBySeq.set(a.seq, a.span_id ?? null);

  return (
    <ol className={className} aria-label="事件摘要时间线">
      {events.map((e) => {
        const known = KNOWN_KINDS.has(e.kind);
        const selected = active === e.seq;
        return (
          <li
            key={e.seq}
            data-seq={e.seq}
            aria-current={selected ? "true" : undefined}
            style={{
              fontWeight: selected ? 700 : 400,
              background: selected ? "#eef" : "transparent",
              cursor: "pointer",
            }}
            onClick={() => {
              setLocalSeq(e.seq);
              setScrubberSeq(e.seq);
              onSelect?.(e.seq);
            }}
          >
            {known ? (
              <>
                <code>{e.kind}</code> seq={e.seq} · {e.phase}
                {spanBySeq.has(e.seq) && spanBySeq.get(e.seq)
                  ? ` · span=${spanBySeq.get(e.seq)}`
                  : ""}
              </>
            ) : (
              <span style={{ background: "#ddd", padding: "0 6px", borderRadius: 3 }} title="未知类型">
                未知类型 · seq={e.seq}
              </span>
            )}
          </li>
        );
      })}
    </ol>
  );
}
