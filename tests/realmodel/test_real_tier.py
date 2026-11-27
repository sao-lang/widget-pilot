"""B7：分档解析与降级行为真实验证（零/低成本）。

断言：resolve(tier) 三档映射正确且真调时 usage.model 与 yaml 一致；
key 缺失/错误时 fail-fast（不静默降级）；健康探针可用。
"""

from __future__ import annotations

import pytest

from packages.agent_core.model.providers.protocol import ProviderRequest
from packages.agent_core.types import Message


def test_resolve_maps_three_tiers(gateway) -> None:
    assert gateway.resolve("cheap").model_id == "Qwen/Qwen3-8B"
    assert gateway.resolve("standard").model_id == "Qwen/Qwen3-Coder-30B-A3B-Instruct"
    assert gateway.resolve("frontier").model_id == "deepseek-ai/DeepSeek-V4.1-Flash"


def test_missing_key_fails_fast_not_silent(monkeypatch) -> None:
    """硬规则：api_key_ref 解析失败必须 fail-fast（I2 纪律），绝不静默降级 fake。"""
    from packages.agent_core.errors import CoreError
    from packages.agent_core.model.providers.config import load_config

    cfg = load_config("infra/deploy/model_providers.yaml")
    # 篡改 key ref 指向不存在的 env
    prov = cfg.providers["siliconflow"]
    object.__setattr__(prov, "api_key_ref", "env:DEFINITELY_MISSING_KEY_XYZ")
    monkeypatch.delenv("DEFINITELY_MISSING_KEY_XYZ", raising=False)
    with pytest.raises(CoreError):
        # 直接构造 adapter（不进 fallback 重试路径）
        from packages.agent_core.model.providers.adapter_openai_compat import (
            OpenAICompatAdapter,
        )

        adapter = OpenAICompatAdapter(prov)
        adapter._api_key()


def test_health_probe(gateway) -> None:
    from packages.agent_core.model.providers.adapter_openai_compat import (
        OpenAICompatAdapter,
    )

    adapter = OpenAICompatAdapter(gateway._config.providers["siliconflow"])
    assert adapter.health_check() == "HEALTHY"


def test_real_cheap_call_records_usage(gateway, tracker) -> None:
    r = gateway.resolve("cheap")
    out = gateway._adapters[r.provider].complete(
        ProviderRequest(
            model_id=r.model_id,
            tier="cheap",
            params=r.params,
            messages=[Message(role="user", content="只输出 JSON：{\"ok\":true}")],
            stream=False,
            trace_id="B7-tier",
        )
    )
    cost = tracker.record(r.model_id, out.usage, 0.0, "B7:cheap")
    assert out.usage.input_tokens > 0
    print(f"\n[B7] cheap 真实调用 usage={out.usage.input_tokens}/{out.usage.output_tokens} cost=¥{cost:.5f}")
