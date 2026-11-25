"""M11 CircuitBreaker（§3.4 G）：成本异常 / unsafe-action 超阈值自动隔离，
熔断保留在途会话状态可恢复（pause_all 不写终态、不删 checkpoint，由 M04 执行）。
纯代码状态判定，无 IO。
"""
from __future__ import annotations

_DEFAULT_COST_P95_THRESHOLD = 10.0
_DEFAULT_UNSAFE_RATE_THRESHOLD = 0.05


class CircuitBreaker:
    """熔断器：超阈值 OPEN，否则 CLOSED（HALF_OPEN/ROLLING_BACK 由装配层驱动）。"""

    def __init__(
        self,
        cost_p95_threshold: float = _DEFAULT_COST_P95_THRESHOLD,
        unsafe_rate_threshold: float = _DEFAULT_UNSAFE_RATE_THRESHOLD,
    ) -> None:
        """注入影子期校准阈值（§9.3 Q3，版本化，非原文结论）。"""
        self.cost_p95_threshold = cost_p95_threshold
        self.unsafe_rate_threshold = unsafe_rate_threshold

    def evaluate_cost_anomaly(self, p95: float) -> str:
        """成本 P95 超阈值即 OPEN。"""
        return "OPEN" if p95 > self.cost_p95_threshold else "CLOSED"

    def evaluate_unsafe_action(self, rate: float) -> str:
        """unsafe-action rate 超阈值即 OPEN。"""
        return "OPEN" if rate > self.unsafe_rate_threshold else "CLOSED"
