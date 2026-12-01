"""P1 成本报表聚合真 PG（cost_ledger 多维聚合 + CALL_MODEL 供应商口径 + 用户隔离）。

PG 不可达则 skip。前置：cost_ledger / trace_span / sessions 表（迁移 0011+0022）。
"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.governance.cost_report import cost_report
from services.control_plane.models import CostLedger, Session, TraceSpan
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"

pytestmark = pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")

UID = "u-costrep"


@pytest.fixture(autouse=True)
def _setup() -> Iterator[None]:
    with pg_connection(PG_DSN) as conn:
        pg_execute(conn, "DELETE FROM trace_span WHERE session_id = 'sess-costrep'")
        pg_execute(conn, "DELETE FROM sessions WHERE id = 'sess-costrep'")
        pg_execute(conn, "DELETE FROM cost_ledger WHERE user_id = 'u-costrep'")
    yield
    with pg_connection(PG_DSN) as conn:
        pg_execute(conn, "DELETE FROM trace_span WHERE session_id = 'sess-costrep'")
        pg_execute(conn, "DELETE FROM sessions WHERE id = 'sess-costrep'")
        pg_execute(conn, "DELETE FROM cost_ledger WHERE user_id = 'u-costrep'")


def _seed() -> None:
    factory = make_session_factory(PG_DSN)
    now = datetime.now(UTC)
    with session_scope(factory) as session:
        session.add(Session(id="sess-costrep", user_id=UID, title="成本报表测试会话"))
        # 三 run：两档位两路径，跨两天
        session.add(CostLedger(
            run_id="run-c1", session_id="sess-costrep", user_id=UID,
            model_tier="standard", tokens=1000, iterations=2, tool_calls=1,
            sandbox_minutes=0.5, repro_fingerprint="fp-1", generation_path="llm-only",
            created_at=now - timedelta(days=1),
        ))
        session.add(CostLedger(
            run_id="run-c2", session_id="sess-costrep", user_id=UID,
            model_tier="cheap", tokens=2000, iterations=3, tool_calls=2,
            sandbox_minutes=1.5, repro_fingerprint="fp-2", generation_path="llm-prepared",
        ))
        session.add(CostLedger(
            run_id="run-c3", session_id="sess-costrep", user_id=UID,
            model_tier="standard", tokens=500, iterations=1, tool_calls=0,
            sandbox_minutes=0.0, repro_fingerprint="fp-3", generation_path="llm-only",
        ))
        # CALL_MODEL span：两家供应商（含空 provider 归"未知"）
        session.add(TraceSpan(
            span_id="sp-c1", trace_id="trace-c1", session_id="sess-costrep",
            run_id="run-c1", seq=1, segment="CALL_MODEL",
            start_ts=now - timedelta(milliseconds=200), end_ts=now,
            attributes={"provider": "siliconflow", "tokens": 800, "latency_ms": 120},
        ))
        session.add(TraceSpan(
            span_id="sp-c2", trace_id="trace-c1", session_id="sess-costrep",
            run_id="run-c1", seq=2, segment="CALL_MODEL",
            start_ts=now - timedelta(milliseconds=400), end_ts=now,
            attributes={"provider": "siliconflow", "tokens": 400, "latency_ms": 280},
        ))
        session.add(TraceSpan(
            span_id="sp-c3", trace_id="trace-c1", session_id="sess-costrep",
            run_id="run-c2", seq=3, segment="CALL_MODEL",
            start_ts=now, end_ts=now,
            attributes={"provider": "", "tokens": 150, "latency_ms": "bad"},
        ))


def _rows(value: object) -> list[dict[str, object]]:
    """JsonObject 列表收窄（pyright：JsonValue 索引断言型收窄，零 any 转义）。"""
    assert isinstance(value, list)
    return [r for r in value if isinstance(r, dict)]


def test_cost_report_aggregation_and_scope() -> None:
    """多维聚合 + 用户隔离 + 非法 range 拒绝。"""
    _seed()
    report = cost_report(PG_DSN, UID, "7d")
    # 汇总：三 run 合计
    assert report["summary"] == {
        "runs": 3, "tokens": 3500, "iterations": 6,
        "tool_calls": 3, "sandbox_minutes": 2.0,
    }
    # 按天：昨天 1000 / 今天 2500
    daily = _rows(report["daily"])
    assert [d["day"] for d in daily] == sorted(str(d["day"]) for d in daily)
    assert {d["tokens"] for d in daily} == {1000.0, 2500.0}
    # 档位：standard 1500 / cheap 2000（tokens 降序）
    tiers = {str(r["key"]): r["tokens"] for r in _rows(report["by_tier"])}
    assert tiers == {"standard": 1500.0, "cheap": 2000.0}
    # 生成路径
    paths = {str(r["key"]): r["runs"] for r in _rows(report["by_path"])}
    assert paths == {"llm-only": 2, "llm-prepared": 1}
    # 供应商：siliconflow 2 次 1200 tokens 均时延 200ms；空串归"未知"且坏 latency 防御为 0
    providers = {str(r["provider"]): r for r in _rows(report["by_provider"])}
    assert providers["siliconflow"]["calls"] == 2
    assert providers["siliconflow"]["tokens"] == 1200.0
    assert providers["siliconflow"]["avg_latency_ms"] == pytest.approx(200.0)
    assert providers["未知"]["calls"] == 1
    assert providers["未知"]["tokens"] == 150.0
    assert providers["未知"]["avg_latency_ms"] == 0.0
    # 会话 top：标题取 sessions.title，一行合计 3500
    tops = _rows(report["top_sessions"])
    assert len(tops) == 1 and tops[0]["title"] == "成本报表测试会话"
    assert tops[0]["tokens"] == 3500.0 and tops[0]["runs"] == 3
    # 他人视角看不到（user 隔离）
    other = cost_report(PG_DSN, "u-other", "7d")
    other_summary = other["summary"]
    assert isinstance(other_summary, dict) and other_summary["runs"] == 0
    assert other["by_provider"] == []
    # 非法 range 拒绝
    with pytest.raises(ValueError):
        cost_report(PG_DSN, UID, "99d")
