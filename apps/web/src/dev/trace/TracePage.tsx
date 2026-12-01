/**
 * M18 §链路追踪：TracePage —— useTrace 状态机驱动的组合页。
 *
 * 组成：PipelineGraph + SpanWaterfall + TraceTimeline + TraceDetail + ExportButton。
 * 三态文案：LOADING（加载中）/ EMPTY（暂无 span，非错误）/ ERROR（失败可重试）。
 * seq↔span 双向联动（I3）：事件行点击 seq → alignment 解析 span_id → 瀑布图选中。
 */
import { useMemo, useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import ExportButton from "./ExportButton.tsx";
import PipelineGraph from "./PipelineGraph.tsx";
import SpanWaterfall from "./SpanWaterfall.tsx";
import TraceDetail from "./TraceDetail.tsx";
import TraceTimeline from "./TraceTimeline.tsx";
import { useTrace } from "./api/useTrace.ts";
import type { SpanNode } from "./types.ts";

interface Props {
  traceId: string;
}

export default function TracePage({ traceId }: Props) {
  // 独立 QueryClient：App 尚无全局 Provider，页内自持（同库单例语义）
  const client = useMemo(() => new QueryClient(), []);
  const { view, state, error, refetch } = useTrace(traceId);
  const [selectedStep, setSelectedStep] = useState<string | null>(null);
  const [selectedSpanId, setSelectedSpanId] = useState<string | null>(null);

  const content = () => {
    if (state === "IDLE") return <p>未指定 trace</p>;
    if (state === "LOADING") return <p aria-busy="true">链路加载中…</p>;
    if (state === "EMPTY") return <p>该 trace 暂无 span 数据（非错误）</p>;
    if (state === "ERROR") {
      return (
        <p role="alert">
          链路加载失败：{error?.message ?? "未知错误"}{" "}
          <button type="button" onClick={refetch}>重试</button>
        </p>
      );
    }
    if (!view) return null;

    // seq → span 双向联动：alignment 找到事件对应 span，缺省用同 seq 的 span
    const selectSeq = (seq: number) => {
      const aligned = view.alignment.find((a) => a.seq === seq)?.span_id;
      const fallback = view.spans.find((s: SpanNode) => s.seq === seq)?.span_id;
      const target = aligned ?? fallback;
      if (target) setSelectedSpanId(target);
    };

    const selectedSpan = view.spans.find((s) => s.span_id === selectedSpanId);
    // 护栏命中展示策略（拷问修复）：GuardHit.stage 迁移固定 INPUT（0007）且
    // hit↔span 关联字段（seq）未采集——按 stage===segment 过滤会基本失效。
    // 诚实降级：始终展示 trace 内全量命中；关联采集登记缺口文档。
    const spanGuardHits = view.guard_hits;

    return (
      <div style={{ display: "grid", gap: 16 }}>
        <p>
          outcome={view.outcome}
          {view.reason_code ? ` · reason=${view.reason_code}` : ""}
          · hash_chain={view.hash_chain_ok ? "OK" : "BROKEN"}
          · upto_seq={view.data_upto_seq}
        </p>
        <PipelineGraph
          pipeline={view.pipeline}
          selected={selectedStep}
          onSelect={setSelectedStep}
        />
        <SpanWaterfall
          spans={view.spans}
          selectedSpanId={selectedSpanId}
          onSelect={setSelectedSpanId}
        />
        <TraceTimeline events={view.events} alignment={view.alignment} onSelect={selectSeq} />
        <TraceDetail
          span={selectedSpan}
          guardHits={spanGuardHits}
          costs={view.costs}
          evidenceNote="请核对 pipeline 对应步骤的 evidence 是否落库"
        />
        <ExportButton traceId={traceId} />
      </div>
    );
  };

  return (
    <QueryClientProvider client={client}>
      <section aria-label="链路追踪">
        <h2>链路追踪 {traceId}</h2>
        {content()}
      </section>
    </QueryClientProvider>
  );
}
