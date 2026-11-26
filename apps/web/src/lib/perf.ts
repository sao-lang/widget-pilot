/**
 * M12 底座：体验工程工具（rafBatch / windowedLog / telemetry）。
 *
 * - rafBatch：delta 先写 ref，rAF 批量 flush ≤60 次/秒（M15 要点③）
 * - windowedLog：日志窗口化 N 行 + 关键词高亮（§6.7）
 * - telemetry：关键路径埋点（TTFT/首事件/预览/中断/恢复），失败静默
 */

/** rAF 批处理：高频 push，回调每帧最多执行一次（≤60 次/秒天然成立）。 */
export function createRafBatch(flush: () => void): {
  schedule(): void;
  cancel(): void;
} {
  let scheduled = false;
  let handle = 0;
  const run = () => {
    scheduled = false;
    flush();
  };
  return {
    schedule() {
      if (scheduled) return;
      scheduled = true;
      // 浏览器用 rAF（帧对齐）；非 DOM 环境（node:test）退化为 ~60fps 定时器
      if (typeof requestAnimationFrame === "function") {
        handle = requestAnimationFrame(run);
      } else {
        handle = setTimeout(run, 16) as unknown as number;
      }
    },
    cancel() {
      if (scheduled) {
        if (typeof cancelAnimationFrame === "function") {
          cancelAnimationFrame(handle);
        } else {
          clearTimeout(handle);
        }
      }
      scheduled = false;
    },
  };
}

export interface LogLineView {
  text: string;
  /** 命中关键词的片段区间（供高亮渲染）。 */
  hits: { start: number; end: number }[];
}

/** 日志窗口化：只保留最近 maxRows 行 + 关键词命中区间标注。 */
export function windowedLog(
  lines: string[],
  maxRows: number,
  keywords: string[],
): LogLineView[] {
  const kept = lines.slice(-maxRows);
  return kept.map((text) => {
    const hits: { start: number; end: number }[] = [];
    for (const kw of keywords) {
      if (kw === "") continue;
      let from = 0;
      for (;;) {
        const idx = text.indexOf(kw, from);
        if (idx === -1) break;
        hits.push({ start: idx, end: idx + kw.length });
        from = idx + kw.length;
      }
    }
    return { text, hits };
  });
}

/** 埋点名（M12 §5.1；关键路径 5 类 + widget_error）。 */
export type TelemetryName =
  | "ttft"
  | "sse_first_event"
  | "preview_open"
  | "interrupt"
  | "recovery"
  | "widget_error"
  | "card_first_frame";

export interface TelemetryContext {
  sessionId: string;
  runId: string;
  traceId: string;
}

export interface TelemetryEvent extends TelemetryContext {
  name: TelemetryName;
  value: number;
  ts: string;
}

const SINK: TelemetryEvent[] = [];

/** 埋点：入内存环形缓冲（≤200 条），上报失败静默不影响主链路（M12 R8）。 */
export function track(name: TelemetryName, value: number, ctx: TelemetryContext): void {
  try {
    const event: TelemetryEvent = {
      name,
      value,
      ts: new Date().toISOString(),
      ...ctx,
    };
    SINK.push(event);
    if (SINK.length > 200) SINK.shift();
  } catch {
    /* 静默：埋点失败不影响渲染主链路 */
  }
}

/** 读取内存埋点（M11/调试消费；生产可替换为上报适配器）。 */
export function telemetrySnapshot(): readonly TelemetryEvent[] {
  return SINK;
}
