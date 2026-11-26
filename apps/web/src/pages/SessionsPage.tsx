/**
 * M13 会话中心页：会话列表 + 新建 + 状态筛选 + 偏好设置。
 *
 * - 列表：GET /api/sessions；标题纯文本渲染（禁 dangerouslySetInnerHTML），
 *   8 态 Tag 全覆盖；最后活动时间 = 时区显示 + 相对时间（纯函数见 session-utils.ts）。
 * - 断点恢复：PAUSED / AWAITING_INPUT 行「从断点继续」→ 导航 ?sessionId=xxx
 *   （携带 last_seq 的恢复由 SessionPage 自行拉快照，列表页只导航）。
 * - FAILED 行：reason_code 中文文案（绝不显示裸「失败」）+ evidence_ref 证据入口。
 * - 新建：Dialog 内标题可选 + 六规格选择器（可跳过）→ POST /api/sessions；
 *   不乐观插入，拿到真实 id 才导航；失败 Toast。
 * - 偏好（M13 R12）：GET 展示 + PUT 结构化字段（palette / preferred_grids）+
 *   「清空偏好」Dialog 二次确认后 DELETE 全清。
 */
import { useCallback, useEffect, useState } from "react";
import {
  Button,
  Card,
  Dialog,
  DotLoading,
  ErrorBlock,
  Input,
  NavBar,
  Selector,
  Tag,
  Toast,
} from "antd-mobile";
import { ApiError, apiFetch, apiPost, clearTokens } from "../lib/apiClient.ts";
import {
  GRID_OPTIONS,
  SESSION_STATES,
  SESSION_STATE_META,
  formatTimeWithZone,
  reasonCodeText,
  relativeTime,
  type SessionSummary,
} from "./session-utils.ts";

/** GET /api/users/me/preferences 返回的单个偏好字段视图。 */
interface PreferenceFieldView {
  value: unknown;
  source: string;
  weight: number;
  evidence_count: number;
  updated_at: string;
}

/** GET /api/users/me/preferences 返回 data。 */
interface PreferencesData {
  user_id: string;
  version: number;
  fields: Record<string, PreferenceFieldView>;
}

/** 偏好字段名 → 中文文案（GET 结果展示用）。 */
const PREFERENCE_FIELD_TEXT: Record<string, string> = {
  palette: "配色偏好",
  preferred_grids: "常用规格",
  preferred_widget_types: "常用控件类型",
};

/** 状态筛选值 → 中文文案。 */
const FILTER_LABEL: Record<string, string> = {
  ALL: "全部",
  DRAFT: "草稿",
  RUNNING: "运行中",
  PAUSED: "已暂停",
  AWAITING_INPUT: "等待输入",
  VALIDATING: "校验中",
  COMPLETED: "已完成",
  FAILED: "出错",
  CANCELLED: "已取消",
};

export default function SessionsPage() {
  // ---------- 列表 ----------
  const [items, setItems] = useState<SessionSummary[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<{ message: string; traceId: string } | null>(null);
  const [filter, setFilter] = useState<string>("ALL");

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await apiFetch<{ items: SessionSummary[] }>("/api/sessions");
      setItems(data.items);
    } catch (err) {
      const traceId = err instanceof ApiError ? err.traceId : "";
      const message = err instanceof Error ? err.message : "网络异常";
      setError({ message, traceId });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  // ---------- 新建会话 ----------
  const [createOpen, setCreateOpen] = useState(false);
  const [createTitle, setCreateTitle] = useState("");
  const [createGrid, setCreateGrid] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  /** 新建提交：标题/规格均可跳过；拿到真实 id 才导航，不乐观插入。 */
  const submitCreate = async () => {
    if (creating) return;
    setCreating(true);
    try {
      const body: { title?: string; grid?: string } = {};
      const title = createTitle.trim();
      if (title !== "") body.title = title;
      if (createGrid !== null) body.grid = createGrid;
      const created = await apiPost<SessionSummary>("/api/sessions", body);
      // 导航到 M14 会话页（页面整载，App 壳按 sessionId 分发）
      window.location.search = `?sessionId=${encodeURIComponent(created.id)}`;
    } catch (err) {
      Toast.show({
        content: err instanceof ApiError ? err.message : "创建会话未成功，请重试",
      });
      setCreating(false);
    }
  };

  // ---------- 偏好设置 ----------
  const [prefsOpen, setPrefsOpen] = useState(false);
  const [prefs, setPrefs] = useState<PreferencesData | null>(null);
  const [prefsLoading, setPrefsLoading] = useState(false);
  const [prefsError, setPrefsError] = useState<{ message: string; traceId: string } | null>(null);
  const [prefPalette, setPrefPalette] = useState("");
  const [prefGrids, setPrefGrids] = useState<string[]>([]);
  const [prefSaving, setPrefSaving] = useState(false);

  /** 打开偏好浮层：拉取 GET /api/users/me/preferences 并预填表单。 */
  const openPrefs = useCallback(async () => {
    setPrefsOpen(true);
    setPrefs(null);
    setPrefsError(null);
    setPrefPalette("");
    setPrefGrids([]);
    setPrefsLoading(true);
    try {
      const data = await apiFetch<PreferencesData>("/api/users/me/preferences");
      setPrefs(data);
      const pa = data.fields.palette;
      if (pa !== undefined && typeof pa.value === "string") setPrefPalette(pa.value);
      const pg = data.fields.preferred_grids;
      if (pg !== undefined && Array.isArray(pg.value)) {
        setPrefGrids(pg.value.filter((v): v is string => typeof v === "string"));
      }
    } catch (err) {
      setPrefsError({
        message: err instanceof Error ? err.message : "网络异常",
        traceId: err instanceof ApiError ? err.traceId : "",
      });
    } finally {
      setPrefsLoading(false);
    }
  }, []);

  /** 保存偏好：PUT 结构化字段（palette / preferred_grids），至少填一项。 */
  const savePrefs = async () => {
    if (prefSaving) return;
    if (prefPalette.trim() === "" && prefGrids.length === 0) {
      Toast.show({ content: "请至少填写一项偏好，或直接清空" });
      return;
    }
    setPrefSaving(true);
    try {
      await apiFetch("/api/users/me/preferences", {
        method: "PUT",
        body: JSON.stringify({
          palette: prefPalette.trim() === "" ? null : prefPalette.trim(),
          preferred_grids: prefGrids.length === 0 ? null : prefGrids,
        }),
      });
      Toast.show({ content: "偏好已保存" });
      setPrefsOpen(false);
    } catch (err) {
      Toast.show({ content: err instanceof Error ? err.message : "保存未成功" });
    } finally {
      setPrefSaving(false);
    }
  };

  /** 清空偏好：Dialog 二次确认 → DELETE 全清 → 重新拉取。 */
  const clearPrefs = () => {
    Dialog.confirm({
      title: "清空偏好",
      content: "将清除全部偏好（含显式与习得），确定继续？",
      confirmText: "清空",
      cancelText: "取消",
      onConfirm: async () => {
        try {
          await apiFetch("/api/users/me/preferences", {
            method: "DELETE",
            body: "{}",
          });
          Toast.show({ content: "偏好已清空" });
          setPrefsOpen(false);
        } catch (err) {
          Toast.show({ content: err instanceof Error ? err.message : "清空未成功" });
        }
      },
    });
  };

  // ---------- 渲染 ----------
  const filtered =
    items === null || filter === "ALL"
      ? items
      : items.filter((s) => s.state === filter);

  return (
    <div style={{ minHeight: "100dvh", background: "#f5f6fa" }}>
      {/* 渐变头部（拷问重设计）：品牌 + 收纳操作 + 主行动按钮 */}
      <header
        style={{
          background: "linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)",
          padding: "20px 20px 18px",
          borderRadius: "0 0 24px 24px",
          color: "#fff",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <div>
            <div style={{ fontSize: 18, fontWeight: 700 }}>我的会话</div>
            <div style={{ fontSize: 12, opacity: 0.85, marginTop: 2 }}>
              一句话生成手机桌面控件
            </div>
          </div>
          <div style={{ display: "flex", gap: 10 }}>
            <button
              type="button"
              onClick={() => void openPrefs()}
              style={{
                background: "rgba(255,255,255,0.18)",
                color: "#fff",
                border: "none",
                borderRadius: 999,
                padding: "6px 14px",
                fontSize: 13,
              }}
            >
              偏好
            </button>
            <button
              type="button"
              onClick={() => {
                // 退出登录：清令牌并广播 401（App 壳切回登录页）
                clearTokens();
              }}
              style={{
                background: "rgba(255,255,255,0.18)",
                color: "#fff",
                border: "none",
                borderRadius: 999,
                padding: "6px 14px",
                fontSize: 13,
              }}
            >
              退出
            </button>
          </div>
        </div>
      </header>

      {/* 状态筛选：全部 + 8 态 */}
      <div style={{ padding: "12px 16px 0" }}>
        <Selector
          options={[
            { label: "全部", value: "ALL" },
            ...SESSION_STATES.map((s) => ({ label: FILTER_LABEL[s] ?? s, value: s })),
          ]}
          value={[filter]}
          onChange={(v) => setFilter(v[0] ?? "ALL")}
        />
      </div>

      {loading && (
        <div style={{ padding: 32, textAlign: "center" }}>
          <DotLoading color="primary" />
          <span>会话加载中</span>
        </div>
      )}

      {!loading && error !== null && (
        <div style={{ padding: 24, textAlign: "center" }}>
          <ErrorBlock
            title="加载遇到一点问题"
            description={error.message}
          />
          <Button color="primary" fill="outline" onClick={() => void load()}>
            重试
          </Button>
        </div>
      )}

      {!loading && error === null && items !== null && items.length === 0 && (
        <ErrorBlock
          title="还没有会话"
          description="点下方「+ 新建」开始你的第一个控件 ✨"
        />
      )}

      {!loading && error === null && items !== null && items.length > 0 && filtered !== null && filtered.length === 0 && (
        <ErrorBlock title="当前筛选下没有会话" description="切换状态筛选查看其他会话" />
      )}

      {!loading && error === null && filtered !== null && filtered.length > 0 && (
        <div style={{ display: "flex", flexDirection: "column", gap: 12, padding: "12px 16px" }}>
          {filtered.map((s) => {
            const meta = SESSION_STATE_META[s.state as keyof typeof SESSION_STATE_META] ?? {
              text: s.state,
              color: "default" as const,
              fill: "solid" as const,
            };
            return (
              <Card
                key={s.id}
                onClick={() => {
                  // 点击卡片进入会话（断点恢复入口保留为显式按钮）
                  window.location.search = `?sessionId=${encodeURIComponent(s.id)}`;
                }}
                style={{
                  borderRadius: 16,
                  boxShadow: "0 2px 10px rgba(79, 70, 229, 0.08)",
                  border: "none",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: 8,
                  }}
                >
                  {/* 标题纯文本渲染，禁 dangerouslySetInnerHTML */}
                  <span style={{ fontWeight: 600, wordBreak: "break-all" }}>
                    {s.title === null || s.title === "" ? "未命名会话" : s.title}
                  </span>
                  <Tag color={meta.color} fill={meta.fill}>
                    {meta.text}
                  </Tag>
                </div>
                <div
                  style={{
                    marginTop: 8,
                    fontSize: 12,
                    color: "var(--adm-color-weak)",
                    display: "flex",
                    gap: 8,
                    alignItems: "center",
                    flexWrap: "wrap",
                  }}
                >
                  {s.grid !== null && s.grid !== "" && (
                    <Tag color="primary" fill="outline">
                      {s.grid}
                    </Tag>
                  )}
                  <span>
                    最后活动：{formatTimeWithZone(s.updated_at)}（{relativeTime(s.updated_at)}）
                  </span>
                </div>
                {(s.state === "PAUSED" || s.state === "AWAITING_INPUT") && (
                  <div style={{ marginTop: 8 }}>
                    <Button
                      size="mini"
                      color="primary"
                      fill="outline"
                      onClick={() => {
                        // 只导航；携带 last_seq 的断点恢复由 SessionPage 自拉快照
                        window.location.search = `?sessionId=${encodeURIComponent(s.id)}`;
                      }}
                    >
                      从断点继续
                    </Button>
                  </div>
                )}
                {s.state === "FAILED" && (
                  <div
                    style={{
                      marginTop: 8,
                      fontSize: 12,
                      color: "var(--adm-color-danger)",
                      background: "#fef2f2",
                      borderRadius: 8,
                      padding: "6px 10px",
                    }}
                  >
                    {reasonCodeText(s.reason_code ?? "")}
                  </div>
                )}
              </Card>
            );
          })}
        </div>
      )}

      {/* 悬浮新建按钮（主行动入口） */}
      <button
        type="button"
        aria-label="新建会话"
        onClick={() => {
          setCreateTitle("");
          setCreateGrid(null);
          setCreateOpen(true);
        }}
        style={{
          position: "fixed",
          right: 20,
          bottom: 28,
          width: 60,
          height: 60,
          borderRadius: "50%",
          background: "linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)",
          color: "#fff",
          border: "none",
          fontSize: 30,
          lineHeight: 1,
          boxShadow: "0 6px 18px rgba(79,70,229,0.4)",
          cursor: "pointer",
        }}
      >
        +
      </button>

      {/* 新建会话弹窗 */}
      <Dialog
        visible={createOpen}
        title="新建会话"
        onClose={() => setCreateOpen(false)}
        content={
          <div>
            <Input
              placeholder="标题（可选）"
              value={createTitle}
              onChange={setCreateTitle}
              clearable
            />
            <div
              style={{
                marginTop: 12,
                marginBottom: 4,
                fontSize: 13,
                color: "var(--adm-color-text-secondary)",
              }}
            >
              规格（可跳过不选）
            </div>
            <Selector
              options={GRID_OPTIONS.map((g) => ({ label: g, value: g }))}
              value={createGrid === null ? [] : [createGrid]}
              onChange={(v) => setCreateGrid(v.length === 0 ? null : v[v.length - 1])}
            />
          </div>
        }
        actions={[
          { key: "cancel", text: "取消", onClick: () => setCreateOpen(false) },
          {
            key: "ok",
            text: creating ? "创建中" : "创建",
            onClick: () => void submitCreate(),
          },
        ]}
      />

      {/* 偏好设置浮层（M13 R12：读 + 结构化写 + 清空二次确认） */}
      <Dialog
        visible={prefsOpen}
        title="偏好设置"
        onClose={() => setPrefsOpen(false)}
        content={
          prefsLoading ? (
            <div style={{ padding: 16, textAlign: "center" }}>
              <DotLoading color="primary" />
              <span>偏好加载中</span>
            </div>
          ) : prefsError !== null ? (
            <div style={{ padding: 8 }}>
              <ErrorBlock
                title="偏好读取未成功"
                description={`${prefsError.message}${prefsError.traceId === "" ? "" : ` · traceId: ${prefsError.traceId}`}`}
              />
              <Button color="primary" fill="outline" size="mini" onClick={() => void openPrefs()}>
                重试
              </Button>
            </div>
          ) : (
            <div>
              {prefs !== null && (
                <div style={{ fontSize: 12, color: "var(--adm-color-weak)", marginBottom: 8 }}>
                  已存偏好（版本 {prefs.version}）：
                  {Object.keys(prefs.fields).length === 0
                    ? "无"
                    : Object.entries(prefs.fields).map(([name, f]) => (
                        <div key={name}>
                          {PREFERENCE_FIELD_TEXT[name] ?? name}：{JSON.stringify(f.value)}（来源{" "}
                          {f.source}）
                        </div>
                      ))}
                </div>
              )}
              <Input
                placeholder="配色偏好（可选，如 dark）"
                value={prefPalette}
                onChange={setPrefPalette}
                clearable
              />
              <div
                style={{
                  marginTop: 12,
                  marginBottom: 4,
                  fontSize: 13,
                  color: "var(--adm-color-text-secondary)",
                }}
              >
                常用规格（可多选）
              </div>
              <Selector
                options={GRID_OPTIONS.map((g) => ({ label: g, value: g }))}
                value={prefGrids}
                onChange={(v) => setPrefGrids(v)}
                multiple
              />
              <div style={{ marginTop: 12, display: "flex", gap: 8 }}>
                <Button
                  size="mini"
                  color="primary"
                  fill="outline"
                  loading={prefSaving}
                  onClick={() => void savePrefs()}
                >
                  保存偏好
                </Button>
                <Button size="mini" color="danger" fill="none" onClick={clearPrefs}>
                  清空偏好
                </Button>
              </div>
            </div>
          )
        }
        actions={[{ key: "close", text: "关闭", onClick: () => setPrefsOpen(false) }]}
      />
    </div>
  );
}
