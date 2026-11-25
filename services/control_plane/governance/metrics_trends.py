"""M11 指标趋势聚合：cost_ledger / trace_span → 按天分桶时序（§9.4 SLO 面）。

M17 MetricChart 的数据源（GET /api/metrics/trends）；权限 curator/admin
（governance 同款）。纯只读聚合；分桶按 UTC 日，窗口 7d/30d。

pyright 放宽说明：聚合 SQL 走 text() 只读查询（跨表日期桶，ORM 表达式繁琐），
结果逐列判型收窄，单一不确定结构收口在 _bucket_row()。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import text

from packages.contracts.types import JsonObject
from services.control_plane.db import make_session_factory, session_scope

_METRIC_SQL = {
    # 成本四维（cost_ledger 每 run 一行）
    "tokens": "SELECT tokens::float8 AS v, created_at FROM cost_ledger WHERE user_id = :uid AND created_at >= :since",
    "iterations": "SELECT iterations::float8 AS v, created_at FROM cost_ledger WHERE user_id = :uid AND created_at >= :since",
    "tool_calls": "SELECT tool_calls::float8 AS v, created_at FROM cost_ledger WHERE user_id = :uid AND created_at >= :since",
    "sandbox_minutes": "SELECT sandbox_minutes::float8 AS v, created_at FROM cost_ledger WHERE user_id = :uid AND created_at >= :since",
    # span 时延（trace_span 每 span 一行；ms）
    "span_duration_ms": (
        "SELECT (EXTRACT(EPOCH FROM (end_ts - start_ts)) * 1000)::float8 AS v, start_ts AS created_at "
        "FROM trace_span WHERE session_id IN (SELECT id::text FROM sessions WHERE user_id = :uid) "
        "AND end_ts IS NOT NULL AND start_ts >= :since"
    ),
}

_RANGES = {"7d": 7, "30d": 30}


def _percentile(sorted_values: list[float], q: float) -> float:
    """线性插值分位数（n=0 → 0.0）。"""
    if not sorted_values:
        return 0.0
    idx = q * (len(sorted_values) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = idx - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def metrics_trends(dsn: str, user_id: str, metric: str, range_key: str = "7d") -> JsonObject:
    """按天分桶趋势序列（主口径 P50；附 p95/mean 与样本数）。

    Raises:
        ValueError: 未知 metric / range（INPUT_INVALID 语义，router 映射 400）。
    """
    sql = _METRIC_SQL.get(metric)
    if sql is None:
        raise ValueError(f"unknown metric: {metric}")
    days = _RANGES.get(range_key)
    if days is None:
        raise ValueError(f"unknown range: {range_key}")
    since = datetime.now(UTC) - timedelta(days=days)
    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        rows = session.execute(
            text(sql), {"uid": user_id, "since": since}
        ).mappings().all()
    buckets: dict[str, list[float]] = {}
    for row in rows:
        created = row.get("created_at")
        value = row.get("v")
        if created is None or value is None:
            continue
        day = cast("datetime", created).astimezone(UTC).strftime("%m-%d")
        buckets.setdefault(day, []).append(float(value))
    ordered_days = sorted(buckets)
    points_p50 = [_percentile(sorted(buckets[d]), 0.5) for d in ordered_days]
    points_p95 = [_percentile(sorted(buckets[d]), 0.95) for d in ordered_days]
    points_mean = [
        sum(buckets[d]) / len(buckets[d]) if buckets[d] else 0.0 for d in ordered_days
    ]
    samples = [v for d in ordered_days for v in buckets[d]]
    return cast(JsonObject, {
        "metric": metric,
        "range": range_key,
        "days": ordered_days,
        "series": [
            {"name": "P50", "points": points_p50},
            {"name": "P95", "points": points_p95},
            {"name": "均值", "points": points_mean},
        ],
        "samples": [round(v, 3) for v in samples[:500]],  # 分布散点（截断防大载荷）
        "ci": [{
            "p50": _percentile(sorted(samples), 0.5),
            "lo": _percentile(sorted(samples), 0.05),
            "hi": _percentile(sorted(samples), 0.95),
        }],
        "n": len(samples),
    })


__all__ = ["metrics_trends"]
