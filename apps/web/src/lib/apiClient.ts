/**
 * M12 底座：统一 REST 客户端（JWT 注入 + 统一响应解包 + 401 处理）。
 *
 * 约定（M13 §4.4 / 基线 §5.1）：后端统一包裹 `{ code, message, traceId,
 * retryable, evidenceRef?, data? }`；`code:"OK"` 成功。401 → 清登录态并
 * 广播 `wp:unauthorized` 事件（登录页监听跳转），前端不做鉴权判定。
 */

const TOKEN_KEY = "wp_access_token";
const REFRESH_KEY = "wp_refresh_token";

export class ApiError extends Error {
  /** 业务码（ReasonCode 或 OK）。 */
  code: string;
  traceId: string;
  retryable: boolean;
  evidenceRef: string | null;
  status: number;

  constructor(init: {
    code: string;
    message: string;
    traceId: string;
    retryable: boolean;
    evidenceRef?: string | null;
    status: number;
  }) {
    super(init.message);
    this.name = "ApiError";
    this.code = init.code;
    this.traceId = init.traceId;
    this.retryable = init.retryable;
    this.evidenceRef = init.evidenceRef ?? null;
    this.status = init.status;
  }
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function getRefreshToken(): string | null {
  return localStorage.getItem(REFRESH_KEY);
}

export function setTokens(access: string, refresh: string | null): void {
  localStorage.setItem(TOKEN_KEY, access);
  if (refresh !== null) localStorage.setItem(REFRESH_KEY, refresh);
}

export function clearTokens(): void {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(REFRESH_KEY);
  window.dispatchEvent(new CustomEvent("wp:unauthorized"));
}

interface EnvelopeLike {
  code?: unknown;
  message?: unknown;
  traceId?: unknown;
  retryable?: unknown;
  evidenceRef?: unknown;
  data?: unknown;
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null;
}

/** 统一请求：解包 data；非 OK / 非 2xx 抛 ApiError；401 清登录态。 */
export async function apiFetch<T>(
  path: string,
  init?: RequestInit,
): Promise<T> {
  const token = getToken();
  const headers = new Headers(init?.headers);
  headers.set("Accept", "application/json");
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (token !== null && token !== "") {
    headers.set("Authorization", `Bearer ${token}`);
  }
  const resp = await fetch(path, { ...init, headers });

  if (resp.status === 401) {
    clearTokens();
    throw new ApiError({
      code: "UNAUTHORIZED",
      message: "登录已失效，请重新登录",
      traceId: "",
      retryable: false,
      status: 401,
    });
  }

  let body: EnvelopeLike = {};
  try {
    body = (await resp.json()) as EnvelopeLike;
  } catch {
    /* 空响应体（如 204）按失败码处理 */
  }

  const ok2xx = resp.ok;
  const code = typeof body.code === "string" ? body.code : ok2xx ? "OK" : "MODEL_ERROR";
  if (!ok2xx || code !== "OK") {
    throw new ApiError({
      code,
      message: typeof body.message === "string" ? body.message : `HTTP ${resp.status}`,
      traceId: typeof body.traceId === "string" ? body.traceId : "",
      retryable: body.retryable === true,
      evidenceRef: typeof body.evidenceRef === "string" ? body.evidenceRef : null,
      status: resp.status,
    });
  }
  return body.data as T;
}

/** JSON POST 便捷封装。 */
export function apiPost<T>(path: string, body?: unknown): Promise<T> {
  return apiFetch<T>(path, {
    method: "POST",
    body: body === undefined ? "{}" : JSON.stringify(body),
  });
}

/**
 * 附件上传（M05，ADR-024 N1 前端上传 UI）：multipart 表单直传生产端点。
 * 后端契约：POST /api/attachments（file + session_id + description），
 * 响应信封 data.attachment_id / kind / role / clarify_hint。
 */
export async function uploadAttachment(
  sessionId: string,
  file: File,
  description: string,
): Promise<{ attachmentId: string; kind: string; role: string; clarifyHint: string }> {
  const token = getToken();
  const headers = new Headers();
  if (token !== null && token !== "") {
    headers.set("Authorization", `Bearer ${token}`);
  }
  const form = new FormData();
  form.append("file", file);
  form.append("session_id", sessionId);
  form.append("description", description);
  const resp = await fetch("/api/attachments", { method: "POST", headers, body: form });
  const body: unknown = await resp.json().catch(() => ({}));
  const rec = asRecord(body);
  const data = asRecord(rec?.data);
  const attachmentId = typeof data?.attachment_id === "string" ? data.attachment_id : "";
  if (!resp.ok || attachmentId === "") {
    const message = typeof rec?.message === "string" ? rec.message : `HTTP ${resp.status}`;
    throw new ApiError({
      code: typeof rec?.code === "string" ? rec.code : "MODEL_ERROR",
      message,
      traceId: typeof rec?.traceId === "string" ? rec.traceId : "",
      retryable: false,
      evidenceRef: null,
      status: resp.status,
    });
  }
  return {
    attachmentId,
    kind: typeof data?.kind === "string" ? data.kind : "",
    role: typeof data?.role === "string" ? data.role : "",
    clarifyHint: typeof data?.clarify_hint === "string" ? data.clarify_hint : "",
  };
}


/**
 * 文本响应读取（2026-11-27 控件墙产物内容下发）：带鉴权取非 JSON 响应体。
 * 401 与 apiFetch 同语义清登录态；非 2xx 抛 ApiError（无信封可解，按状态码构造）。
 */
export async function apiFetchText(path: string): Promise<string> {
  const token = getToken();
  const headers = new Headers();
  if (token !== null && token !== "") {
    headers.set("Authorization", `Bearer ${token}`);
  }
  const resp = await fetch(path, { headers });
  if (resp.status === 401) {
    clearTokens();
    throw new ApiError({
      code: "UNAUTHORIZED",
      message: "登录已失效，请重新登录",
      traceId: "",
      retryable: false,
      status: 401,
    });
  }
  if (!resp.ok) {
    throw new ApiError({
      code: "MODEL_ERROR",
      message: `HTTP ${resp.status}`,
      traceId: "",
      retryable: false,
      status: resp.status,
    });
  }
  return resp.text();
}

/** 判定是否为记录形状（局部工具，供响应体防御性读取）。 */
export function asRecord(v: unknown): Record<string, unknown> | null {
  return isRecord(v) ? v : null;
}
