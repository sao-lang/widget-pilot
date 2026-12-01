/**
 * ADR-030 BFF 核心纯逻辑单测（node:test 零网络依赖）：
 * JWT 验签（签名/过期/类型/形变）→ 票据签发/校验 → 单次消费映射。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createHmac } from "node:crypto";

import {
  TicketStore,
  issueTicket,
  mapErrorToResponse,
  verifyAccessToken,
  verifyTicket,
} from "./core.ts";

const SECRET = "bff-test-secret";

/** 用与 control-plane 同构的方式造一个 HS256 access token（测试夹具）。 */
function makeJwt(payload: Record<string, unknown>, secret: string = SECRET): string {
  const head = Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url");
  const body = Buffer.from(JSON.stringify(payload)).toString("base64url");
  const sig = createHmac("sha256", secret).update(`${head}.${body}`).digest("base64url");
  return `${head}.${body}.${sig}`;
}

function accessPayload(nowMs: number): Record<string, unknown> {
  return { sub: "u-1", role: "user", type: "access", iat: Math.floor(nowMs / 1000), exp: Math.floor(nowMs / 1000) + 900 };
}

test("verifyAccessToken：合法 access 通过并返回 claims", () => {
  const now = Date.now();
  const r = verifyAccessToken(makeJwt(accessPayload(now)), SECRET, now);
  assert.equal(r.ok, true);
  if (r.ok) assert.equal(r.claims.sub, "u-1");
});

test("verifyAccessToken：签名篡改/过期/refresh 混用/畸形 分别折叠", () => {
  const now = Date.now();
  const token = makeJwt(accessPayload(now));
  assert.equal(verifyAccessToken(token.slice(0, -2) + "xx", SECRET, now).ok, false);
  const expired = makeJwt({ ...accessPayload(now), exp: Math.floor(now / 1000) - 1 });
  const r1 = verifyAccessToken(expired, SECRET, now);
  assert.equal(r1.ok === false && r1.code, "EXPIRED");
  const refresh = makeJwt({ ...accessPayload(now), type: "refresh" });
  const r2 = verifyAccessToken(refresh, SECRET, now);
  assert.equal(r2.ok === false && r2.code, "WRONG_TYPE");
  assert.equal(verifyAccessToken("not-a-jwt", SECRET, now).ok, false);
  const r3 = verifyAccessToken(token, "wrong-secret", now);
  assert.equal(r3.ok === false && r3.code, "BAD_SIGNATURE");
});

test("issueTicket/verifyTicket：绑定会话、过期、跨会话拒绝", () => {
  const now = Date.now();
  const { ticket, expiresAt } = issueTicket("sess-1", "u-1", SECRET, now);
  assert.ok(expiresAt);
  assert.equal(verifyTicket(ticket, "sess-1", SECRET, now + 1000).ok, true);
  const r1 = verifyTicket(ticket, "sess-1", SECRET, now + 61_000);
  assert.equal(r1.ok === false && r1.code, "EXPIRED");
  const r2 = verifyTicket(ticket, "sess-2", SECRET, now + 1000);
  assert.equal(r2.ok === false && r2.code, "SESSION_MISMATCH");
  assert.equal(verifyTicket("junk", "sess-1", SECRET, now).ok, false);
});

test("TicketStore：单次消费防重放，过期消费返回 null", () => {
  const now = Date.now();
  const store = new TicketStore();
  store.put("t-1", "jwt-a", now);
  assert.equal(store.consume("t-1", now + 10), "jwt-a");
  assert.equal(store.consume("t-1", now + 10), null); // 已消费
  store.put("t-2", "jwt-b", now);
  assert.equal(store.consume("t-2", now + 61_000), null); // TTL 过期
  assert.equal(store.size(), 0);
});

test("mapErrorToResponse：统一信封形状", () => {
  const r = mapErrorToResponse(new Error("boom"), "tr-1");
  assert.deepEqual(r, { code: "MODEL_ERROR", message: "boom", traceId: "tr-1", retryable: true });
});
