"""M10 快照/负例/评测运行的真实 PG 持久化（B7：不是只建表）。

复用迁移 0020 的 retrieval_snapshot / negative_example / eval_run 三表；
生产真实写入、读回、幂等；失败 fail-closed，不用内存桩。
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import EvalRun, NegativeExample, RetrievalSnapshot


class PgM10Persistence:
    """语料快照 / 负例回流 / 评测运行的 PG 存储。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN。"""
        self._factory = make_session_factory(dsn)

    def save_snapshot(self, snapshot_id: str, versions: dict[str, str], ref: str) -> None:
        """落一条只读索引快照（内容寻址 id，重复幂等）。"""
        stmt = (
            pg_insert(RetrievalSnapshot)
            .values(id=snapshot_id, versions=dict(versions), candidate_set_hash=snapshot_id, ref=ref)
            .on_conflict_do_nothing(index_elements=["id"])
        )
        with session_scope(self._factory) as session:
            session.execute(stmt)

    def add_negative(
        self, session_id: str, failure_mode: str, reason_code: str, evidence_ref: str
    ) -> str:
        """失败案例回流为负例（I12，进离线回放集 30%）。"""
        neg_id = uuid4().hex
        with session_scope(self._factory) as session:
            session.add(NegativeExample(
                id=neg_id, session_id=session_id, failure_mode=failure_mode,
                reason_code=reason_code, evidence_ref=evidence_ref,
                dataset_kind="offline_replay",
            ))
        return neg_id

    def list_negatives(self, session_id: str) -> list[str]:
        """按会话读回负例 id（验收 I12：失败数 = 负例新增数）。"""
        with session_scope(self._factory) as session:
            rows = session.scalars(
                select(NegativeExample.id).where(NegativeExample.session_id == session_id)
            ).all()
        return list(rows)

    def create_eval_run(self, dataset_kind: str, trigger: str, times: int) -> str:
        """建一次评测运行（QUEUED）。"""
        run_id = uuid4().hex
        with session_scope(self._factory) as session:
            session.add(EvalRun(
                eval_run_id=run_id, dataset_kind=dataset_kind, trigger=trigger,
                times=times, state="QUEUED",
            ))
        return run_id

    def finish_eval_run(self, run_id: str, verdict: str, report_ref: str) -> None:
        """评测完成：落门禁结论与报告引用（幂等状态迁移）。"""
        with session_scope(self._factory) as session:
            row = session.get(EvalRun, run_id)
            if row is None:
                raise ValueError(f"eval run not found: {run_id}")
            row.state = "SCORED"
            row.gate_verdict = verdict
            row.report_ref = report_ref
