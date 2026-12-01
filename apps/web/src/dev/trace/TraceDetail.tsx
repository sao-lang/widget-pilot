/**
 * M18 §链路追踪：选中 span 详情面板。
 *
 * - span attrs / 耗时 / 状态；
 * - 护栏命中四字段（hit_type / judgement / excerpt / stage）；
 * - 成本行（按 run 聚合）；
 * - FAILED/DENIED 且无证据 refs 时显示「证据缺失」告警条（I8/V8）。
 */
import type { CostView, GuardHitView, SpanNode } from "./types.ts";

interface Props {
  span?: SpanNode;
  guardHits: GuardHitView[];
  costs: CostView[];
  /** 证据缺失时追加说明（如指引去看哪份产物） */
  evidenceNote?: string;
  className?: string;
}

/** 证据 refs 判定：span.attrs.evidence_refs 为非空数组即视为有证据。 */
function hasEvidenceRefs(span: SpanNode): boolean {
  const refs = span.attrs?.["evidence_refs"];
  return Array.isArray(refs) && refs.length > 0;
}

export default function TraceDetail({ span, guardHits, costs, evidenceNote, className }: Props) {
  const missingEvidence =
    (span?.status === "FAILED" || span?.status === "DENIED") &&
    !hasEvidenceRefs(span);

  return (
    <section className={className} aria-label="Span 详情">
      {span ? (
        <>
          <h3>
            <code>{span.segment}</code> · {span.name} ·{" "}
            <span style={{ color: span.status === "FAILED" || span.status === "DENIED" ? "#c62828" : undefined }}>
              {span.status}
            </span>
          </h3>
          <p>
            耗时：{typeof span.duration_ms === "number" ? `${span.duration_ms}ms` : "—"}
            {" · "}seq={span.seq}
          </p>
          <pre aria-label="span attrs" style={{ fontSize: 12, overflowX: "auto" }}>
            {JSON.stringify(span.attrs ?? {}, null, 2)}
          </pre>
          {missingEvidence && (
            <div role="alert" style={{ background: "#fdecea", color: "#c62828", padding: "6px 10px", borderRadius: 4 }}>
              证据缺失{evidenceNote ? `：${evidenceNote}` : ""}
            </div>
          )}
        </>
      ) : (
        <p>未选中 span（点击瀑布图查看详情）</p>
      )}

      <h4 aria-label="护栏命中">护栏命中</h4>
      {guardHits.length === 0 && <p>无命中</p>}
      <ul>
        {guardHits.map((h, i) => (
          <li key={`${h.rule_id}-${i}`}>
            <code>{h.hit_type}</code> · stage={h.stage} · {h.judgement}
            <blockquote style={{ fontSize: 12, marginInlineStart: 12 }}>{h.excerpt}</blockquote>
          </li>
        ))}
      </ul>

      <h4 aria-label="成本">成本</h4>
      {costs.length === 0 && <p>无记录</p>}
      <ul>
        {costs.map((c) => (
          <li key={c.run_id}>
            run={c.run_id} · {c.model_tier} · tokens={c.tokens} · iter={c.iterations} ·
            tools={c.tool_calls} · sandbox={c.sandbox_minutes}min · path={c.generation_path}
          </li>
        ))}
      </ul>
    </section>
  );
}
