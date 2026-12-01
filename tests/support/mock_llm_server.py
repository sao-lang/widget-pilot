"""E2E 用的 OpenAI 兼容 mock LLM 服务（**测试专用**，不进生产源码）。

背景：无真实模型端点/key 时，REST 全链路（登录→建会话→提交消息→意图护栏→
CALL_MODEL→终态→SSE→trace）无法走到 CALL_MODEL 之外。本服务提供一个最小
``POST {任意路径}/chat/completions`` 端点，返回脚本化补全，使 M03 provider
（``POST {base_url}/chat/completions``）真跑通。

响应模式（按 ``MODEL_MOCK_MODE`` 环境变量）：
- ``done``（默认）：返回 ``{"signal":"DONE","bundle_ref":"b-e2e","reason":"OK"}``
  ——让 run() 终态 DONE，走完 14 步链路的骨架。
- ``spec_then_done``：第一次调用返回 minimal WidgetSpec JSON（触发 spec 渲染
  路径），第二次返回 DONE。供流式页面演示多步。

启动：``python tests/support/mock_llm_server.py [port]``（默认 8901）。
用法（E2E）：
    MODEL_ENDPOINT=http://127.0.0.1:8901/v1 MODEL_API_KEY=mock-key \
    MODEL_NAME=mock-model 启动 control-plane。
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

_DONE = {"signal": "DONE", "bundle_ref": "b-e2e", "reason": "OK"}

_SPEC = {
    "signal": "SPEC",
    "spec": {
        "spec_version": "1.0",
        "widget_id": "w-e2e",
        "grid": "2x2",
        "widget_type": "clock",
        "intent": "2x2 数字时钟",
        "attachments": [],
        "layout_slots": [{"slot": "main", "content": "时钟"}],
        "capabilities": ["date", "theme"],
        "data_contract": {"sources": ["time"], "storage_namespace": "e2e"},
        "style": {"palette": ["#3b82f6"]},
        "constraints": {"forbidden": [], "max_elements": 16},
        "language": "tsx",
        "react_version": "19",
        "import_allowlist": ["react", "@widget/bridge"],
        "export_contract": {"default": "Widget"},
        "props_contract": ["grid", "theme", "locale", "tick", "data"],
    },
}


def _completion_content() -> str:
    mode = os.getenv("MODEL_MOCK_MODE", "done")
    if mode == "spec_then_done":
        _STATE["calls"] += 1
        return json.dumps(_SPEC) if _STATE["calls"] % 2 == 1 else json.dumps(_DONE)
    return json.dumps(_DONE)


_STATE = {"calls": 0}


class _Handler(BaseHTTPRequestHandler):
    """最小 chat-completions 假端点；非 completions 路径 404。"""

    def do_POST(self) -> None:
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)  # 请求体不解析（脚本化返回）
        body = json.dumps(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 0,
                "model": "mock-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _completion_content()},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # 形参名对齐基类签名（None→Any 仅为静态签名，运行时日志行为不变）。
    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write("[mock-llm] " + format % args + "\n")


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8901
    server = HTTPServer(("127.0.0.1", port), _Handler)
    print(f"mock llm listening on http://127.0.0.1:{port} (mode={os.getenv('MODEL_MOCK_MODE', 'done')})")
    server.serve_forever()


if __name__ == "__main__":
    main()
