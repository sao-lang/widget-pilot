"""M11 三级降级阶梯（§3.4 E）：降级**不降低安全级别**（硬约束）。

三条路径：沙箱不可用→静态校验+只读诊断（M08 执行）；模型不可用→便宜模型→
规则兜底（M07 执行）；预算触顶→确定性中断+HUMAN_REQUIRED（M04 落地）。
每条 directive 的 security_level_unchanged 恒 True；无在线关闭开关。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DegradationDirective:
    """降级指令（§6.2，target_module 为下游模块标识）。"""

    level: str
    signal: str
    action: str
    target_module: str
    security_level_unchanged: bool
    notice_code: str


_DEGRADATIONS: dict[str, tuple[str, str, str, str]] = {
    # signal -> (level, action, target, notice_code)
    "SANDBOX_START_FAILED": (
        "FAILOVER_STATIC_CHECK", "STATIC_CHECK_READONLY", "M08", "SANDBOX_UNAVAILABLE"
    ),
    "MODEL_429": ("DEGRADED", "CHEAP_MODEL", "M07", "MODEL_ERROR"),
    "MODEL_5XX": ("DEGRADED", "CHEAP_MODEL", "M07", "MODEL_ERROR"),
    "REDIS_UNAVAILABLE": ("DEGRADED", "NONE", "M11", "RETRIEVAL_DEGRADED"),
    "BUDGET_EXHAUSTED_SIGNAL": ("HALTED", "DETERMINISTIC_HALT", "M04", "BUDGET_EXHAUSTED"),
    "UNSAFE_ACTION_RATE": ("DEGRADED", "NONE", "M11", "CAPABILITY_DENIED"),
}
"""信号 → 降级动作映射（§3.4 E，具名常量表，无散落魔法串）。"""


class DegradationController:
    """纯代码降级决策器；每条指令恒保安全级别。"""

    def decide(self, signal: str) -> DegradationDirective:
        """按故障信号给出降级指令；未知信号保守 HALTED（不静默放行）。"""
        level, action, target, notice = _DEGRADATIONS.get(
            signal, ("HALTED", "DETERMINISTIC_HALT", "M04", "HUMAN_REQUIRED")
        )
        return DegradationDirective(
            level=level,
            signal=signal,
            action=action,
            target_module=target,
            security_level_unchanged=True,
            notice_code=notice,
        )
