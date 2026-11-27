/**
 * M16 §3 控件墙与包管理页（?view=widgets）。
 *
 * - 列表：GET /api/bundles（状态筛选），两列卡片网格，卡片尺寸 = gridToPx 真实比例（禁拉伸）。
 * - 预览：GET /api/bundles/{id}/preview → 受限 iframe（sandbox="allow-scripts"），
 *   IntersectionObserver 懒挂载 + 渲染超时熔断 + widget:error postMessage 监听，
 *   ErrorBoundary 隔离到单卡，其余卡片不受影响。
 * - 包操作：安装 / 删除（Dialog 二次确认 → delete-confirm 取 token → delete，不乐观更新）/
 *   回滚（可带 target_version_id）。操作成功后才刷新列表。
 * - 详情抽屉：GET /api/bundles/{id}/evidence 证据聚合渲染。
 */
import {
  Button,
  Card,
  Dialog,
  Empty,
  Grid,
  NavBar,
  Popup,
  Selector,
  SpinLoading,
  Tag,
  Toast,
} from "antd-mobile";
import { QueryClient, QueryClientProvider, useMutation, useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { asRecord, ApiError, apiFetch, apiFetchText, apiPost } from "../lib/apiClient.ts";
import { ErrorBoundary } from "../lib/errorBoundary.tsx";
import { track, type TelemetryContext } from "../lib/perf.ts";
import { gridToPx } from "./gridToPx.ts";

/** 页面私有 QueryClient（App 壳未挂 Provider，页面自持，互不影响其他页面）。 */
const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
});

/* --------------------------- 防御式读取工具（外部边界收窄） --------------------------- */

function rec(v: unknown): Record<string, unknown> {
  return asRecord(v) ?? {};
}

function str(v: unknown, fallback = ""): string {
  return typeof v === "string" ? v : fallback;
}

function num(v: unknown, fallback: number): number {
  return typeof v === "number" && Number.isFinite(v) ? v : fallback;
}

function arr(v: unknown): unknown[] {
  return Array.isArray(v) ? v : [];
}

/* ------------------------------- 原因码中文文案 ------------------------------- */

const REASON_TEXT: Record<string, string> = {
  NOT_FOUND: "这个控件可能已被删除",
  FORBIDDEN: "这个控件不属于你，无法查看",
  UNAUTHORIZED: "登录状态已失效，请重新进入",
  CONTRACT_MISMATCH: "产物校验未通过，预览暂不可用",
  INPUT_INVALID: "请求无效，请稍后重试",
  PREVIEW_UNAVAILABLE: "预览还没有准备好（可能编译未通过）",
  PREVIEW_CONTENT_UNAVAILABLE: "产物内容暂不可渲染",
  RENDER_TIMEOUT: "卡片加载太慢，已自动停止",
  WIDGET_ERROR: "控件运行出错了，已停止这张卡片",
};

/** 原因码 → 中文文案（C 端不出英文错误码；未知码给通用友好文案）。 */
function reasonText(code: string): string {
  return REASON_TEXT[code] ?? "出了点小问题，请稍后重试";
}

/** BundleState → 中文标签。 */
function stateLabel(state: string): string {
  if (state === "GENERATED") return "已生成";
  if (state === "INSTALLED") return "已安装";
  if (state === "DELETED") return "已删除";
  return state || "未知";
}

/* ------------------------------- 契约形状（防御式） ------------------------------- */

/** 列表项：仅声明页面消费的字段，其余按 unknown 防御读取。 */
interface BundleItem {
  bundleId: string;
  state: string;
  hash: string;
  createdAt: string;
  manifest: Record<string, unknown>;
  spec: Record<string, unknown>;
  versions: unknown[];
  raw: Record<string, unknown>;
}

/** preview 响应解析结果（srcdoc 引用 + WidgetRuntime 关键字段）。 */
interface PreviewInfo {
  srcdocRef: string;
  csp: string;
  renderTimeoutMs: number;
  grid: string;
}

function toBundleItem(raw: unknown): BundleItem {
  const r = rec(raw);
  const manifest = rec(r.manifest);
  return {
    bundleId: str(r.bundle_id),
    state: str(r.state),
    hash: str(r.hash),
    createdAt: str(r.created_at),
    manifest,
    spec: rec(r.spec),
    versions: arr(r.versions),
    raw: r,
  };
}

/** WidgetType（packages/contracts enums.py）→ 中文卡片标题。 */
const WIDGET_TYPE_TEXT: Record<string, string> = {
  calendar: "日历",
  clock: "时钟",
  alarm: "闹钟",
  task: "任务",
  custom: "自定义控件",
};

/**
 * 卡片标题（2026-11-27 冒烟修复：恒「custom」→ 用户可读名）。
 *
 * ADR-004 去类型化后 spec.widget_type 恒 custom，故非 custom 类型映射中文名，
 * custom 用 spec.intent（用户描述原文）截断作标题；spec 缺失回退 manifest。
 */
function widgetTitle(item: BundleItem): string {
  const fromSpec = str(item.spec.widget_type);
  const type = fromSpec !== "" ? fromSpec : str(item.manifest.widget_type);
  if (type !== "" && type !== "custom") return WIDGET_TYPE_TEXT[type] ?? type;
  const intent = (str(item.spec.intent) || str(item.manifest.intent)).trim();
  if (intent !== "") return intent.length > 16 ? `${intent.slice(0, 16)}…` : intent;
  return WIDGET_TYPE_TEXT[type] ?? "自定义控件";
}

function parsePreview(data: unknown): PreviewInfo {
  const d = rec(data);
  const runtime = rec(d.runtime);
  const iframe = rec(runtime.iframe);
  const limits = rec(runtime.limits);
  return {
    srcdocRef: str(d.srcdoc_ref, str(iframe.srcdoc_ref)),
    csp: str(iframe.csp),
    renderTimeoutMs: num(limits.render_timeout_ms, 3000),
    grid: str(rec(runtime.card).grid),
  };
}

/** 卡片规格：preview runtime.card.grid 优先，回退 manifest.grid，最后 2x2。 */
function gridOf(item: BundleItem, preview: PreviewInfo | null): string {
  const fromPreview = preview?.grid ?? "";
  if (fromPreview !== "") return fromPreview;
  return str(item.manifest.grid, "2x2");
}

/* ------------------------------- srcdoc 构建 ------------------------------- */

function escapeHtml(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function escapeAttr(s: string): string {
  return escapeHtml(s).replace(/"/g, "&quot;");
}

/** 判定引用是否为完整 HTML 文档（真实产物），否则是对象存储 key。 */
function looksLikeHtmlDoc(ref: string): boolean {
  return /^\s*(<!doctype\s+html|<html[\s>])/i.test(ref);
}

/**
 * 组装 iframe srcdoc。
 *
 * - 完整 HTML：把 preview.csp 以 meta 形式注入 head（无 head 则前置）。
 * - 非 HTML（对象存储 key）：后端未挂内容下发端点，降级为引用占位文档，
 *   并按 bridge 协议上报 widget:error（PREVIEW_CONTENT_UNAVAILABLE）走真实错误链路。
 */
function buildWidgetDoc(srcdocRef: string, csp: string): string {
  const meta = csp === "" ? "" : `<meta http-equiv="Content-Security-Policy" content="${escapeAttr(csp)}">`;
  if (looksLikeHtmlDoc(srcdocRef)) {
    if (/<head[^>]*>/i.test(srcdocRef)) {
      return srcdocRef.replace(/<head[^>]*>/i, (m) => m + meta);
    }
    return meta + srcdocRef;
  }
  return [
    "<!doctype html><html><head>",
    meta,
    '</head><body style="font:12px system-ui,sans-serif;padding:8px;color:#666;background:#fafafa">',
    `<div>产物引用：<code>${escapeHtml(srcdocRef)}</code></div>`,
    '<script>parent.postMessage({kind:"widget:error",code:"PREVIEW_CONTENT_UNAVAILABLE",',
    'message:"产物内容需对象存储网关下发，当前环境未挂载内容端点"},"*");</',
    "script></body></html>",
  ].join("");
}

/* ------------------------------- 遥测上下文 ------------------------------- */

/** 控件墙无会话/run 归属，traceId 在事件点按 ApiError 回填（此处留空）。 */
const TEL_CTX: TelemetryContext = { sessionId: "", runId: "", traceId: "" };

/* ------------------------------- 单卡 iframe ------------------------------- */

interface WidgetFrameProps {
  bundleId: string;
  preview: PreviewInfo;
}

/** 卡片状态（单卡内自持；互相不影响）。 */
type FrameStatus = "loading" | "ready" | "error" | "timeout";

/**
 * 受限 iframe 渲染体：
 * - sandbox 仅 allow-scripts（无 allow-same-origin，origin 为 "null"）；
 * - 进入视口后（父组件保证）才挂载；
 * - render_timeout_ms（缺省 3000）内无 widget:ready → 熔断卸载；
 * - postMessage 用 event.source === iframe.contentWindow 校验（不用 origin）。
 */
function WidgetFrame({ bundleId, preview }: WidgetFrameProps) {
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const [status, setStatus] = useState<FrameStatus>("loading");
  const [widgetErr, setWidgetErr] = useState({ code: "", message: "" });
  // 2026-11-27 产物内容下发：srcdocRef 是对象存储 key（非 HTML 文档）时，
  // 经 GET /api/bundles/{id}/content 取真实自包含 HTML（compiled.js 内联）。
  const isHtmlDoc = looksLikeHtmlDoc(preview.srcdocRef);
  const contentQuery = useQuery({
    queryKey: ["widget-doc", bundleId],
    queryFn: () => apiFetchText(`/api/bundles/${bundleId}/content`),
    enabled: !isHtmlDoc,
    staleTime: 5 * 60 * 1000,
  });
  const doc = isHtmlDoc
    ? buildWidgetDoc(preview.srcdocRef, preview.csp)
    : contentQuery.data !== undefined
      ? buildWidgetDoc(contentQuery.data, preview.csp)
      : "";
  const px = safePx(preview.grid === "" ? "2x2" : preview.grid);

  useEffect(() => {
    const startedAt = Date.now();
    // 渲染超时熔断定时器
    const timer = window.setTimeout(() => {
      setStatus("timeout");
      track("widget_error", preview.renderTimeoutMs, TEL_CTX);
    }, preview.renderTimeoutMs);
    // bridge 消息监听：只信来自本 iframe 的事件
    const onMessage = (e: MessageEvent) => {
      if (e.source !== iframeRef.current?.contentWindow) return;
      const data = rec(e.data);
      const kind = str(data.kind);
      if (kind === "widget:ready") {
        window.clearTimeout(timer);
        setStatus("ready");
        track("card_first_frame", Date.now() - startedAt, TEL_CTX);
      } else if (kind === "widget:error") {
        window.clearTimeout(timer);
        setWidgetErr({
          code: str(data.code, "WIDGET_ERROR"),
          message: str(data.message),
        });
        setStatus("error");
        track("widget_error", 1, TEL_CTX);
      }
    };
    window.addEventListener("message", onMessage);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("message", onMessage);
    };
  }, [doc, preview.renderTimeoutMs]);

  if (status === "timeout") {
    return <FailureBox code="RENDER_TIMEOUT" detail={`超过 ${preview.renderTimeoutMs}ms 未收到 ready`} />;
  }
  if (status === "error") {
    return (
      <FailureBox
        code={widgetErr.code}
        detail={widgetErr.message === "" ? undefined : widgetErr.message}
        detailId={bundleId}
      />
    );
  }
  return (
    <iframe
      ref={iframeRef}
      title={`控件预览 ${bundleId}`}
      sandbox="allow-scripts"
      srcDoc={doc}
      style={{
        width: px.w,
        height: px.h,
        border: "none",
        display: "block",
        background: "#fff",
      }}
    />
  );
}

/* ------------------------------- 单卡容器 ------------------------------- */

/** gridToPx 失败时回退 2x2（160×160），不让坏数据拖垮整墙。 */
function safePx(grid: string): { w: number; h: number } {
  try {
    return gridToPx(grid);
  } catch {
    return { w: 160, h: 160 };
  }
}

/** 失败占位：原因码 + 中文文案 + 「查看详情」，禁裸「失败」。 */
function FailureBox(props: { code: string; detail?: string; detailId?: string }) {
  const { code, detail, detailId } = props;
  return (
    <div
      style={{
        padding: 12,
        fontSize: 12,
        color: "#fa541c",
        background: "#fff2e8",
        borderRadius: 8,
        display: "flex",
        flexDirection: "column",
        gap: 6,
        minHeight: 64,
        justifyContent: "center",
      }}
    >
      <div>{reasonText(code)}</div>
      {detail !== undefined && <div style={{ color: "#999" }}>{detail}</div>}
      {detailId !== undefined && (
        <Button
          size="mini"
          fill="outline"
          onClick={() => {
            window.dispatchEvent(new CustomEvent("wp:open-widget-detail", { detail: detailId }));
          }}
        >
          查看详情
        </Button>
      )}
    </div>
  );
}

interface WidgetCardProps {
  item: BundleItem;
  onOpenDetail: (bundleId: string) => void;
}

/**
 * 单卡：懒挂载（进入视口才请求 preview / 挂 iframe）+ 单卡错误隔离。
 */
function WidgetCard({ item, onOpenDetail }: WidgetCardProps) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [visible, setVisible] = useState(false);

  // IntersectionObserver 懒挂载：进入视口才拉 preview / 挂 iframe
  useEffect(() => {
    const el = hostRef.current;
    if (el === null || visible) return;
    if (typeof IntersectionObserver !== "function") {
      setVisible(true);
      return;
    }
    const io = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            setVisible(true);
            io.disconnect();
          }
        }
      },
      { threshold: 0.05 },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [visible]);

  const previewQuery = useQuery({
    queryKey: ["bundle-preview", item.bundleId],
    queryFn: () => apiFetch<unknown>(`/api/bundles/${item.bundleId}/preview`),
    enabled: visible,
    staleTime: 30_000,
  });

  const px = safePx(gridOf(item, null));
  const preview = previewQuery.data !== undefined ? parsePreview(previewQuery.data) : null;

  return (
    <Card
      style={{ borderRadius: 12, padding: 0 }}
      bodyStyle={{ padding: 8 }}
      title={widgetTitle(item)}
    >
      <div ref={hostRef}>
        {!visible ? (
          <div style={{ width: px.w, height: px.h, display: "grid", placeItems: "center" }}>
            <SpinLoading style={{ "--size": "18px" }} />
          </div>
        ) : previewQuery.isError ? (
          <FailureBox
            code={previewQuery.error instanceof ApiError ? previewQuery.error.code : "PREVIEW_UNAVAILABLE"}
            detail={previewQuery.error instanceof Error ? previewQuery.error.message : undefined}
            detailId={item.bundleId}
          />
        ) : previewQuery.isPending || preview === null ? (
          <div style={{ width: px.w, height: px.h, display: "grid", placeItems: "center" }}>
            <SpinLoading style={{ "--size": "18px" }} />
          </div>
        ) : preview.srcdocRef === "" ? (
          <FailureBox code="PREVIEW_UNAVAILABLE" detail="预览引用为空（编译产物缺失）" detailId={item.bundleId} />
        ) : (
          <WidgetFrame bundleId={item.bundleId} preview={preview} />
        )}
      </div>
      <div style={{ marginTop: 8, display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
          <Tag color={item.state === "INSTALLED" ? "success" : item.state === "DELETED" ? "default" : "primary"}>
            {stateLabel(item.state)}
          </Tag>
          <Tag color="default">{gridOf(item, preview)}</Tag>
        </div>
        <div style={{ fontSize: 11, color: "#999", wordBreak: "break-all" }}>
          {item.createdAt.slice(0, 19).replace("T", " ")}
        </div>
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <BundleActions item={item} />
          <Button size="mini" fill="none" onClick={() => onOpenDetail(item.bundleId)}>
            详情
          </Button>
        </div>
      </div>
    </Card>
  );
}

/* ------------------------------- 包操作 ------------------------------- */

function BundleActions({ item }: { item: BundleItem }) {
  const id = item.bundleId;
  const install = useMutation({
    mutationFn: () => apiPost<unknown>(`/api/bundles/${id}/install`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["bundles"] });
      void queryClient.invalidateQueries({ queryKey: ["bundle-preview", id] });
      Toast.show({ content: "安装成功" });
    },
    onError: (e) => Toast.show({ content: reasonText(e instanceof ApiError ? e.code : "INPUT_INVALID") }),
  });

  const rollback = useMutation({
    mutationFn: (targetVersionId: string | null) =>
      apiPost<unknown>(
        `/api/bundles/${id}/rollback`,
        targetVersionId === null ? undefined : { target_version_id: targetVersionId },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["bundles"] });
      void queryClient.invalidateQueries({ queryKey: ["bundle-preview", id] });
      Toast.show({ content: "已回滚到上一版编译产物" });
    },
    onError: (e) => Toast.show({ content: reasonText(e instanceof ApiError ? e.code : "INPUT_INVALID") }),
  });

  const remove = useMutation({
    // 不乐观更新：delete-confirm → delete 全部成功后才刷新列表
    mutationFn: async () => {
      const confirm = await apiFetch<{ confirm_token: string; expires_at: string }>(
        `/api/bundles/${id}/delete-confirm`,
      );
      return apiPost<unknown>(`/api/bundles/${id}/delete`, { confirm_token: confirm.confirm_token });
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["bundles"] });
      Toast.show({ content: "已删除" });
    },
    onError: (e) => Toast.show({ content: reasonText(e instanceof ApiError ? e.code : "INPUT_INVALID") }),
  });

  const onDelete = () => {
    void Dialog.confirm({
      title: "删除确认",
      content: "删除为不可逆操作，确认删除该控件包？",
      onConfirm: () => {
        remove.mutate();
      },
      onCancel: () => {
        /* 取消不发任何请求 */
      },
    });
  };

  const busy = install.isPending || rollback.isPending || remove.isPending;

  if (item.state === "GENERATED") {
    return (
      <Button size="mini" color="primary" loading={busy} onClick={() => install.mutate()}>
        安装
      </Button>
    );
  }
  if (item.state === "INSTALLED") {
    return (
      <>
        <Button size="mini" color="primary" fill="outline" loading={busy} onClick={() => rollback.mutate(null)}>
          回滚
        </Button>
        <Button size="mini" color="danger" fill="outline" loading={busy} onClick={onDelete}>
          删除
        </Button>
      </>
    );
  }
  // DELETED 为终态：只读证据，无写操作入口
  return <Tag color="default">终态（只读）</Tag>;
}

/* ------------------------------- 详情抽屉 ------------------------------- */

function KvRow(props: { k: string; v: ReactNode }) {
  return (
    <div style={{ display: "flex", gap: 8, fontSize: 13, padding: "4px 0" }}>
      <span style={{ color: "#888", minWidth: 96 }}>{props.k}</span>
      <span style={{ wordBreak: "break-all" }}>{props.v}</span>
    </div>
  );
}

function CheckList(props: { title: string; data: unknown }) {
  const d = rec(props.data);
  const passed = d.passed === true;
  const violations = arr(d.violations);
  const cases = arr(d.cases);
  return (
    <div style={{ marginTop: 12 }}>
      <div style={{ fontWeight: 600, marginBottom: 4 }}>
        {props.title}：
        {passed ? <Tag color="success">通过</Tag> : <Tag color="danger">未通过</Tag>}
      </div>
      {violations.length > 0 && (
        <div style={{ fontSize: 12, color: "#fa541c" }}>
          {violations.map((v, i) => (
            <div key={i}>· {typeof v === "string" ? v : JSON.stringify(v)}</div>
          ))}
        </div>
      )}
      {cases.length > 0 && (
        <div style={{ fontSize: 12, color: "#666" }}>
          {cases.map((c, i) => (
            <div key={i}>· {typeof c === "string" ? c : JSON.stringify(c)}</div>
          ))}
        </div>
      )}
    </div>
  );
}

function DetailDrawer(props: { bundleId: string | null; onClose: () => void }) {
  const { bundleId, onClose } = props;
  const evidenceQuery = useQuery({
    queryKey: ["bundle-evidence", bundleId],
    queryFn: () => apiFetch<unknown>(`/api/bundles/${bundleId ?? ""}/evidence`),
    enabled: bundleId !== null,
  });

  const err = evidenceQuery.error;
  const e = evidenceQuery.data !== undefined ? rec(evidenceQuery.data) : null;
  const manifest = e !== null ? rec(e.manifest) : null;

  return (
    <Popup visible={bundleId !== null} onMaskClick={onClose} bodyStyle={{ minHeight: "60vh", borderRadius: "12px 12px 0 0" }}>
      <div style={{ padding: 16 }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
          <span style={{ fontWeight: 600, fontSize: 16 }}>证据详情</span>
          <Button size="mini" fill="none" onClick={onClose}>
            关闭
          </Button>
        </div>
        {evidenceQuery.isPending && <SpinLoading />}
        {evidenceQuery.isError && (
          <div role="alert" style={{ color: "#fa541c", fontSize: 13 }}>
            {reasonText(err instanceof ApiError ? err.code : "CONTRACT_MISMATCH")}
            {err instanceof Error && err.message !== "" && `：${err.message}`}
          </div>
        )}
        {e !== null && manifest !== null && (
          <>
            <KvRow k="widget_type" v={str(manifest.widget_type, "-")} />
            <KvRow k="grid" v={str(manifest.grid, "-")} />
            <KvRow
              k="capabilities"
              v={
                arr(manifest.capabilities).length === 0
                  ? "-"
                  : arr(manifest.capabilities).map((c, i) => <Tag key={i} color="primary">{str(c, "?")}</Tag>)
              }
            />
            <KvRow k="recipe_version" v={str(manifest.recipe_version, "-")} />
            <KvRow k="trace 引用" v={str(e.trace, "-") || "-"} />
            <CheckList title="静态校验 static_check" data={e.static_check} />
            <CheckList title="沙箱测试 sandbox_test" data={e.sandbox_test} />
          </>
        )}
      </div>
    </Popup>
  );
}

/* ------------------------------- 页面主体 ------------------------------- */

const STATE_FILTERS = [
  { label: "全部", value: "" },
  { label: "已生成", value: "GENERATED" },
  { label: "已安装", value: "INSTALLED" },
  { label: "已删除", value: "DELETED" },
] as const;

function WidgetWall() {
  const [state, setState] = useState<string>("");
  const [detailId, setDetailId] = useState<string | null>(null);

  const listQuery = useQuery({
    queryKey: ["bundles", state],
    queryFn: () =>
      apiFetch<{ items: unknown[]; next_cursor: string }>(
        `/api/bundles?state=${encodeURIComponent(state)}&limit=50`,
      ),
  });

  // 失败占位卡内的「查看详情」→ 打开抽屉（同页面事件，避免层层回调穿透 ErrorBoundary）
  useEffect(() => {
    const onOpen = (e: Event) => {
      const id = (e as CustomEvent<string>).detail;
      if (typeof id === "string" && id !== "") setDetailId(id);
    };
    window.addEventListener("wp:open-widget-detail", onOpen);
    return () => window.removeEventListener("wp:open-widget-detail", onOpen);
  }, []);

  const items = listQuery.data !== undefined ? arr(listQuery.data.items).map(toBundleItem) : [];
  // 防御：过滤掉缺 bundle_id 的脏数据
  const validItems = items.filter((it) => it.bundleId !== "");

  return (
    <div style={{ minHeight: "100vh", background: "#f5f5f5" }}>
      <NavBar backArrow={false} right={<Button size="mini" fill="none" onClick={() => void listQuery.refetch()}>刷新</Button>}>
        控件墙
      </NavBar>
      <div style={{ padding: 12 }}>
        <Selector
          options={STATE_FILTERS.map((o) => ({ label: o.label, value: o.value }))}
          value={[state]}
          onChange={(v) => setState(v.length > 0 ? (v[0] as string) : "")}
        />
      </div>

      <div style={{ padding: "0 12px 24px" }}>
        {listQuery.isPending && (
          <div style={{ display: "grid", placeItems: "center", padding: 48 }}>
            <SpinLoading style={{ "--size": "28px" }} />
          </div>
        )}
        {listQuery.isError && (
          <div
            role="alert"
            style={{
              margin: "24px auto",
              maxWidth: 360,
              padding: 16,
              background: "#fff1f0",
              border: "1px solid #ffa39e",
              borderRadius: 8,
              fontSize: 13,
              color: "#cf1322",
              textAlign: "center",
            }}
          >
            {listQuery.error instanceof ApiError && listQuery.error.status === 403
              ? "无权限：当前账号无控件墙访问权限（403）"
              : `加载失败：${
                  listQuery.error instanceof ApiError
                    ? reasonText(listQuery.error.code)
                    : (listQuery.error instanceof Error ? listQuery.error.message : "未知错误")
                }`}
            <div style={{ marginTop: 8 }}>
              <Button size="mini" fill="outline" onClick={() => void listQuery.refetch()}>
                重试
              </Button>
            </div>
          </div>
        )}
        {listQuery.isSuccess && validItems.length === 0 && (
          <Empty
            style={{ padding: 48 }}
            description={state === "" ? "暂无控件包，去会话里生成一个吧" : `暂无「${stateLabel(state)}」状态的控件包`}
          />
        )}
        {validItems.length > 0 && (
          <Grid columns={2} gap={12}>
            {validItems.map((item) => (
              <Grid.Item key={item.bundleId}>
                {/* ErrorBoundary：单卡渲染异常隔离，不拖垮其余卡片 */}
                <ErrorBoundary
                  fallback={(err) => (
                    <Card title={item.bundleId.slice(0, 8)}>
                      <FailureBox code="WIDGET_ERROR" detail={`卡片渲染异常：${err.message}`} />
                    </Card>
                  )}
                >
                  <WidgetCard item={item} onOpenDetail={setDetailId} />
                </ErrorBoundary>
              </Grid.Item>
            ))}
          </Grid>
        )}
      </div>

      <DetailDrawer bundleId={detailId} onClose={() => setDetailId(null)} />
    </div>
  );
}

/** 页面入口：自持 QueryClientProvider（App 壳未挂 Provider）。 */
export default function WidgetWallPage() {
  return (
    <QueryClientProvider client={queryClient}>
      <WidgetWall />
    </QueryClientProvider>
  );
}
