"""M20 示例配置可用性：infra/deploy/model_providers.yaml 通过全量校验（I2 反向证明）。

同时断言 contracts schema 与 Pydantic 模型可加载该文件（双轨一致的落点验证）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from packages.agent_core.model.providers.config import load_config, resolve_tier

_EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "infra" / "deploy" / "model_providers.yaml"
)


def test_example_config_loads_and_resolves_all_tiers() -> None:
    """真实接入配置（硅基流动 2026-11-27）schema/硬规则全过；三档 resolve 各得唯一 model_id（I3）。"""
    cfg = load_config(str(_EXAMPLE))
    assert cfg.model_config_version == "v1.1-model-fallback-2026-12-01"
    expected = {
        "cheap": "Qwen/Qwen3-8B",
        "standard": "Qwen/Qwen3-Coder-30B-A3B-Instruct",
        "frontier": "deepseek-ai/DeepSeek-V4.1-Flash",
    }
    for tier, model_id in expected.items():
        pname, entry = resolve_tier(cfg, tier)
        assert pname == "siliconflow"
        assert entry.tier_mapping
        # 档位首选链必须命中预期模型（fallback_chain[0]）
        # cast 仅静态收窄字面量键类型；运行时查表与断言不变。
        assert cfg.fallback_chain[cast(Any, tier)][0] == model_id
    # ADR-030 演进口径：单供应商 + 档内模型级降级（每档 2-3 候选，无跨供应商）
    assert list(cfg.providers) == ["siliconflow"]
    for chain in cfg.fallback_chain.values():
        assert len(chain) >= 2  # 档内模型级降级面
    # 真实接入已启用 embedding（Qwen3-Embedding-0.6B，dim 1024）
    from packages.agent_core.model.providers.config import active_embedding

    emb = active_embedding(cfg)
    assert emb is not None
    assert emb.model_id == "Qwen/Qwen3-Embedding-0.6B"
    assert emb.dim == 1024
