"""M20 HealthProbe：周期 health_check 汇总（设计 §3.1 HL）。

只探测、只上报，不做任何熔断/路由决策（决策归 M11）；探测结果由装配层推
M11 指标面（当前以日志承载，M11 面板接线登记缺口）。CI/测试用 fake adapter。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from packages.agent_core.model.providers.registry import ProviderRegistryGateway


def probe_all(gateway: ProviderRegistryGateway) -> dict[str, str]:
    """对配置内全部 provider 各做一次轻量探测。

    Args:
        gateway: 已装配的分档网关。

    Returns:
        provider 名 → 健康三值；探测异常在 adapter 内收敛为 UNAVAILABLE，不上抛。
    """
    return gateway.probe_all()


__all__ = ["probe_all"]
