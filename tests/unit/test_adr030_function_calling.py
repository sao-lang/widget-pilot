"""ADR-030 原生 function calling 单测：tools 透传 / tool_calls 解析 / 鸭子回落。

真模型 FC 验证走 tests/realmodel（cheap tier 真端点）；本文件零外呼。
"""
from __future__ import annotations

import json
from typing import Any, cast

import httpx
import pytest

from packages.agent_core.injection import ModelGateway
from packages.agent_core.model import provider as model_provider
from packages.agent_core.model.providers.protocol import ProviderRequest
from packages.agent_core.model.providers.registry import ProviderRegistryGateway
from packages.agent_core.types import Message, ModelOutput, Usage
from packages.contracts.enums import ModelTier
from services.guardrails.interpreter.cloud_fc import CloudFcInterpreter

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


# ---- cloud_fc 层：原生 FC 优先 / 旧网关鸭子回落 ----
class _FcGateway:
    """FC 能力网关替身：签名含 tools，记录调用；按脚本返回 tool_calls。"""

    def __init__(self, tool_calls: tuple[dict, ...] = ()) -> None:
        self._tool_calls = tool_calls
        self.calls: list[dict] = []

    def complete(
        self, messages: list[Message], tier: str, stream: bool,
        tools: list[dict] | None = None,
    ) -> ModelOutput:
        self.calls.append({"tools": tools, "tier": tier})
        return ModelOutput(content="", usage=Usage(10, 10), tier=ModelTier.CHEAP, raw={}, tool_calls=self._tool_calls)


class _LegacyGateway:
    """旧签名网关替身（ADR-028 时代）：无 tools 参数，返回文本信封。"""

    def __init__(self, content: str) -> None:
        self._content = content
        self.calls = 0

    def complete(self, messages: list[Message], tier: str, stream: bool) -> ModelOutput:
        self.calls += 1
        return ModelOutput(content=self._content, usage=Usage(10, 10), tier=ModelTier.CHEAP)


def _envelope(intent: str, slots: dict, confidence: float = 0.9) -> str:
    return json.dumps({
        "intent": intent,
        "instances": [{"intent_id": intent, "slots": slots}],
        "missing_slots": [],
        "confidence": confidence,
    }, ensure_ascii=False)


def _tool_call(name: str, arguments: str) -> dict:
    return {"id": "c-1", "type": "function", "function": {"name": name, "arguments": arguments}}


def test_cloud_fc_native_tool_call_parsed() -> None:
    """网关支持 FC：tools 下发 + tool_calls[0].arguments 走同一 schema 校验。"""
    gw = _FcGateway((_tool_call(
        "submit_intent",
        _envelope("WIDGET_GENERATION", {"grid": "2x2", "host": "桌面"}),
    ),))
    fc = CloudFcInterpreter(gateway=gw)
    result = fc.interpret("帮我整一个放桌面的小玩意儿")
    assert result.kind == "compiled"
    assert result.instances[0].slots["grid"] == "2x2"
    assert gw.calls and gw.calls[0]["tools"] is not None
    assert gw.calls[0]["tools"][0]["function"]["name"] == "submit_intent"


def test_cloud_fc_wrong_tool_name_honest_fallback() -> None:
    """tool name 非 submit_intent → SCHEMA_MISMATCH（schema 硬约束不双标）。"""
    gw = _FcGateway((_tool_call("other_tool", "{}"),))
    result = CloudFcInterpreter(gateway=gw).interpret("随便说点什么")
    assert result.kind == "fallback" and result.reason == "SCHEMA_MISMATCH"


def test_cloud_fc_legacy_gateway_duck_fallback() -> None:
    """旧签名网关（无 tools 参数）：鸭子探测回落文本信封，存量零破坏。"""
    gw = _LegacyGateway(_envelope("WIDGET_GENERATION", {"grid": "2x2"}))
    # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个旧签名替身。
    fc = CloudFcInterpreter(gateway=cast(ModelGateway, gw))
    result = fc.interpret("做一个 2x2 的桌面卡片")
    assert result.kind == "compiled"
    assert gw.calls == 1
