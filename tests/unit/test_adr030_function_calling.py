"""ADR-030 原生 function calling 单测：tools 透传 / tool_calls 解析。

真模型 FC 验证走 tests/realmodel（cheap tier 真端点）；本文件零外呼。
ADR-032：cloud_fc 解析中间层已物理删除，其 submit_intent 工具 schema 迁为
IntentIR 契约资产（packages/contracts/intent_ir.schema.json），本文件只保留
provider/registry 层的 tools 透传与解析单测。
"""
from __future__ import annotations

from typing import Any, cast

import httpx
import pytest

from packages.agent_core.model import provider as model_provider
from packages.agent_core.model.providers.protocol import ProviderRequest
from packages.agent_core.model.providers.registry import ProviderRegistryGateway
from packages.agent_core.types import Message, ModelOutput, Usage
from packages.contracts.enums import ModelTier

_OK_OUT = ModelOutput(content="fine", usage=Usage(1, 1), tier=ModelTier.STANDARD, raw={})


# ---- provider 层：tools 进请求体 + 非流式 tool_calls 解析 ----
class _FakeResp:
    status_code = 200
    text = ""

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


def test_provider_complete_sends_tools_and_parses_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tools 非 None → 进请求体；非流式响应 message.tool_calls → ModelOutput.tool_calls。"""
    captured: dict = {}

    def fake_post(url: str, **kwargs: object) -> _FakeResp:
        captured["url"] = url
        captured["body"] = kwargs.get("json")
        return _FakeResp({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "c-1", "type": "function",
                        "function": {"name": "submit_intent", "arguments": '{"intent":"WIDGET_GENERATION"}'},
                    }],
                },
            }],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        })

    monkeypatch.setattr(httpx, "post", fake_post)
    tools = [{"type": "function", "function": {"name": "submit_intent", "parameters": {}}}]
    out = model_provider.complete(
        [Message("user", "hi")], tier="cheap", stream=False,
        endpoint="https://x.test/v1/chat/completions", api_key="k", model="m",
        tools=tools,
    )
    body = captured["body"]
    assert body["tools"] == tools  # 原样透传
    # cast 仅静态收窄 JsonValue 嵌套，运行时 tool_calls 与断言不变。
    calls = cast(tuple[dict[str, Any], ...], out.tool_calls)
    assert calls and calls[0]["function"]["name"] == "submit_intent"
    assert out.usage.input_tokens == 3


def test_provider_stream_with_tools_yields_no_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """诚实限制：流式+tools 的 delta.tool_calls 聚合未实现 → tool_calls 恒空。"""
    captured: dict = {}

    class _SSEResp:
        status_code = 200
        text = 'data: {"choices":[{"delta":{"content":"{}"}}],"usage":null}\n\ndata: [DONE]\n\n'

        def json(self) -> dict:  # pragma: no cover - 聚合路径不调用
            return {}

        def raise_for_status(self) -> None:
            return None

    def fake_post(url: str, **kwargs: object) -> _SSEResp:
        captured["body"] = kwargs.get("json")
        return _SSEResp()

    monkeypatch.setattr(httpx, "post", fake_post)
    out = model_provider.complete(
        [Message("user", "hi")], tier="cheap", stream=True,
        endpoint="https://x.test/v1/chat/completions", api_key="k", model="m",
        tools=[{"type": "function", "function": {"name": "t", "parameters": {}}}],
    )
    assert captured["body"]["stream"] is True
    assert captured["body"]["tools"] is not None
    assert out.tool_calls == ()  # 流式不解析（诚实降级，调用方回落文本信封）


# ---- registry 层：tools 透传进 ProviderRequest ----
class _CapturingAdapter:
    def __init__(self) -> None:
        self.last_req: ProviderRequest | None = None

    def complete(self, req: ProviderRequest) -> ModelOutput:
        self.last_req = req
        return _OK_OUT


def test_registry_passes_tools_into_provider_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """网关 complete(tools=...) → ProviderRequest.tools 原样携带（链首命中即返回）。"""
    import os

    os.environ.setdefault("PROVIDER_A_API_KEY", "k-a")
    os.environ.setdefault("PROVIDER_B_API_KEY", "k-b")
    yaml_text = """
schema_version: "1.0"
model_config_version: "v-fc"
providers:
  provider_a:
    name: provider_a
    wire_api: "chat_completions"
    base_url: "https://api.provider-a.com/v1"
    api_key_ref: "env:PROVIDER_A_API_KEY"
    models:
      pa-mini:
        tier_mapping: ["cheap", "standard", "frontier"]
        model_version: "2026-06"
        params: { temperature: 0, max_tokens: 8192, timeout_s: 45 }
capability_matrix:
  pa-mini:
    context_window: 128000
    max_output_tokens: 8192
    json_mode: "prompt_only"
    vision: false
    prompt_caching: "none"
    cost_per_1m: { input: 0.10, output: 0.40 }
fallback_chain:
  frontier: ["pa-mini"]
  standard: ["pa-mini"]
  cheap: ["pa-mini"]
"""
    p = tmp_path / "mp.yaml"
    p.write_text(yaml_text, encoding="utf-8")
    from packages.agent_core.model.providers.config import load_config

    gateway = ProviderRegistryGateway(load_config(str(p)))
    adapter = _CapturingAdapter()
    monkeypatch.setattr(gateway, "_adapters", {"provider_a": adapter})
    tools = [{"type": "function", "function": {"name": "t"}}]
    gateway.complete([Message("user", "hi")], "cheap", False, tools=tools)
    assert adapter.last_req is not None and adapter.last_req.tools == tools
