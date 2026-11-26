/**
 * M15 transport 层：fetch ReadableStream SSE 客户端（M15 §2.3 sseClient + frameDecoder）。
 *
 * 为什么不用 EventSource：M04 `current_user` 走 Authorization Bearer 头，
 * EventSource 无法注入请求头 → 必须按设计 §6.4 要点 ⑤ 用原生 fetch。
 *
 * 职责：UTF-8 流式解码（多字节跨帧不损坏）+ `\n\n` 分帧 + 半帧缓存（上限）
 * + 心跳识别 + 显式 done/error 终态 + Last-Event-ID 续传。主动 abort 不重连。
 */

/** 单帧解析结果（心跳不进业务事件）。 */
export type ParsedFrame =
  | { type: "event"; id: number; kind: string; data: string }
  | { type: "heartbeat" }
  | { type: "done" }
  | { type: "error"; data: string };

const HALF_FRAME_MAX = 256 * 1024; // 半帧缓存上限：超大帧丢弃防内存膨胀（M15 §6.5）

/** 分帧器：`\n\n` 切帧 + 半帧缓存 + TextDecoder 流式解码。纯类，无副作用。 */
export class FrameDecoder {
  private buf = "";
  private decoder = new TextDecoder("utf-8");
  droppedFrames = 0;

  /** 喂入一块字节，返回解析出的完整帧序列。 */
  push(chunk: Uint8Array): ParsedFrame[] {
    this.buf += this.decoder.decode(chunk, { stream: true });
    if (this.buf.length > HALF_FRAME_MAX) {
      // 超大帧：丢弃缓存并计数（不抛异常，流继续）
      this.buf = "";
      this.droppedFrames += 1;
      return [];
    }
    const out: ParsedFrame[] = [];
    let idx: number;
    while ((idx = this.buf.indexOf("\n\n")) !== -1) {
      const raw = this.buf.slice(0, idx);
      this.buf = this.buf.slice(idx + 2);
      const frame = parseFrameText(raw);
      if (frame !== null) out.push(frame);
    }
    return out;
  }

  /** 流结束：冲掉解码器尾部状态；剩余半帧视为截断丢弃。 */
  finish(): void {
    try {
      this.decoder.decode();
    } catch {
      /* 尾字节非法 UTF-8 时静默 */
    }
    this.buf = "";
  }

  reset(): void {
    this.buf = "";
    this.decoder = new TextDecoder("utf-8");
    this.droppedFrames = 0;
  }
}

/** 解析一帧文本（SSE：id/event/data 行；`: xxx` 注释 = 心跳）。 */
export function parseFrameText(raw: string): ParsedFrame | null {
  let id = -1;
  let kind: string | null = null;
  const dataLines: string[] = [];
  for (const line of raw.split("\n")) {
    if (line.startsWith(":")) return { type: "heartbeat" };
    if (line.startsWith("id:")) {
      const v = Number.parseInt(line.slice(3).trim(), 10);
      if (!Number.isNaN(v)) id = v;
    } else if (line.startsWith("event:")) {
      kind = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (kind === null && dataLines.length === 0) return null;
  const data = dataLines.join("\n");
  if (kind === "done") return { type: "done" };
  if (kind === "error") return { type: "error", data };
  return { type: "event", id, kind: kind ?? "message", data };
}

export interface StreamEvent {
  seq: number;
  kind: string;
  /** 原始 data JSON 已解析；解析失败时为 null（单帧隔离丢弃）。 */
  payload: unknown;
  /** 事件里的 __branchId 保留键（ADR-012，M04 注入）。 */
  branchId?: string;
}

export interface OpenStreamArgs {
  sessionId: string;
  lastEventId: number;
  signal: AbortSignal;
  /** SSE 续传锚 runId（可选；服务端按 session 过滤）。 */
  runId?: string | null;
}

export interface StreamHandle {
  frames(): AsyncGenerator<StreamEvent | { kind: "__done" } | { kind: "__truncated" }>;
}

/**
 * 打开 SSE 流并逐事件产出。错误帧（kind=error）也作为业务事件产出——
 * 「错误作为流事件，不是静默断连」（M15 §4.4）。
 *
 * 终止条件：done 帧 → 生成器正常结束；连接关闭且无 done → 产出
 * `{ kind: "__truncated" }` 后结束（调用方决定是否重连）。
 */
export async function* streamEvents(args: OpenStreamArgs): AsyncGenerator<
  StreamEvent | { kind: "__done" } | { kind: "__truncated" }
> {
  const token = localStorage.getItem("wp_access_token") ?? "";
  const url = `/api/sessions/${encodeURIComponent(args.sessionId)}/events`;
  const headers: Record<string, string> = {
    Accept: "text/event-stream",
    Authorization: `Bearer ${token}`,
    "Last-Event-ID": String(args.lastEventId),
  };
  const resp = await fetch(url, { headers, signal: args.signal });
  if (!resp.ok || resp.body === null) {
    throw new Error(`SSE open failed: HTTP ${resp.status}`);
  }
  const decoder = new FrameDecoder();
  const reader = resp.body.getReader();
  let sawDone = false;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      for (const frame of decoder.push(value)) {
        if (frame.type === "heartbeat") continue;
        if (frame.type === "done") {
          sawDone = true;
          yield { kind: "__done" };
          return;
        }
        if (frame.type === "error") {
          yield { kind: "error", seq: -1, payload: safeJson(frame.data) };
          continue;
        }
        const payload = safeJson(frame.data);
        if (payload === null) continue; // 单帧隔离丢弃
        const branch =
          isRecord(payload) && typeof payload["__branchId"] === "string"
            ? (payload["__branchId"] as string)
            : undefined;
        yield { seq: frame.id, kind: frame.kind, payload, branchId: branch };
      }
    }
  } finally {
    decoder.finish();
    reader.releaseLock();
  }
  if (!sawDone) yield { kind: "__truncated" };
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}
