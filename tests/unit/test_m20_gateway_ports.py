"""M06 级联真实端口（M20 实现）契约自检与行为测试（M20 §9.0 义务 #1/#2/#4）。

HTTP 打桩只 monkeypatch 本包 ``_post_json`` 出口（零外呼 I11）；fake gateway
只在测试文件内构造（test-only，非源码桩）。
"""
from __future__ import annotations

from typing import cast

import pytest

import packages.agent_core.model.providers.embedding as emb_mod
from packages.agent_core.injection import ModelGateway
from packages.agent_core.types import Message, ModelOutput, Usage
from packages.contracts.enums import ModelTier
from services.guardrails.gateway_ports import (
    GatewayEmbedder,
    GatewayIntentClassifier,
    GatewayIntentGateway,
)
from services.guardrails.ports import Embedder, IntentClassifier, IntentGateway
from services.guardrails.types import Embedding


class _FakeGateway:
    """返回预置内容的 fake ModelGateway（test-only）。"""

    def __init__(self, content: str) -> None:
        self._content = content
        self.calls: list[tuple[list[Message], str, bool]] = []

    def complete(self, messages: list[Message], tier: str, stream: bool) -> ModelOutput:
        self.calls.append((messages, tier, stream))
        return ModelOutput(
            content=self._content,
            usage=Usage(input_tokens=10, output_tokens=5),
            # cast 仅静态满足 ModelTier 声明；StrEnum 运行时值与原字符串相同。
            tier=cast(ModelTier, tier),
            raw={},
        )


class _FakeEmbeddingProvider:
    """最小 EmbeddingProvider 形状（字段对齐契约，避免 Pydantic 构造）。"""

    name = "emb_a"
    base_url = "https://emb.example.com/v1"
    api_key_ref = "env:EMB_A_API_KEY"
    model_id = "emb-a-v3"
    dim = 3
    cost_per_1m_tokens = 0.01


def test_m20_ports_satisfy_protocols() -> None:
    """M20 义务 #4：真实实现类与 M06 mock 桩同契约（runtime_checkable Protocol）。"""
    # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个测试替身。
    assert isinstance(GatewayIntentClassifier(cast(ModelGateway, _FakeGateway("{}"))), IntentClassifier)
    assert isinstance(GatewayIntentGateway(cast(ModelGateway, _FakeGateway("{}"))), IntentGateway)
    assert isinstance(
        GatewayEmbedder(_FakeEmbeddingProvider()), Embedder  # type: ignore[arg-type]
    )


def test_gateway_embedder_embed_and_similarity(monkeypatch: pytest.MonkeyPatch) -> None:
    """L2：真实端点向量 + 本地余弦相似度（I10 同版本）。"""
    monkeypatch.setenv("EMB_A_API_KEY", "k-test")

    def fake_post(base_url: str, api_key: str, path: str, body: dict) -> dict:
        assert base_url == "https://emb.example.com/v1"
        assert api_key == "k-test"
        assert path.endswith("/embeddings")
        assert body["model"] == "emb-a-v3"
        return {"data": [{"embedding": [0.1, 0.2, 0.3], "index": 0}]}

    monkeypatch.setattr(emb_mod, "_post_json", fake_post)
    embedder = GatewayEmbedder(_FakeEmbeddingProvider())  # type: ignore[arg-type]
    vec = embedder.embed("做个日历控件")
    assert isinstance(vec, Embedding)
    assert vec.values == (0.1, 0.2, 0.3)
    assert embedder.similarity(vec, Embedding(values=(0.1, 0.2, 0.3))) == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("content", "expect_parseable", "expect_intent"),
    [
        ('{"intent":"WIDGET_GENERATION"}', True, "WIDGET_GENERATION"),
        ('{"intent":"OUT_OF_SCOPE"}', False, None),  # L3/L4 不产生拒绝结论
        ("不是 JSON", False, None),
        ('{"intent":"NO_SUCH_KIND"}', False, None),
    ],
)
def test_l3_classifier_parse_rules(
    content: str, expect_parseable: bool, expect_intent: str | None
) -> None:
    """L3：可解析裁定 / 拒绝类不采纳 / 不可解析升级（ports.py 级联纪律）。"""
    # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个测试替身。
    clf = GatewayIntentClassifier(cast(ModelGateway, _FakeGateway(content)))
    result = clf.classify("帮我把日历加上翻月", 512)
    assert result.parseable is expect_parseable
    assert (result.intent.value if result.intent else None) == expect_intent


def test_l3_token_cap_enforced() -> None:
    """L3 token 上限强制（M06 §6.2：超限裁定按不可解析升级）。"""
    # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个测试替身。
    clf = GatewayIntentClassifier(cast(ModelGateway, _FakeGateway('{"intent":"WIDGET_GENERATION"}')))
    result = clf.classify("text", 1)  # usage 15 > 1 → 不可解析
    assert result.parseable is False


def test_l4_gateway_uses_frontier_tier() -> None:
    """L4：走 frontier 档（M20 fallback_chain.frontier 解析），只做放行方向归类。"""
    gw_model = _FakeGateway('{"intent":"WIDGET_MODIFY"}')
    # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个测试替身。
    l4 = GatewayIntentGateway(cast(ModelGateway, gw_model))
    result = l4.resolve("改一下颜色", 256)
    assert result.parseable is True
    assert result.intent is not None and result.intent.value == "WIDGET_MODIFY"
    assert gw_model.calls[0][1] == "frontier"
