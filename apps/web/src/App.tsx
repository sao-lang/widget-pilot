/**
 * M12/M13 路由壳（URL 参数路由，无 react-router 依赖）。
 * 页面分两面（ADR-030）：
 * - 用户面（pages/）：登录/会话列表/生成会话/控件墙；
 * - 开发面（dev/）：?traceId=xxx → M18 链路追踪页、?view=metrics → M11 指标趋势、
 *   ?view=cost → P1 成本报表、?view=traces → ADR-028 跨会话 trace 列表、
 *   ?view=widgets → M16 控件墙（预览调试）。
 * - 其余 → 会话壳（未登录 → LoginPage；已登录 → SessionsPage，
 *   ?sessionId=xxx → M14 生成会话页）
 */
import { useEffect, useState } from "react";

import MetricsTrendPage from "./dev/metrics/MetricsTrendPage.tsx";
import CostReportPage from "./dev/metrics/CostReportPage.tsx";
import LoginPage from "./pages/LoginPage.tsx";
import SessionPage from "./pages/SessionPage.tsx";
import SessionsPage from "./pages/SessionsPage.tsx";
import WidgetWallPage from "./pages/WidgetWallPage.tsx";
import TraceListPage from "./dev/trace/TraceListPage.tsx";
import TracePage from "./dev/trace/TracePage.tsx";
import { getToken } from "./lib/apiClient.ts";

export default function App() {
  const params = new URLSearchParams(window.location.search);
  const traceId = params.get("traceId");
  const view = params.get("view");
  const sessionId = params.get("sessionId");
  // 401 广播（apiClient.clearTokens 触发）→ 切回登录页
  const [authed, setAuthed] = useState(() => {
    const token = getToken();
    return token !== null && token !== "";
  });

  useEffect(() => {
    const onUnauthorized = () => setAuthed(false);
    window.addEventListener("wp:unauthorized", onUnauthorized);
    return () => window.removeEventListener("wp:unauthorized", onUnauthorized);
  }, []);

  if (traceId !== null) return <TracePage traceId={traceId} />;
  if (view === "metrics") return <MetricsTrendPage />;
  if (view === "cost") return <CostReportPage />;
  if (view === "traces") return <TraceListPage />;
  if (view === "widgets") return <WidgetWallPage />;
  if (!authed) return <LoginPage />;
  if (sessionId !== null && sessionId !== "") {
    return <SessionPage sessionId={sessionId} />;
  }
  return <SessionsPage />;
}
