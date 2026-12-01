/**
 * ADR-030 BFF 核心纯逻辑（node:test 可测，零 DOM/网络依赖）：
 * HS256 access token 本地验签（与 control-plane 共享 JWT_SECRET 信任域；
 * BFF 不做 user_id 授权判定，只验会话真实性——§2.2 硬约束）→
 * 60s 短期 SSE ticket（HMAC 签名 + 服务端 ticket→JWT 单次消费映射）。
 *
 * 设计 §6.9 职责：OIDC/JWT session → 短期 SSE ticket、聚合首屏数据、
 * 统一错误映射。ticket 存在的意义：EventSource 无法带 Authorization 头，
 * 不能把长效 JWT 放 URL 参数——换短票、单次消费、服务端持有真令牌。
 */
import { createHmac, timingSafeEqual } from "node:crypto";

const TICKET_TTL_MS = 60_000;

export interface AccessClaims {
  sub: string;
  role: string;
  type: string;
  exp: number;
}

export type AuthFailure = "MALFORMED" | "BAD_SIGNATURE" | "EXPIRED" | "WRONG_TYPE";

export interface AuthSuccess {
  ok: true;
  claims: AccessClaims;
}
export interface AuthErrorResult {
  ok: false;
  code: AuthFailure;
}

function b64urlToJson(segment: string): Record<string, unknown> | null {
  try {
    const json = Buffer.from(segment, "base64url").toString("utf8");
    const parsed: unknown = JSON.parse(json);
    return typeof parsed === "object" && parsed !== null
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function sign(input: string, secret: string): string {
  return createHmac("sha256", secret).update(input).digest("base64url");
}

/** 验签 HS256 access token（JWT_SECRET 与 control-plane 同源）；失败折叠为错误码。 */
export function verifyAccessToken(
  token: string,
  secret: string,
  nowMs: number = Date.now(),
): AuthSuccess | AuthErrorResult {
  const parts = token.split(".");
  if (parts.length !== 3) return { ok: false, code: "MALFORMED" };
  const [head, body, sig] = parts;
  const header = b64urlToJson(head);
  if (header === null || header.alg !== "HS256") return { ok: false, code: "MALFORMED" };
  const expected = sign(`${head}.${body}`, secret);
  const a = Buffer.from(sig);
  const b = Buffer.from(expected);
  if (a.length !== b.length || !timingSafeEqual(a, b)) {
    return { ok: false, code: "BAD_SIGNATURE" };
  }
  const payload = b64urlToJson(body);
  if (payload === null) return { ok: false, code: "MALFORMED" };
  const exp = typeof payload.exp === "number" ? payload.exp : NaN;
  const sub = typeof payload.sub === "string" ? payload.sub : "";
  const type = typeof payload.type === "string" ? payload.type : "";
  const role = typeof payload.role === "string" ? payload.role : "";
  if (!Number.isFinite(exp) || sub === "") return { ok: false, code: "MALFORMED" };
  if (exp * 1000 <= nowMs) return { ok: false, code: "EXPIRED" };
  if (type !== "access") return { ok: false, code: "WRONG_TYPE" };
  return { ok: true, claims: { sub, role, type, exp } };
}

/** 签发短期 SSE ticket（HMAC，60s TTL；载荷只含 session/用户摘要与过期）。 */
export function issueTicket(
  sessionId: string,
  sub: string,
  secret: string,
  nowMs: number = Date.now(),
): { ticket: string; expiresAt: string } {
  const exp = nowMs + TICKET_TTL_MS;
  const body = Buffer.from(
    JSON.stringify({ s: sessionId, u: sub, exp }),
  ).toString("base64url");
  return {
    ticket: `${body}.${sign(body, secret)}`,
    expiresAt: new Date(exp).toISOString(),
  };
}

export type TicketFailure = "MALFORMED" | "BAD_SIGNATURE" | "EXPIRED" | "SESSION_MISMATCH";

/**
 * 校验 ticket：签名 + 过期 + 会话绑定；单次消费由 TicketStore 承担。
 */
export function verifyTicket(
  ticket: string,
  sessionId: string,
  secret: string,
  nowMs: number = Date.now(),
): { ok: true } | { ok: false; code: TicketFailure } {
  const dot = ticket.lastIndexOf(".");
  if (dot <= 0) return { ok: false, code: "MALFORMED" };
  const body = ticket.slice(0, dot);
  const sig = ticket.slice(dot + 1);
  const a = Buffer.from(sig);
  const b = Buffer.from(sign(body, secret));
  if (a.length !== b.length || !timingSafeEqual(a, b)) {
    return { ok: false, code: "BAD_SIGNATURE" };
  }
  const payload = b64urlToJson(body);
  if (payload === null) return { ok: false, code: "MALFORMED" };
  const exp = typeof payload.exp === "number" ? payload.exp : NaN;
  if (!Number.isFinite(exp) || exp <= nowMs) return { ok: false, code: "EXPIRED" };
  if (payload.s !== sessionId) return { ok: false, code: "SESSION_MISMATCH" };
  return { ok: true };
}

/**
 * ticket → 上游 JWT 内存映射（TTL 内有效；consume 单次消费防重放）。
 */
export class TicketStore {
  private readonly entries = new Map<string, { token: string; exp: number }>();
  // node --experimental-strip-types 不支持参数属性语法，显式声明（node:test 门禁约束）
  private readonly maxEntries: number;

  constructor(maxEntries: number = 4096) {
    this.maxEntries = maxEntries;
  }

  put(ticket: string, token: string, nowMs: number = Date.now()): void {
    if (this.entries.size >= this.maxEntries) {
      // 淘汰最早过期条目（近似 FIFO；容量防御，非业务语义）
      const oldest = this.entries.keys().next().value;
      if (oldest !== undefined) this.entries.delete(oldest);
    }
    this.entries.set(ticket, { token, exp: nowMs + TICKET_TTL_MS });
  }

  /** 单次消费：命中且未过期才返回上游 JWT，取后即删（防重放）。 */
  consume(ticket: string, nowMs: number = Date.now()): string | null {
    const entry = this.entries.get(ticket);
    if (entry === undefined) return null;
    this.entries.delete(ticket);
    if (entry.exp <= nowMs) return null;
    return entry.token;
  }

  size(): number {
    return this.entries.size;
  }
}

/** 统一错误映射（§4.4）：仅映射，不判定权限。 */
export function mapErrorToResponse(err: unknown, traceId: string): Record<string, unknown> {
  const message = err instanceof Error ? err.message : "internal error";
  return { code: "MODEL_ERROR", message, traceId, retryable: true };
}

export const TICKET_TTL_MS_EXPORT = TICKET_TTL_MS;
