/**
 * ADR-008 §7：ReasoningPanel（第 11 通道）。
 *
 * - L2 HARNESS_DETERMINISTIC：默认可见的过程解释
 * - L1 PROVIDER_SUMMARY：默认折叠，点击展开（aria-expanded / aria-live）
 * - redacted/truncated 展示徽标，不尝试还原
 * - 遵循 prefers-reduced-motion（纯 CSS，无动画抢焦点）
 */
import { useState } from "react";

import type { ReasoningSegment, ReasoningView } from "../state/session-view.ts";

interface Props {
  view: ReasoningView;
  className?: string;
}

function badges(segment: ReasoningSegment) {
  return (
    <>
      {segment.redacted && <span title="命中敏感过滤">已脱敏</span>}{" "}
      {segment.truncated && <span title="触达限长">已截断</span>}
    </>
  );
}

export default function ReasoningPanel({ view, className }: Props) {
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const segments = [...view.segments.entries()];

  if (segments.length === 0) return null;

  const toggle = (id: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <section className={className ?? "reasoning-panel"} aria-label="推理过程">
      {segments.map(([id, segment]) => {
        const isL1 = segment.source === "PROVIDER_SUMMARY";
        const open = !isL1 || expanded.has(id);
        return (
          <article key={id} data-segment={id}>
            {isL1 ? (
              <button
                type="button"
                aria-expanded={open}
                onClick={() => toggle(id)}
              >
                查看推理摘要{segment.final ? "" : "（生成中）"}
              </button>
            ) : (
              <strong aria-label="过程解释">过程</strong>
            )}
            <div aria-live="polite" hidden={!open}>
              <code>{segment.text}</code> {badges(segment)}
            </div>
          </article>
        );
      })}
    </section>
  );
}
