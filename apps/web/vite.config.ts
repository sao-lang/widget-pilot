import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// M01 §4.1：dev 直连本机 control-plane（VITE_API_BASE）；full 模式由 compose 覆写
// ADR-030：/api/bff 走 BFF（:8010，sse-ticket/SSE 反代/首屏聚合），其余直连
// control-plane（前端 SSE 切流经 BFF 为 Open，默认仍直连）。
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api/bff": {
        target: process.env.VITE_BFF_BASE ?? "http://127.0.0.1:8010",
        changeOrigin: true,
      },
      "/api": {
        target: process.env.VITE_API_BASE ?? "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
  build: { outDir: "dist" },
});
