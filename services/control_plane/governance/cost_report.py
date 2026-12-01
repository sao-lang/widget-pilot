"""P1 成本报表聚合：cost_ledger + trace_span(CALL_MODEL) → 多维成本视图。

GET /api/metrics/cost-report 数据源（2026-12-01 成本可视化收口，呼应市场要求
#8"模型调用成本统计"）。权限 curator/admin（治理面同款，与 metrics_trends 一致）。
纯只读聚合；窗口 7d/30d。

维度口径：
- 账面四维（cost_ledger，每 run 一行）：tokens / iterations / tool_calls /
  sandbox_minutes，按天、按 model_tier、按 generation_path、按会话（top 10）；
- 供应商面（trace_span segment=CALL_MODEL，attributes 内 provider/tokens/
  latency_ms，2026-11-29 可观测收口写入）：按 provider 聚合调用次数 / tokens /
  平均时延——cost_ledger 只有档位没有供应商，供应商口径只能来自 span。

pyright 放宽说明：聚合 SQL 走 text() 只读查询（跨表分组，ORM 表达式繁琐），
结果逐列判型收窄，单一不确定结构收口在 _row_* 辅助函数。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import text

from packages.contracts.types import JsonObject
from services.control_plane.db import make_session_factory, session_scope

_RANGES = {"7d": 7, "30d": 30}

# 供应商/用量属性是 JSONB 文本取值后强转，空串/非数字防御为 0（不发明数据）。
_PROVIDER_SQL = """
SELECT COALESCE(NULLIF(attributes->>'provider', ''), '未知') AS provider,
       COUNT(*) AS calls,
       SUM(CASE WHEN attributes->>'tokens' ~ '^[0-9]+$'
                THEN (attributes->>'tokens')::bigint ELSE 0 END)::float8 AS tokens,
       AVG(CASE WHEN attributes->>'latency_ms' ~ '^[0-9]+(\\.[0-9]+)?$'
                THEN (attributes->>'latency_ms')::float8 ELSE 0 END)::float8 AS avg_latency_ms
FROM trace_span
WHERE session_id IN (SELECT id::text FROM sessions WHERE user_id = :uid)
  AND segment = 'CALL_MODEL' AND start_ts >= :since
GROUP BY provider ORDER BY tokens DESC
"""


def _row_int(row: Any, key: str) -> int:
    """聚合行列收窄为 int（None → 0）。"""
    value = row.get(key)
    return int(value) if value is not None else 0


def _row_float(row: Any, key: str) -> float:
    """聚合行列收窄为 float（None → 0.0）。"""
    value = row.get(key)
    return float(value) if value is not None else 0.0


def _row_str(row: Any, key: str) -> str:
    """聚合行列收窄为 str（None → 空串）。"""
    value = row.get(key)
    return str(value) if value is not None else ""


def cost_report(dsn: str, user_id: str, range_key: str = "7d") -> JsonObject:
    """多维成本报表（只读）。

    Raises:
        ValueError: 未知 range（INPUT_INVALID 语义，router 映射 400）。
    """
    days = _RANGES.get(range_key)
    if days is None:
        raise ValueError(f"unknown range: {range_key}")
    since = datetime.now(UTC) - timedelta(days=days)
    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        summary_row = session.execute(text(
            "SELECT COUNT(*) AS runs, COALESCE(SUM(tokens), 0) AS tokens,"
            " COALESCE(SUM(iterations), 0) AS iterations,"
            " COALESCE(SUM(tool_calls), 0) AS tool_calls,"
            " COALESCE(SUM(sandbox_minutes), 0) AS sandbox_minutes"
            " FROM cost_ledger WHERE user_id = :uid AND created_at >= :since"
        ), {"uid": user_id, "since": since}).mappings().one()
        daily_rows = session.execute(text(
            "SELECT to_char(created_at AT TIME ZONE 'UTC', 'MM-DD') AS day,"
            " SUM(tokens)::float8 AS tokens, COUNT(*) AS runs"
            " FROM cost_ledger WHERE user_id = :uid AND created_at >= :since"
            " GROUP BY day ORDER BY day"
        ), {"uid": user_id, "since": since}).mappings().all()
        tier_rows = session.execute(text(
            "SELECT model_tier AS key, COUNT(*) AS runs,"
            " COALESCE(SUM(tokens), 0)::float8 AS tokens,"
            " COALESCE(SUM(iterations), 0) AS iterations,"
            " COALESCE(SUM(tool_calls), 0) AS tool_calls,"
            " COALESCE(SUM(sandbox_minutes), 0)::float8 AS sandbox_minutes"
            " FROM cost_ledger WHERE user_id = :uid AND created_at >= :since"
            " GROUP BY model_tier ORDER BY tokens DESC"
        ), {"uid": user_id, "since": since}).mappings().all()
        path_rows = session.execute(text(
            "SELECT generation_path AS key, COUNT(*) AS runs,"
            " COALESCE(SUM(tokens), 0)::float8 AS tokens,"
            " COALESCE(SUM(iterations), 0) AS iterations,"
            " COALESCE(SUM(tool_calls), 0) AS tool_calls,"
            " COALESCE(SUM(sandbox_minutes), 0)::float8 AS sandbox_minutes"
            " FROM cost_ledger WHERE user_id = :uid AND created_at >= :since"
            " GROUP BY generation_path ORDER BY tokens DESC"
        ), {"uid": user_id, "since": since}).mappings().all()
        session_rows = session.execute(text(
            "SELECT l.session_id AS session_id,"
            " COALESCE(NULLIF(s.title, ''), l.session_id) AS title,"
            " COUNT(*) AS runs, SUM(l.tokens)::float8 AS tokens,"
            " MAX(l.created_at) AS last_at"
            " FROM cost_ledger l LEFT JOIN sessions s ON s.id = l.session_id"
            " WHERE l.user_id = :uid AND l.created_at >= :since"
            " GROUP BY l.session_id, s.title ORDER BY tokens DESC LIMIT 10"
        ), {"uid": user_id, "since": since}).mappings().all()
        provider_rows = session.execute(
            text(_PROVIDER_SQL), {"uid": user_id, "since": since}
        ).mappings().all()

    def _dim_rows(rows: Any) -> list[JsonObject]:
        return [{
            "key": _row_str(r, "key"), "runs": _row_int(r, "runs"),
            "tokens": _row_float(r, "tokens"), "iterations": _row_int(r, "iterations"),
            "tool_calls": _row_int(r, "tool_calls"),
            "sandbox_minutes": _row_float(r, "sandbox_minutes"),
        } for r in rows]

    return cast(JsonObject, {
        "range": range_key,
        "summary": {
            "runs": _row_int(summary_row, "runs"),
            "tokens": _row_int(summary_row, "tokens"),
            "iterations": _row_int(summary_row, "iterations"),
            "tool_calls": _row_int(summary_row, "tool_calls"),
            "sandbox_minutes": _row_float(summary_row, "sandbox_minutes"),
        },
        "daily": [{
            "day": _row_str(r, "day"), "tokens": _row_float(r, "tokens"),
            "runs": _row_int(r, "runs"),
        } for r in daily_rows],
        "by_tier": _dim_rows(tier_rows),
        "by_path": _dim_rows(path_rows),
        "by_provider": [{
            "provider": _row_str(r, "provider"), "calls": _row_int(r, "calls"),
            "tokens": _row_float(r, "tokens"),
            "avg_latency_ms": round(_row_float(r, "avg_latency_ms"), 1),
        } for r in provider_rows],
        "top_sessions": [{
            "session_id": _row_str(r, "session_id"),
            "title": _row_str(r, "title"),
            "runs": _row_int(r, "runs"), "tokens": _row_float(r, "tokens"),
            "last_at": (
                cast("datetime", r.get("last_at")).astimezone(UTC).isoformat()
                if r.get("last_at") is not None else None
            ),
        } for r in session_rows],
    })


__all__ = ["cost_report"]
