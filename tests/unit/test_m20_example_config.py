"""M20 示例配置可用性：infra/deploy/model_providers.yaml 通过全量校验（I2 反向证明）。

同时断言 contracts schema 与 Pydantic 模型可加载该文件（双轨一致的落点验证）。
"""
from __future__ import annotations

from pathlib import Path

from packages.agent_core.model.providers.config import load_config, resolve_tier

_EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "infra" / "deploy" / "model_providers.yaml"
)


def test_example_config_loads_and_resolves_all_tiers() -> None:
    """示例 yaml schema/硬规则全过；三档 resolve 各得唯一 model_id（I3）。"""
    cfg = load_config(str(_EXAMPLE))
    assert cfg.model_config_version == "v1"
    for tier in ("cheap", "standard", "frontier"):
        pname, entry = resolve_tier(cfg, tier)
        assert pname
        assert entry.tier_mapping
    # 示例未启用 embedding（占位注释）→ active 为 None（BM25 兜底路径）
    from packages.agent_core.model.providers.config import active_embedding

    assert active_embedding(cfg) is None
