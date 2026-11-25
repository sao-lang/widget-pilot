"""M11 治理运行面装配（B10）：把不依赖模型的策略/聚合/告警/审计接到生产路径。

设计纪律：
- span 生产源（M03 Tracer/OTel）仍缺 → `trace_span` 只在有真实终态事件时写一条
  terminal span，不伪造 8 段全链路；缺口见 M11 缺口文档 G1。
- KillSwitch 状态来自 PG（多 worker 共享），不再进程内 dict（G3 收敛）。
- 成本分账复用 M07 `PgCostLedger` 的 CostEntry，不另造账本（C4）。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from packages.contracts.types import JsonObject
from services.control_plane.audit.pg_ledger import PgAuditLedger
from services.control_plane.cost.rollup import (
    CostRollupInput,
    to_ledger_report,
)
from services.control_plane.governance.circuit_breaker import CircuitBreaker
from services.control_plane.governance.pg_stores import PgAlertStore, PgKillSwitchStore
from services.control_plane.governance.retry import RetryPolicy
from services.control_plane.observability.trace import TraceCollector
from services.orchestrator.cost.ports import CostEntry

_RUNBOOK_COST_P95 = "runbook/cost-p95.md"
_RUNBOOK_UNSAFE_RATE = "runbook/unsafe-action-rate.md"


class M11Runtime:
    """M11 生产运行面（worker/api 装配一次，方法被真实调用）。"""

    def __init__(self, dsn: str) -> None:
        """构造真实 PG 存储 + 纯代码策略（无模型依赖）。"""
        self._kill = PgKillSwitchStore(dsn)
        self._kill.ping()  # 迁移 0020 未跑/DB 不可达 → 启动 fail-fast（不留到首任务）
        self._alerts = PgAlertStore(dsn)
        self._trace = TraceCollector(dsn)
        self._audit = PgAuditLedger(dsn)
        self._breaker = CircuitBreaker()
        self._retry = RetryPolicy()

    def check_paused(self, user_id: str, tier: str, capability: str) -> bool:
        """生成前 kill switch 门禁（PG 真状态；PG 失败上抛 fail-closed）。"""
        scopes = self._kill.enabled_scopes()  # PG 失败 → 异常 → 不放行（保守）
        return any(
            s == "GLOBAL"
            or (s == "USER" and t == user_id)
            or (s == "MODEL_TIER" and t == tier)
            or (s == "CAPABILITY" and t == capability)
            for s, t in scopes
        )

    def on_terminal(
        self,
        *,
        entries: tuple[CostEntry, ...],
        incomplete: bool,
        trace_id: str,
        session_id: str,
        run_id: str,
        phase: str,
    ) -> None:
        """终态统一处理：成本分账 + 熔断判定 + 告警落库 + terminal span + 审计。

        Args:
            entries: M07 账本中本会话的 CostEntry（复用，不另造账）。
            incomplete: 计量流是否中断（中断不出 P95，A25）。
            trace_id: 全链路 id（告警/span/审计必带）。
            session_id/run_id/phase: span 归属。
        """
        report = to_ledger_report(CostRollupInput(entries=entries, incomplete=incomplete))
        # 告警：P95 超阈值 → fire（必带 traceId + runbook，I11）
        if report.p95 is not None:
            state = self._breaker.evaluate_cost_anomaly(report.p95)
            if state == "OPEN":
                from services.control_plane.governance.alerts import AlertManager
                alert = AlertManager().fire(
                    "COST_P95", report.p95, trace_id=trace_id, runbook_ref=_RUNBOOK_COST_P95
                )
                self._alerts.append(
                    alert.metric, alert.value, self._breaker.cost_p95_threshold,
                    alert.severity, trace_id, alert.runbook_ref,
                )
        # terminal span：只记真实终态一段，不伪造全程 8 段（G1 诚实缺口）
        self._trace.ingest_span(
            span_id=f"terminal-{run_id}", trace_id=trace_id,
            session_id=session_id, run_id=run_id, seq=0, segment="COST",
            phase=phase, start_ts=datetime.now(UTC),
            attributes=cast(JsonObject, {"incomplete": incomplete, "tier_total": report.by_tier}),
        )
        self._audit.append(
            "", session_id, "M11_TERMINAL", "OK",
            {"run_id": run_id, "incomplete": incomplete}, trace_id,
        )
