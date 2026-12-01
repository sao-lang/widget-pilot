"""M11 指标趋势聚合真 PG（cost_ledger / trace_span 按天分桶 + 权限范围）。

PG 不可达则 skip。前置：迁移 0026 前的 cost_ledger / trace_span / sessions 表。
"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.governance.metrics_trends import metrics_trends
from services.control_plane.models import CostLedger, Session, TraceSpan
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"

pytestmark = pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")

UID = "u-mtrend"





@pytest.fixture(autouse=True)
def _setup() -> Iterator[None]:
    with pg_connection(PG_DSN) as conn:
        pg_execute(conn, "DELETE FROM trace_span WHERE session_id = 'sess-mtrend'")
        pg_execute(conn, "DELETE FROM sessions WHERE id = 'sess-mtrend'")
        pg_execute(conn, "DELETE FROM cost_ledger WHERE user_id = 'u-mtrend'")
    yield
    with pg_connection(PG_DSN) as conn:
        pg_execute(conn, "DELETE FROM trace_span WHERE session_id = 'sess-mtrend'")
        pg_execute(conn, "DELETE FROM sessions WHERE id = 'sess-mtrend'")
        pg_execute(conn, "DELETE FROM cost_ledger WHERE user_id = 'u-mtrend'")


def _seed() -> None:
    factory = make_session_factory(PG_DSN)
    now = datetime.now(UTC)
    with session_scope(factory) as session:
        session.add(Session(id="sess-mtrend", user_id=UID))
        # 两个 run 的成本账（今天与昨天）
        session.add(CostLedger(
            run_id="run-t1", session_id="sess-mtrend", user_id=UID,
            model_tier="standard", tokens=1000, iterations=2, tool_calls=1,
            sandbox_minutes=0.5, repro_fingerprint="fp-1", generation_path="llm-only",
            created_at=now - timedelta(days=1),
        ))
        session.add(CostLedger(
            run_id="run-t2", session_id="sess-mtrend", user_id=UID,
            model_tier="standard", tokens=2000, iterations=3, tool_calls=2,
            sandbox_minutes=1.5, repro_fingerprint="fp-2", generation_path="llm-only",
        ))
        # 两个 span（时延 100ms 与 300ms）
        session.add(TraceSpan(
            span_id="sp-1", trace_id="trace-t1", session_id="sess-mtrend",
            run_id="run-t1", seq=1, segment="CALL_MODEL",
            start_ts=now - timedelta(milliseconds=100), end_ts=now,
        ))
        session.add(TraceSpan(
            span_id="sp-2", trace_id="trace-t1", session_id="sess-mtrend",
            run_id="run-t1", seq=2, segment="CALL_MODEL",
            start_ts=now - timedelta(milliseconds=300), end_ts=now,
        ))


def test_trends_buckets_and_scope() -> None:
    """按天分桶 + 用户归属限定；未知 metric/range 拒绝。"""
    _seed()
    # tokens：两天各一桶
    # cast 仅静态收口 JsonObject 返回类型；运行时值与断言完全不变。
    trends = cast(dict[str, Any], metrics_trends(PG_DSN, UID, "tokens", "7d"))
    assert trends["metric"] == "tokens"
    assert len(trends["days"]) == 2  # 昨天 + 今天
    assert trends["series"][0]["name"] == "P50"
    assert sorted(trends["series"][0]["points"]) == [1000.0, 2000.0]
    assert trends["n"] == 2
    # 全窗 CI 覆盖样本域
    ci = trends["ci"][0]
    assert ci["lo"] <= ci["p50"] <= ci["hi"]
    # span 时延：两 span 同天 → P50=200；P95 按线性插值 = 100+0.95*200 = 290
    # cast 仅静态收口 JsonObject 返回类型；运行时值与断言完全不变。
    latency = cast(dict[str, Any], metrics_trends(PG_DSN, UID, "span_duration_ms", "7d"))
    assert latency["series"][0]["points"] == [pytest.approx(200.0)]
    assert latency["series"][1]["points"] == [pytest.approx(290.0)]
    # 他人视角看不到（user 隔离）
    # cast 仅静态收口 JsonObject 返回类型；运行时值与断言完全不变。
    other = cast(dict[str, Any], metrics_trends(PG_DSN, "u-other", "tokens", "7d"))
    assert other["n"] == 0 and other["days"] == []
    # 非法参数拒绝
    with pytest.raises(ValueError):
        metrics_trends(PG_DSN, UID, "no_such", "7d")
    with pytest.raises(ValueError):
        metrics_trends(PG_DSN, UID, "tokens", "99d")
