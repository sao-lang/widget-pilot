/**
 * M17 §回放：时间线拖动回看（纯展示组件，状态由调用方持有）。
 *
 * range input 渲染；选中条目高亮；回调 onSelect(seq) 交调用方接线
 * （M18 中通常写入 ui-store.setScrubberSeq）。
 */
import { useState } from "react";

import type { TimelineEntry } from "../state/replay.ts";

interface Props {
  entries: TimelineEntry[];
  onSelect: (seq: number) => void;
  className?: string;
}

export default function TimelineScrubber({ entries, onSelect, className }: Props) {
  const [selected, setSelected] = useState<number | null>(null);

  if (entries.length === 0) return null;

  const selectedIndex =
    selected !== null
      ? Math.max(
          0,
          entries.findIndex((e) => e.seq === selected),
        )
      : 0;

  return (
    <div className={className} aria-label="时间线回看">
      <input
        type="range"
        min={0}
        max={entries.length - 1}
        step={1}
        value={selectedIndex}
        aria-label="回看位置"
        onChange={(e) => {
          const entry = entries[Number(e.target.value)];
          if (!entry) return;
          setSelected(entry.seq);
          onSelect(entry.seq);
        }}
      />
      <ol aria-label="时间线条目">
        {entries.map((entry, i) => (
          <li
            key={entry.seq}
            data-seq={entry.seq}
            aria-current={i === selectedIndex ? "true" : undefined}
            style={{
              fontWeight: i === selectedIndex ? 700 : 400,
              background: i === selectedIndex ? "#eef" : "transparent",
            }}
          >
            <code>{entry.kind}</code> seq={entry.seq}
            {entry.phase ? ` · ${entry.phase}` : ""}
            {entry.done ? " · 终态" : ""}
          </li>
        ))}
      </ol>
    </div>
  );
}
