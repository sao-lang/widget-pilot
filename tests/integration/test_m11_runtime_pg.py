"""M11 B10 回归：治理运行面在真 PG 上真读写（kill switch/告警/终态 span/审计）。

PG 不可达则 skip。验证 M11 不是「只过单测的孤立类」——M11Runtime 方法真落库。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from services.control_plane.governance.pg_stores import PgAlertStore, PgKillSwitchStore
from services.control_plane.governance.runtime import M11Runtime
from services.orchestrator.cost.ports import CostEntry
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"


@pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")
class TestM11Runtime:
    """真 PG 治理运行面。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE kill_switch_state, alert_event, trace_span, audit_event")

    def test_kill_switch_reads_pg_state_shared_across_instances(self) -> None:
        """多 worker 共享：一个实例 set，另一个实例读到（不再是进程内 dict）。"""
        writer = PgKillSwitchStore(PG_DSN)
        reader = M11Runtime(PG_DSN)
        assert reader.check_paused("u-1", "cheap", "date") is False
        writer.set("USER", "u-1", True, "test pause")
        assert reader.check_paused("u-1", "cheap", "date") is True
        assert reader.check_paused("u-2", "cheap", "date") is False

    def test_on_terminal_writes_cost_span_audit_and_alert(self) -> None:
        """终态一次调用真落：span + 审计 + 超阈值告警（成本分账不另造账）。"""
        runtime = M11Runtime(PG_DSN)
        entry = CostEntry(
            run_id="r-1", session_id="s-1", user_id="u-1", model_tier="cheap",
            tokens=5, iterations=1, tool_calls=0, sandbox_minutes=0.0,
            repro_fingerprint="fp", generation_path="llm-only",
            created_at=datetime.now(UTC),
        )
        # 注入超阈值成本（P95 > 默认 10¥）→ 告警必带 traceId+runbook。
        # 新纲量（§5.2-1）：cheap 档 0.75¥/1M tokens，15M tokens ≈ 11.25¥ 超阈。
        high_cost = replace(entry, run_id="r-2", tokens=15_000_000)
        runtime.on_terminal(
            entries=(entry, high_cost), incomplete=False, trace_id="trace-x",
            session_id="s-1", run_id="r-2", phase="COMPLETED",
        )
        alerts = PgAlertStore(PG_DSN).list_for_trace("trace-x")
        assert len(alerts) == 1
        assert alerts[0].metric == "COST_P95"
        assert alerts[0].runbook_ref
        from tests.support.pg import pg_scalar
        with pg_connection(PG_DSN) as conn:
            spans = pg_scalar(conn, "SELECT count(*) FROM trace_span WHERE trace_id=%s", ("trace-x",))
            audits = pg_scalar(conn, "SELECT count(*) FROM audit_event WHERE action='M11_TERMINAL'")
        assert spans == 1 and audits == 1
