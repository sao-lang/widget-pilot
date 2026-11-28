"""M10 语料 PostgreSQL 存储（§6.1）：真实持久化，失败 fail-closed（不降级内存）。

硬过滤 SQL 先于任何语义召回（I6）；撤回即时生效（revoked_at 提交即排除，I3）；
入库幂等键 (bundle_id, spec_hash)；审计由调用方经 AuditLedgerPort 写（不在存储层）。

purity-exempt-file: SQLAlchemy Core 存储适配器；revoke 的 actor/reason 是 §4.3 契约参数（审计在服务层写），结果泛型形参是数据库驱动类型（同 sessions/pg_stores 惯例），均非测试桩。
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from packages.agent_core.types import Candidate
from services.control_plane.audit.pg_ledger import PgAuditLedger
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import CorpusItem

_CANDIDATES_HARD_LIMIT = 200
"""candidates() 硬上限（§4.1 P0）：按质量分降序截断，防语料增长全表加载。"""
from services.retriever.domain import (
    CorpusDraft,
    IngestionDecision,
    RetrievalQuery,
)


def _corpus_id(bundle_id: str, spec_hash: str) -> str:
    """语料 id（内容寻址：bundle + spec_hash 的 sha256）。"""
    return hashlib.sha256(f"{bundle_id}|{spec_hash}".encode()).hexdigest()


def _dedup_key(spec_hash: str, code_hash: str, grid: str, widget_type: str) -> str:
    """D-1 去重四元组键（§3.4 B）：换 bundle_id 的重复灌水也会被唯一约束拦住。"""
    return hashlib.sha256(
        f"{spec_hash}|{code_hash}|{grid}|{widget_type}".encode()
    ).hexdigest()


class PgCorpusStore:
    """语料 PG 存储：入库幂等、撤回即时、硬过滤 SQL 先行。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN（每次操作开短 Session，跨实例幂等）。"""
        self._factory = make_session_factory(dsn)

    def upsert(self, draft: CorpusDraft, decision: IngestionDecision) -> str:
        """写入一条 ACTIVE 语料；同 (bundle_id, spec_hash) 幂等返回既有 id。"""
        corpus_id = _corpus_id(draft.bundle_id, draft.spec_hash)
        row_hash = hashlib.sha256(
            f"{draft.spec_hash}|{draft.code_hash}|{draft.source_ref}".encode()
        ).hexdigest()
        stmt = (
            pg_insert(CorpusItem)
            .values(
                corpus_id=corpus_id,
                bundle_id=draft.bundle_id,
                owner_user_id=draft.bundle_id,  # 归属脱敏锚（bundle 指向用户，不存 PII）
                spec_hash=draft.spec_hash,
                code_hash=draft.code_hash,
                # D-1 去重门：存储层内部按四元组算键，不信任上游 duplicate 布尔（B3）。
                dedup_key=_dedup_key(draft.spec_hash, draft.code_hash, draft.grid, draft.widget_type),
                capability=list(draft.capability),
                grid=draft.grid,
                widget_type=draft.widget_type,
                recipe_version=draft.retrieval_snapshot,
                quality_score=decision.kind == "ALLOW",
                state="ACTIVE" if decision.allowed else "REJECTED",
                layer="sample",
                spec_ref=draft.spec_ref,
                source_ref=draft.source_ref,
                summary_ref=draft.summary_ref,
                retrieval_snapshot=draft.retrieval_snapshot,
                toxicity_check={},
                hash=row_hash,
            )
            .on_conflict_do_nothing(index_elements=["dedup_key"])
        )
        dedup = _dedup_key(draft.spec_hash, draft.code_hash, draft.grid, draft.widget_type)
        with session_scope(self._factory) as session:
            session.execute(stmt)
            # M6：去重键冲突时 INSERT 被跳过，必须回读真实存在的 corpus_id，
            # 不能返回按本请求 bundle_id 算出的幽灵 id（会写进审计且指向不存在的行）。
            real_id = session.scalar(
                select(CorpusItem.corpus_id).where(CorpusItem.dedup_key == dedup)
            )
        return str(real_id) if real_id is not None else corpus_id

    def revoke(self, corpus_ids: list[str]) -> int:
        """批量撤回（幂等：已 REVOKED 的不重复计数）。"""
        if not corpus_ids:
            return 0
        stmt = (
            update(CorpusItem)
            .where(
                CorpusItem.corpus_id.in_(corpus_ids), CorpusItem.revoked_at.is_(None)
            )
            .values(revoked_at=datetime.now(UTC), state="REVOKED")
        )
        with session_scope(self._factory) as session:
            # Core UPDATE 的 rowcount 是数据库原始命中数（幂等判定依据）；
            # Session.execute 静态返回 Result，收窄为 CursorResult（同 sessions/pg_stores 惯例）。
            result = cast(
                CursorResult[
                    object
                ],  # purity-exempt: SQLAlchemy Core update 结果泛型形参，非领域对象类型（同 sessions/pg_stores 惯例）
                session.execute(stmt),
            )
            return int(result.rowcount or 0)

    def revoke_by_bundle(self, bundle_id: str) -> int:
        """按 bundle_id 撤回（M09 删除事件接线点，D-1 删除即失效）。"""
        stmt = (
            update(CorpusItem)
            .where(CorpusItem.bundle_id == bundle_id, CorpusItem.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC), state="REVOKED")
        )
        with session_scope(self._factory) as session:
            result = cast(
                CursorResult[
                    object
                ],  # purity-exempt: SQLAlchemy Core update 结果泛型形参，非领域对象类型（同 sessions/pg_stores 惯例）
                session.execute(stmt),
            )
            return int(result.rowcount or 0)

    def revoke_by_bundle_with_audit(
        self,
        bundle_id: str,
        actor: str,
        reason: str,
        audit: PgAuditLedger,
    ) -> int:
        """M5：撤回 + 审计在**同一事务**提交；崩溃不留「已撤回无留证」半截态。

        复用 `PgAuditLedger.append_in_session` 的 hash 链算法（不另造链）。
        """
        stmt = (
            update(CorpusItem)
            .where(CorpusItem.bundle_id == bundle_id, CorpusItem.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC), state="REVOKED")
        )
        with session_scope(self._factory) as session:
            result = cast(
                CursorResult[object],  # purity-exempt: Core update 结果泛型形参
                session.execute(stmt),
            )
            count = int(result.rowcount or 0)
            audit.append_in_session(
                session, actor, "", "CORPUS_REVOKE", "ALLOW",
                {"bundle_id": bundle_id, "affected": count, "reason": reason}, "",
            )
            return count

    def candidates(self, query: RetrievalQuery) -> list[Candidate]:
        """SQL 硬过滤（grid/widget_type/capability⊆/state/未撤回），先于语义召回。

        capability 维度（R7/§3.4 C）：请求声明的能力必须全部被语料能力覆盖
        （capability ⊆ 语料 capability），否则该语料不可注入；空请求能力恒通过。
        """
        stmt = select(CorpusItem).where(
            CorpusItem.state == "ACTIVE",
            CorpusItem.revoked_at.is_(None),
        )
        # 空维度 = 不过滤该维（M07 槽3 只传 query/top_k，无 grid/widget_type）。
        if query.grid:
            stmt = stmt.where(CorpusItem.grid == query.grid)
        if query.widget_type:
            stmt = stmt.where(CorpusItem.widget_type == query.widget_type)
        for cap in query.capability:
            stmt = stmt.where(CorpusItem.capability.contains([cap]))
        # 硬上限（§4.1 P0）：硬过滤是召回前的粗筛，下游融合链只取 top-k；
        # 无 LIMIT 会随语料增长全表加载，属成本缺陷。
        stmt = stmt.order_by(CorpusItem.quality_score.desc()).limit(
            _CANDIDATES_HARD_LIMIT
        )
        with session_scope(self._factory) as session:
            rows = session.scalars(stmt).all()
        return [
            Candidate(
                doc_id=row.corpus_id,
                text=row.summary_ref,  # 只取引用，不整段回喂历史代码（§1.6）
                score=float(row.quality_score),
                source="bm25",
            )
            for row in rows
        ]
