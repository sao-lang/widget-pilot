"""M11 TraceCollector（§4.3 / C8）：span 写入 + agent_event 写入与会话重放。

复用 M03 `Tracer` 契约，不另立。2026-11-26 合并收敛：agent_event PG 存储统一为
ADR-008 的 `agent_event_history`（`RedisEventBus.emit` 同表 fail-closed 双写，
PK(session_id, seq) 幂等），删除原 M11 `agent_event_mirror` 镜像表——镜像列是
历史表子集，双轨写入同一事件流属重复存储（禁新旧双轨铁律）。
重放读 `agent_event_history`。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from packages.contracts.types import JsonObject
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import AgentEventHistoryRow, TraceSpan


class TraceCollector:
    """trace_span 写入 + agent_event（统一历史表）写入与只读重放。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN（每次操作开短 Session）。"""
        self._factory = make_session_factory(dsn)

    def ingest_span(
        self,
        span_id: str,
        trace_id: str,
        session_id: str,
        run_id: str,
        seq: int,
        segment: str,
        *,
        parent_span_id: str | None = None,
        phase: str = "",
        start_ts: datetime | None = None,
        attributes: JsonObject | None = None,
    ) -> None:
        """写一个 span；PG 失败抛异常（trace 不丢，fail-closed）。

        【缺口 G1 / M18 + M03】当前 M03 `Deps.tracer` 为 NoOp 且 `run()` 无 span 调用，
        本写入口暂无生产 span 源；OTel collector 在 compose observability profile。
        真实 span 驱动由 M18（链路追踪可视化）接线，见 M11 模型缺口文档 §2 G1。
        """
        row = TraceSpan(
            span_id=span_id,
            parent_span_id=parent_span_id,
            trace_id=trace_id,
            session_id=session_id,
            run_id=run_id,
            seq=seq,
            phase=phase,
            segment=segment,
            start_ts=start_ts or datetime.now(UTC),
            attributes=dict(attributes or {}),
        )
        with session_scope(self._factory) as session:
            session.add(row)

    def mirror_event(
        self,
        seq: int,
        session_id: str,
        run_id: str,
        kind: str,
        payload: JsonObject,
        trace_id: str,
        *,
        phase: str = "",
    ) -> None:
        """写一条 agent_event 到统一历史表（同 session_id+seq 幂等，冲突跳过）。

        与 `RedisEventBus.emit` 的 PG 双写同表同语义（on_conflict_do_nothing）：
        同一 (session_id, seq) 重复到达不报错、不重复落行。
        """
        stmt = (
            pg_insert(AgentEventHistoryRow)
            .values(
                seq=seq,
                session_id=session_id,
                run_id=run_id,
                kind=kind,
                phase=phase,
                payload=dict(payload),
                trace_id=trace_id,
            )
            .on_conflict_do_nothing()
        )
        with session_scope(self._factory) as session:
            session.execute(stmt)

    def replay_session(self, session_id: str, from_seq: int = 0) -> list[JsonObject]:
        """按 seq 升序重放统一历史表事件（I2：任一会话可重建 8 段路径）。"""
        stmt = (
            select(AgentEventHistoryRow)
            .where(
                AgentEventHistoryRow.session_id == session_id,
                AgentEventHistoryRow.seq >= from_seq,
            )
            .order_by(AgentEventHistoryRow.seq)
        )
        with session_scope(self._factory) as session:
            rows = session.scalars(stmt).all()
        result: list[JsonObject] = []
        for r in rows:
            payload = cast(JsonObject, r.payload)  # JSONB 边界收窄（编码规则 3）
            result.append({
                "seq": int(r.seq),
                "kind": r.kind,
                "phase": r.phase,
                "payload": dict(payload),
                "trace_id": r.trace_id,
            })
        return result
