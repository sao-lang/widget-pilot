/**
 * M13 登录页：登录 / 注册双模式切换（§4.1 auth 端点）。
 *
 * - 登录成功：setTokens 持久化双令牌 → 清空 URL 参数整页刷新，
 *   App 壳按 localStorage token 切到会话中心（无 react-router，简化处理）。
 * - 注册重复邮箱 HTTP 409 → 「邮箱已注册」；登录凭据错 401 → 「邮箱或密码错误」。
 * - 401 时 apiClient 会广播 wp:unauthorized，App 壳负责切回本页。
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
        minHeight: "100vh",
        padding: "0 24px",
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
        background: "var(--adm-color-background)",
      }}
    >
      <div style={{ textAlign: "center", marginBottom: 32 }}>
        <h1 style={{ fontSize: 28, margin: 0 }}>WidgetPilot</h1>
        <p style={{ color: "var(--adm-color-text-secondary)", marginTop: 8, marginBottom: 0 }}>
          AI 小组件工作台 · {mode === "login" ? "登录后开始生成" : "注册新账号"}
        </p>
      </div>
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
        >
          {mode === "login" ? "登录" : "注册"}
        </Button>
      </Form>
      <div style={{ textAlign: "center", marginTop: 16 }}>
        <a
          onClick={() => setMode(mode === "login" ? "register" : "login")}
          style={{ color: "var(--adm-color-primary)" }}
        >
          {mode === "login" ? "没有账号？去注册" : "已有账号？去登录"}
        </a>
      </div>
    </div>
  );
}
