"""成本账的 PostgreSQL 只追加存储（M07 §3.4 D / B7）。

同 ``guard_hit_pg`` 纪律：**PG 连接/写入失败抛异常，绝不降级为非持久化实现**——
成本账是「计量执行」的法定留证（M07 §2.6），丢账即无法出账与复现对账。
幂等：``run_id`` 唯一，``ON CONFLICT DO NOTHING`` 保证重放/重试不重复记账。
SQL 由 SQLAlchemy ORM/方言表达，不依赖具体 DBAPI。
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import CostLedger
from services.orchestrator.cost.ports import CostEntry


class PgCostLedger:
    """成本账 PG 存储：run_id 唯一幂等追加，PG 失败抛异常（fail-closed）。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN（每次写入开短 Session，跨实例天然幂等）。

        Args:
            dsn: PostgreSQL 连接串（兼容任意驱动前缀）。
        """
        self._factory = make_session_factory(dsn)

    def append(self, entry: CostEntry) -> None:
        """追加一条成本账目；同 run_id 已存在则静默跳过（幂等）。

        Raises:
            SQLAlchemyError: 连接或写入失败——成本证据不可丢，不吞异常不降级。
        """
        stmt = (
            pg_insert(CostLedger)
            .values(
                run_id=entry.run_id,
                session_id=entry.session_id,
                user_id=entry.user_id,
                model_tier=entry.model_tier,
                tokens=entry.tokens,
                iterations=entry.iterations,
                tool_calls=entry.tool_calls,
                sandbox_minutes=entry.sandbox_minutes,
                repro_fingerprint=entry.repro_fingerprint,
                generation_path=entry.generation_path,
                created_at=entry.created_at,
            )
            .on_conflict_do_nothing(index_elements=["run_id"])
        )
        with session_scope(self._factory) as session:
            session.execute(stmt)

    def update_sandbox_minutes(self, run_id: str, sandbox_minutes: float) -> None:
        """回灌沙箱真耗时（ADR-013 §3.4）：LLM 物化发生在终态落账之后。

        只更新 sandbox_minutes 一列；run_id 无账行时 rowcount=0 静默跳过。

        Raises:
            SQLAlchemyError: 连接或写入失败——成本证据不可丢，不吞异常不降级。
        """
        stmt = (
            update(CostLedger)
            .where(CostLedger.run_id == run_id)
            .values(sandbox_minutes=sandbox_minutes)
        )
        with session_scope(self._factory) as session:
            session.execute(stmt)

    def entries_for_session(self, session_id: str) -> tuple[CostEntry, ...]:
        """读某会话全部账目（M11 成本分账聚合输入；复用 M07 同一张表）。

        Raises:
            SQLAlchemyError: 连接/查询失败上抛（账本不可丢，不降级空列表）。
        """
        from datetime import UTC, datetime

        with session_scope(self._factory) as session:
            rows = session.scalars(
                select(CostLedger).where(CostLedger.session_id == session_id)
            ).all()
        return tuple(
            CostEntry(
                run_id=r.run_id, session_id=r.session_id, user_id=r.user_id,
                model_tier=r.model_tier, tokens=int(r.tokens),
                iterations=int(r.iterations), tool_calls=int(r.tool_calls),
                sandbox_minutes=float(r.sandbox_minutes),
                repro_fingerprint=r.repro_fingerprint,
                generation_path=r.generation_path,
                created_at=r.created_at
                if isinstance(r.created_at, datetime)
                else datetime.now(UTC),
            )
            for r in rows
        )
