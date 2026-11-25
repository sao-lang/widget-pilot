"""ADR-008 历史事件 PG 实现（§7A.3）：agent_event_history 表 + fail-closed 写入。

生产唯一实现。所有 SQL 经 SQLAlchemy ORM，
DSN 归一化走 services.control_plane.db.sync_dsn（不重复实现）。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from packages.agent_core.types import JsonObject
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import AgentEventHistoryRow
from services.control_plane.sessions.history import (
    AgentEventHistory,
)


class PgEventHistoryStore:
    """历史事件 PG 存储（AgentEventHistoryPort 生产实现）。"""

    def __init__(self, dsn: str) -> None:
        self._factory = make_session_factory(dsn)

    def append(self, row: AgentEventHistory) -> None:
        """INSERT ... ON CONFLICT (session_id, seq) DO NOTHING；失败上抛（fail-closed）。"""
        values: JsonObject = {
            "seq": row.seq,
            "session_id": row.session_id,
            "run_id": row.run_id,
            "kind": row.kind,
            "phase": row.phase,
            "payload": row.payload,
            "trace_id": row.trace_id,
            "created_at": row.created_at,
            "task_id": row.task_id,
            "turn": row.turn,
            "branch_id": row.branch_id,
        }
        with session_scope(self._factory) as session:
            stmt = pg_insert(AgentEventHistoryRow).values(values).on_conflict_do_nothing()
            session.execute(stmt)

    def query(
        self,
        session_id: str,
        before_seq: int | None,
        limit: int,
        kind: str | None = None,
    ) -> list[AgentEventHistory]:
        """按 seq DESC 查询至多 limit 条（before_seq 省略取最新）。"""
        with session_scope(self._factory) as session:
            stmt = select(AgentEventHistoryRow).where(
                AgentEventHistoryRow.session_id == session_id
            )
            if before_seq is not None:
                stmt = stmt.where(AgentEventHistoryRow.seq < before_seq)
            if kind is not None:
                stmt = stmt.where(AgentEventHistoryRow.kind == kind)
            stmt = stmt.order_by(AgentEventHistoryRow.seq.desc()).limit(limit)
            rows = list(session.scalars(stmt))
        return [
            AgentEventHistory(
                seq=r.seq, session_id=r.session_id, run_id=r.run_id, kind=r.kind,
                phase=r.phase, payload=r.payload, trace_id=r.trace_id,
                created_at=r.created_at.isoformat() if r.created_at else "",
                task_id=r.task_id, turn=r.turn, branch_id=r.branch_id,
            )
            for r in rows
        ]
