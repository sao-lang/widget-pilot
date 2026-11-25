"""M11 KillSwitch（§3.4 F）：全局/按用户/按档位/按能力类型粒度，**只停新生成**，
不影响已有卡片预览（affects_existing_cards 恒 False）。纯代码策略，无 IO。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SwitchConfig:
    """一条开关配置（§6.2 KillSwitchConfig）。"""

    scope: str
    target: str
    enabled: bool
    reason: str


class KillSwitch:
    """粒度化开关（进程内策略状态；生产持久化由 PG 装配层注入，见缺口文档）。"""

    def __init__(self) -> None:
        self._switches: dict[tuple[str, str], SwitchConfig] = {}
        self.affects_existing_cards = False

    def set_switch(self, scope: str, target: str, enabled: bool, reason: str) -> SwitchConfig:
        """设置一条开关（同 scope+target 幂等覆盖）。"""
        config = SwitchConfig(scope, target, enabled, reason)
        self._switches[(scope, target)] = config
        return config

    def is_generation_paused(self, user_id: str, tier: str, capability: str) -> bool:
        """判定某生成请求是否被暂停（全局 > 用户 > 档位 > 能力，任一命中即停）。"""
        if self._switches.get(("GLOBAL", "") , SwitchConfig("", "", False, "")).enabled:
            return True
        for key in (("USER", user_id), ("MODEL_TIER", tier), ("CAPABILITY", capability)):
            config = self._switches.get(key)
            if config is not None and config.enabled:
                return True
        return False
