/**
 * M13 登录页：登录 / 注册双模式切换（§4.1 auth 端点）。
 *
 * - 登录成功：setTokens 持久化双令牌 → 清空 URL 参数整页刷新，
 *   App 壳按 localStorage token 切到会话中心（无 react-router，简化处理）。
 * - 注册重复邮箱 HTTP 409 → 「邮箱已注册」；登录凭据错 401 → 「邮箱或密码错误」。
 * - 401 时 apiClient 会广播 wp:unauthorized，App 壳负责切回本页。
 *
 * 视觉（拷问重设计 2026-11-26）：渐变品牌头 + 卡片式表单，与全站主题一致。
 */
import { useState } from "react";
import { Button, Form, Input, Toast } from "antd-mobile";
import { ApiError, apiPost, setTokens } from "../lib/apiClient.ts";

/** /api/auth/register|login 成功响应 data（login 不回 email，故标记可选）。 */
interface AuthResponse {
  access_token: string;
  refresh_token: string;
  user: { id: string; email?: string; role: string };
}

const THEME = {
  gradient: "linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%)",
  card: "#ffffff",
  radius: 20,
  shadow: "0 8px 30px rgba(79, 70, 229, 0.12)",
  primary: "#4f46e5",
} as const;

export default function LoginPage() {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm();

  /** 提交登录 / 注册；成功后写令牌并清空 search 跳会话中心。 */
  const handleSubmit = async (values: { email?: string; password?: string }) => {
    const email = (values.email ?? "").trim();
    const password = values.password ?? "";
    if (email === "" || password === "") {
      Toast.show({ content: "请输入邮箱和密码" });
      return;
    }
    setLoading(true);
    try {
      const data = await apiPost<AuthResponse>(
        mode === "login" ? "/api/auth/login" : "/api/auth/register",
        { email, password },
      );
      setTokens(data.access_token, data.refresh_token);
      // 清空 URL 参数并整页刷新：App 壳重读 token 渲染会话中心
      window.location.search = "";
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 409) {
          Toast.show({ content: "邮箱已注册" });
        } else if (err.status === 401 && mode === "login") {
          Toast.show({ content: "邮箱或密码错误" });
        } else {
          Toast.show({ content: err.message });
        }
      } else {
        Toast.show({ content: "网络异常，请稍后重试" });
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      style={{
        minHeight: "100dvh",
        background: THEME.gradient,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* 品牌头 */}
      <div style={{ padding: "64px 28px 40px", color: "#fff" }}>
        <div
          aria-hidden="true"
          style={{
            width: 56,
            height: 56,
            borderRadius: 16,
            background: "rgba(255,255,255,0.18)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontSize: 28,
            marginBottom: 16,
          }}
        >
          🧩
        </div>
        <h1 style={{ fontSize: 26, margin: 0, fontWeight: 700 }}>WidgetPilot</h1>
        <p style={{ marginTop: 8, marginBottom: 0, opacity: 0.85, fontSize: 14 }}>
          一句话生成手机桌面控件 · {mode === "login" ? "登录后开始创作" : "注册新账号"}
        </p>
      </div>

      {/* 表单卡片 */}
      <div
        style={{
          flex: 1,
          margin: "0 20px",
          padding: "28px 20px 24px",
          background: THEME.card,
          borderRadius: `${THEME.radius}px ${THEME.radius}px 0 0`,
          boxShadow: THEME.shadow,
        }}
      >
        <Form form={form} layout="vertical" onFinish={handleSubmit}>
          <Form.Item name="email" label="邮箱">
            <Input placeholder="请输入邮箱" type="email" clearable autoComplete="email" />
          </Form.Item>
          <Form.Item name="password" label="密码">
            <Input placeholder="请输入密码" type="password" clearable />
          </Form.Item>
          <Button
            block
            color="primary"
            size="large"
            loading={loading}
            onClick={() => form.submit()}
            style={{
              borderRadius: 999,
              height: 46,
              fontWeight: 600,
              background: THEME.gradient,
              border: "none",
              marginTop: 8,
            }}
          >
            {mode === "login" ? "登录" : "注册并开始"}
          </Button>
        </Form>
        <div style={{ textAlign: "center", marginTop: 18 }}>
          <a
            onClick={() => setMode(mode === "login" ? "register" : "login")}
            style={{ color: THEME.primary, fontSize: 14 }}
          >
            {mode === "login" ? "没有账号？免费注册" : "已有账号？去登录"}
          </a>
        </div>
        <div
          style={{
            marginTop: 28,
            paddingTop: 16,
            borderTop: "1px solid #f0f1f5",
            fontSize: 12,
            color: "#9aa0b0",
            textAlign: "center",
            lineHeight: 1.6,
          }}
        >
          生成的控件经过安全校验与沙箱测试，
          <br />
          全程可暂停、可继续、可回看。
        </div>
      </div>
    </div>
  );
}
