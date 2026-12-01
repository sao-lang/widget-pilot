/**
 * ADR-030 BFF 功能补全（设计 §6.9 职责全量实现；M02 占位退役）：
 * - POST /api/bff/sse-ticket：HS256 access token 本地验签（与 control-plane
 *   共享 JWT_SECRET 信任域；不做 user_id 授权判定）→ 60s 短期 ticket +
 *   服务端 ticket→JWT 单次消费映射（EventSource 无法带 Authorization 头，
 *   不能把长效 JWT 放 URL——换短票、单次消费）。
 * - GET /api/bff/sessions/:id/events?ticket=：验票后带原 JWT 反代
 *   control-plane SSE 流（runId/Last-Event-ID 透传，状态与 content-type 直通）。
 * - GET /api/bff/overview：转发 JWT 聚合首屏（用户摘要 + 会话清单）。
 * - GET /api/bff/health：探针。
 * 统一错误映射 mapErrorToResponse：code ∈ {"OK"} ∪ ReasonCode（core.ts）。
 */
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";

import { TicketStore, issueTicket, mapErrorToResponse, verifyAccessToken } from "./core.ts";

const PORT = Number(process.env.BFF_PORT ?? 8010);
const CONTROL_PLANE_URL = (process.env.CONTROL_PLANE_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const JWT_SECRET = process.env.JWT_SECRET ?? "";
// JWT_SECRET 缺失：票据功能不可用（诚实降级——health 标记 + 端点 503），
// 不编造 secret（不带病伪造信任域）。

const store = new TicketStore();
let traceCounter = 0;

function readBody(req: IncomingMessage): Promise<string> {
  return new Promise((resolve, reject) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => resolve(body));
    req.on("error", reject);
  });
}

function sendJson(res: ServerResponse, status: number, payload: unknown): void {
  res.statusCode = status;
  res.end(JSON.stringify(payload));
}

function ok(res: ServerResponse, traceId: string, data: unknown): void {
  sendJson(res, 200, { code: "OK", message: "ok", traceId, retryable: false, data });
}

function fail(res: ServerResponse, traceId: string, status: number, code: string, message: string): void {
  sendJson(res, status, { code, message, traceId, retryable: false });
}

function bearerToken(req: IncomingMessage): string {
  const header = req.headers.authorization ?? "";
  return header.startsWith("Bearer ") ? header.slice("Bearer ".length) : "";
}

/** SSE 反代（核心职责）：上游响应逐块透传，断流即收口。 */
function proxyEvents(
  res: ServerResponse,
  traceId: string,
  token: string,
  sessionId: string,
  url: URL,
): void {
  const upstream = new URL(
    `${CONTROL_PLANE_URL}/api/sessions/${encodeURIComponent(sessionId)}/events`,
  );
  const runId = url.searchParams.get("runId");
  if (runId !== null) upstream.searchParams.set("runId", runId);
  const lastEventId = url.searchParams.get("lastEventId");
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    Accept: "text/event-stream",
  };
  if (lastEventId !== null) headers["Last-Event-ID"] = lastEventId;
  import("node:http").then(({ request }) => {
    const upstreamReq = request(
      {
        hostname: upstream.hostname,
        port: upstream.port || 80,
        path: `${upstream.pathname}${upstream.search}`,
        method: "GET",
        headers,
      },
      (upstreamRes) => {
        res.writeHead(upstreamRes.statusCode ?? 502, {
          "content-type": upstreamRes.headers["content-type"] ?? "text/event-stream",
          "cache-control": "no-cache",
          connection: "keep-alive",
          "x-bff-trace-id": traceId,
        });
        upstreamRes.pipe(res);
        upstreamRes.on("end", () => res.end());
      },
    );
    upstreamReq.on("error", (err) => {
      if (!res.headersSent) {
        fail(res, traceId, 502, "MODEL_ERROR", `control-plane unreachable: ${String(err)}`);
      } else {
        res.end();
      }
    });
    upstreamReq.end();
  });
}

async function handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
  const traceId = `bff-${Date.now()}-${++traceCounter}`;
  res.setHeader("content-type", "application/json");
  const url = new URL(req.url ?? "/", "http://localhost");

  if (url.pathname === "/api/bff/health") {
    ok(res, traceId, {
      status: "ok",
      jwt_ready: JWT_SECRET !== "",
      control_plane: CONTROL_PLANE_URL,
      tickets_in_flight: store.size(),
    });
    return;
  }

  if (JWT_SECRET === "") {
    fail(res, traceId, 503, "MODEL_ERROR", "bff missing JWT_SECRET: ticket endpoints unavailable");
    return;
  }

  if (url.pathname === "/api/bff/sse-ticket" && req.method === "POST") {
    const token = bearerToken(req);
    const verified = verifyAccessToken(token, JWT_SECRET);
    if (!verified.ok) {
      fail(res, traceId, 401, verified.code, "invalid or expired access token");
      return;
    }
    let sessionId = "";
    try {
      const body = JSON.parse((await readBody(req)) || "{}") as Record<string, unknown>;
      sessionId = typeof body.session_id === "string" ? body.session_id : "";
    } catch {
      sessionId = "";
    }
    if (sessionId === "") {
      fail(res, traceId, 400, "INPUT_INVALID", "session_id required");
      return;
    }
    const { ticket, expiresAt } = issueTicket(sessionId, verified.claims.sub, JWT_SECRET);
    store.put(ticket, token);
    ok(res, traceId, {
      ticket,
      expires_at: expiresAt,
      events_url: `/api/bff/sessions/${encodeURIComponent(sessionId)}/events?ticket=${encodeURIComponent(ticket)}`,
    });
    return;
  }

  const eventsMatch = url.pathname.match(/^\/api\/bff\/sessions\/([^/]+)\/events$/);
  if (eventsMatch && req.method === "GET") {
    const sessionId = decodeURIComponent(eventsMatch[1]);
    const ticket = url.searchParams.get("ticket") ?? "";
    const token = store.consume(ticket);
    if (token === null) {
      fail(res, traceId, 401, "CAPABILITY_DENIED", "ticket invalid, expired or already consumed");
      return;
    }
    proxyEvents(res, traceId, token, sessionId, url);
    return;
  }

  if (url.pathname === "/api/bff/overview" && req.method === "GET") {
    const token = bearerToken(req);
    const verified = verifyAccessToken(token, JWT_SECRET);
    if (!verified.ok) {
      fail(res, traceId, 401, verified.code, "invalid or expired access token");
      return;
    }
    // 首屏聚合：转发 JWT 拉会话清单（鉴权判定仍在 control-plane 按 user_id）
    const { request } = await import("node:http");
    const upstream = new URL(`${CONTROL_PLANE_URL}/api/sessions`);
    const aggReq = request(
      {
        hostname: upstream.hostname,
        port: upstream.port || 80,
        path: upstream.pathname,
        method: "GET",
        headers: { Authorization: `Bearer ${token}` },
      },
      (upstreamRes) => {
        let raw = "";
        upstreamRes.on("data", (c) => (raw += c));
        upstreamRes.on("end", () => {
          let sessions: unknown[] = [];
          try {
            const parsed = JSON.parse(raw) as { data?: { items?: unknown[] } };
            sessions = Array.isArray(parsed.data?.items) ? parsed.data.items : [];
          } catch {
            sessions = [];
          }
          ok(res, traceId, {
            user: { sub: verified.claims.sub, role: verified.claims.role },
            session_count: sessions.length,
            sessions: sessions.slice(0, 5),
          });
        });
      },
    );
    aggReq.on("error", (err) => {
      fail(res, traceId, 502, "MODEL_ERROR", `control-plane unreachable: ${String(err)}`);
    });
    aggReq.end();
    return;
  }

  fail(res, traceId, 404, "INPUT_INVALID", "not found");
}

export function createBffServer() {
  return createServer((req, res) => {
    handle(req, res).catch((err) => {
      if (!res.headersSent) {
        sendJson(res, 500, mapErrorToResponse(err, "bff-unhandled"));
      } else {
        res.end();
      }
    });
  });
}

if (process.env.BFF_TEST !== "1") {
  createBffServer().listen(PORT, () => {
    console.log(
      `bff listening :${PORT}（sse-ticket/SSE 反代/首屏聚合；jwt_ready=${JWT_SECRET !== ""}；不做鉴权判定）`,
    );
  });
}
