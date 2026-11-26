"""M11 真 PG trace 镜像写入与按 seq 重放（FR-7 / I2 / C8）。

PG 不可达则 skip（不冒充通过）。前置：迁移 0020。
"""
from __future__ import annotations

import pytest

from services.control_plane.observability.trace import TraceCollector
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"


@pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")
class TestTraceCollector:
    """真 PG span / agent_event 镜像。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE agent_event_history, trace_span")

    def test_ingest_span_and_replay_events_by_seq(self) -> None:
        collector = TraceCollector(PG_DSN)
        collector.ingest_span("span-1", "trace-1", "s-1", "r-1", 1, "INPUT")
        collector.mirror_event(2, "s-1", "r-1", "routing", {"ok": True}, "trace-1")
        collector.mirror_event(1, "s-1", "r-1", "run", {"start": True}, "trace-1")
        events = collector.replay_session("s-1")
        assert [e["seq"] for e in events] == [1, 2]  # 按 seq 升序重放（I2）
        assert events[1]["kind"] == "routing"

    def test_mirror_is_idempotent_on_same_session_seq(self) -> None:
        """统一历史表后与 ADR-008 同语义：同 (session_id, seq) 冲突跳过不重复落行。"""
        collector = TraceCollector(PG_DSN)
        collector.mirror_event(1, "s-x", "r-x", "run", {}, "t-x")
        collector.mirror_event(1, "s-x", "r-x", "run", {}, "t-x")  # on_conflict_do_nothing 幂等
        events = collector.replay_session("s-x")
        assert len(events) == 1  # 不报错、不重复落行
