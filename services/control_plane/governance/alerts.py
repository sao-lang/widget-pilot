"""M11 AlertManager（§3.4 H / §9.4）：每个告警必带 traceId + runbook 条目，
缺一即拒绝触发（I11）。纯代码，无 IO；告警落盘/推送由装配层注入 sink。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AlertEvent:
    """告警事件（§6.2）。"""

    metric: str
    value: float
    trace_id: str
    runbook_ref: str
    severity: str = "WARN"
    state: str = "FIRING"


class AlertManager:
    """告警触发器：结构校验 fail-closed，带 traceId + runbook。"""

    def fire(
        self, metric: str, value: float, *, trace_id: str, runbook_ref: str
    ) -> AlertEvent:
        """触发一条告警；trace_id/runbook_ref 任一为空即 ValueError（I11）。"""
        if not trace_id or not runbook_ref:
            raise ValueError("alert requires trace_id and runbook_ref (I11)")
        severity = "CRITICAL" if value > 0 else "WARN"
        return AlertEvent(
            metric=metric,
            value=value,
            trace_id=trace_id,
            runbook_ref=runbook_ref,
            severity=severity,
        )
