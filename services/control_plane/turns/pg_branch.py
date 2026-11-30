"""ADR-012 分支存储 PG 实现（BranchPort 生产唯一实现）。

所有 SQL 走 ORM + session_scope；分叉用 advisory lock 防并发冲突；不改历史
task_turn、不删审计。分支行以 root_task_id 指回根任务，parent_run_id 用
branch_id 独立命名空间（避开 uq_generation_task_parent_index）。端口契约见 branch.py。
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from packages.contracts.enums import SessionState
from services.control_plane.audit.ledger import AuditLedgerPort
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import Session
from services.control_plane.models_tasks import GenerationTask, TaskTurn
from services.control_plane.turns.branch import Branch

_TASK_TO_SESSION_STATE: dict[str, SessionState] = {
    "PENDING": SessionState.DRAFT,
    "QUEUED": SessionState.RUNNING,
    "RUNNING": SessionState.RUNNING,
    "VALIDATING": SessionState.VALIDATING,
    "DONE": SessionState.COMPLETED,  # TaskState.DONE ≠ SessionState（review B5）
    "AWAITING_INPUT": SessionState.AWAITING_INPUT,
    "FAILED": SessionState.FAILED,
    "CANCELLED": SessionState.CANCELLED,
}


def _session_state(task_state: str) -> SessionState:
    """TaskState 词表 → SessionState 词表（两枚举不同名，不能直写 sessions.state）。"""
    mapped = _TASK_TO_SESSION_STATE.get(task_state)
    if mapped is not None:
        return mapped
    try:
        return SessionState(task_state)  # 已是 SessionState 值（如 COMPLETED）直用
    except ValueError:
        return SessionState.DRAFT  # 未知态保守回落（不写非法值破坏状态机）


class PgBranchStore:
    """BranchPort 生产实现（真 PG）。"""

    def __init__(self, dsn: str) -> None:
        self._factory = make_session_factory(dsn)

    def owner(self, task_id: str) -> str:
        """任务所属 user_id（经 generation_task.root_task_id → sessions.user_id）。"""
        with session_scope(self._factory) as session:
            row = session.execute(
                select(Session.user_id)
                .join(GenerationTask, GenerationTask.session_id == Session.id)
                .where(GenerationTask.root_task_id == task_id)
                .limit(1)
            ).first()
        return str(row[0]) if row is not None else ""

    def get_turn(
        self, task_id: str, turn_id: str
    ) -> tuple[str, int, str, str | None, str, str | None, str | None] | None:
        """按真实 turn_id 定位：(id, turn_index, branch, bundle_ref, state, intent, fact_ref)。

        ADR-012 B2：单一锚点=task_turn.id，GET turns 原样返回该 id，edit 端原样传入。
        复审修复：第 7 项 fact_summary_ref 为分叉点事实快照，供新一轮回灌。
        """
        with session_scope(self._factory) as session:
            # main 轮次的 task_id 即根任务；分支轮次的 task_id 也是根任务（append_turn 传 root）
            row = session.scalar(
                select(TaskTurn).where(
                    TaskTurn.id == turn_id,
                    TaskTurn.task_id == task_id,
                )
            )
        if row is None:
            return None
        return (
            str(row.id), int(row.turn_index), str(row.branch_id),
            str(row.result_bundle_ref) if isinstance(row.result_bundle_ref, str) else None,
            str(row.state), str(row.user_intent),
            str(row.fact_summary_ref) if isinstance(row.fact_summary_ref, str) else None,
        )

    def branches(self, task_id: str) -> list[Branch]:
        """任务全部分支（SQL 下推 root_task_id 过滤，避免全表扫描）。"""
        with session_scope(self._factory) as session:
            rows = session.scalars(
                select(GenerationTask).where(GenerationTask.root_task_id == task_id)
            ).all()
        return [self._to_branch(r) for r in rows]

    def get_branch(self, branch_id: str) -> Branch | None:
        with session_scope(self._factory) as session:
            row = session.scalar(
                select(GenerationTask).where(GenerationTask.id == branch_id)
            )
        return self._to_branch(row) if row is not None else None

    def turns_of(self, task_id: str, branch_id: str) -> list[int]:
        with session_scope(self._factory) as session:
            rows = session.scalars(
                select(TaskTurn.turn_index).where(
                    TaskTurn.task_id == task_id, TaskTurn.branch_id == branch_id
                )
            ).all()
        return [int(r) for r in rows]

    def bundle_ref_of(self, branch_id: str) -> str | None:
        with session_scope(self._factory) as session:
            row = session.scalar(
                select(GenerationTask.current_bundle_ref).where(
                    GenerationTask.id == branch_id
                )
            )
        return str(row) if isinstance(row, str) else None

    def create_branch(
        self, task_id: str, forked_from: int, bundle_ref: str | None, state: str,
        *, intent: str = "",
    ) -> Branch:
        """新建分支（advisory lock + 独立 parent_run_id 命名空间避唯一冲突）。"""
        with session_scope(self._factory) as session:
            session.execute(select(func.pg_advisory_xact_lock(func.hashtext(task_id))))
            parent = session.scalar(
                select(GenerationTask).where(GenerationTask.id == task_id)
            )
            if parent is None:
                raise ValueError(f"generation task not found: {task_id}")
            branch_id = f"b-{uuid.uuid4().hex[:12]}"
            session.execute(
                pg_insert(GenerationTask).values(
                    id=branch_id,
                    session_id=parent.session_id,
                    parent_run_id=branch_id,  # 独立命名空间：不撞 uq(parent_run_id,task_index)
                    run_id=f"branch-run-{branch_id}",  # 独立唯一 run_id
                    original_description=parent.original_description,
                    description=intent or parent.description,
                    task_index=0,
                    task_total=parent.task_total,
                    grid=parent.grid,
                    attachment_ids=parent.attachment_ids,
                    state=state,
                    current_bundle_ref=bundle_ref,
                    active_branch_id=branch_id,
                    branch_head_turn=0,
                    root_task_id=task_id,
                )
            )
        return Branch(
            branch_id=branch_id, task_id=task_id, head_turn=0, state=state,
            current_bundle_ref=bundle_ref, forked_from=forked_from, active=False,
        )

    def append_turn(
        self, task_id: str, branch_id: str, intent: str,
        *, parent_turn_id: str | None = None, bundle_ref: str | None = None,
        fact_summary_ref: str | None = None,
    ) -> int:
        """在分支内追加新一轮（branch_id 即分支 generation_task 行 id）。"""
        with session_scope(self._factory) as session:
            session.execute(select(func.pg_advisory_xact_lock(func.hashtext(branch_id))))
            row = session.scalar(
                select(GenerationTask.branch_head_turn).where(
                    GenerationTask.id == branch_id
                )
            )
            if row is None:
                raise ValueError(f"branch not found: {branch_id}")
            index = int(row) + 1
            # id 派生走 packages.contracts.ids 单一事实源（此前与本模块双处内联、
            # 靠注释同步的隐性契约已收口；与 dispatcher 执行轮共用同一派生）。
            from packages.contracts.ids import derive_turn_id

            turn_id = derive_turn_id(task_id, index, branch_id)
            session.execute(
                pg_insert(TaskTurn).values(
                    id=turn_id, task_id=task_id, turn_index=index,
                    parent_run_id=f"branch-run-{branch_id}", branch_id=branch_id,
                    user_intent=intent, state="RUNNING",
                    parent_turn_id=parent_turn_id,
                    result_bundle_ref=bundle_ref,
                    fact_summary_ref=fact_summary_ref,
                )
            )
            session.execute(
                update(GenerationTask)
                .where(GenerationTask.id == branch_id)
                .values(branch_head_turn=index, state="RUNNING", description=intent)
            )
        return index

    def activate(self, task_id: str, branch_id: str) -> tuple[str, str | None]:
        """切活动分支：任务指针 + 会话 state/bundle_ref 都恢复到分支 head。"""
        with session_scope(self._factory) as session:
            session.execute(select(func.pg_advisory_xact_lock(func.hashtext(task_id))))
            parent = session.scalar(
                select(GenerationTask).where(GenerationTask.id == task_id)
            )
            branch = session.scalar(
                select(GenerationTask).where(GenerationTask.id == branch_id)
            )
            if parent is None or branch is None:
                raise ValueError(f"task/branch not found: {task_id}/{branch_id}")
            if (branch.root_task_id or branch.id) != task_id:
                raise ValueError("branch does not belong to task")  # S3 跨任务归属
            session.execute(
                update(GenerationTask)
                .where(GenerationTask.id == task_id)
                .values(
                    active_branch_id=branch_id,
                    branch_head_turn=branch.branch_head_turn,
                    state=branch.state,
                    current_bundle_ref=branch.current_bundle_ref,
                )
            )
            # S4：恢复会话级指针（sessions.bundle_ref / state），切分支可见
            session.execute(
                update(Session)
                .where(Session.id == parent.session_id)
                .values(
                    bundle_ref=branch.current_bundle_ref,
                    state=_session_state(str(branch.state)).value,  # B5：TaskState→SessionState
                )
            )
        return (str(branch.state), branch.current_bundle_ref)

    @staticmethod
    def _to_branch(row: GenerationTask) -> Branch:
        return Branch(
            branch_id=str(row.id),
            task_id=str(row.root_task_id or row.id),  # S1：分支指向根任务
            head_turn=int(row.branch_head_turn),
            state=str(row.state),
            current_bundle_ref=row.current_bundle_ref,
            forked_from=(
                int(row.turn) if isinstance(getattr(row, "turn", None), int) and row.turn else None
            ),
            active=(row.active_branch_id == row.id),
        )


class PgBranchAudit:
    """BranchAuditPort 生产实现：写真实 AuditLedgerPort（hash 链 + advisory lock）。"""

    def __init__(self, ledger: AuditLedgerPort) -> None:
        self._ledger = ledger

    def record(self, action: str, user_id: str, task_id: str, detail: str = "",
               trace_id: str = "") -> None:
        self._ledger.append(
            user_id=user_id,
            session_id=task_id,
            action=action,
            decision="OK",
            payload={"task_id": task_id, "detail": detail},
            # C3（contract f76a7264-breakpoint-fixes）：优先真实 trace_id；
            # 未传时回落 task_id 兼容既有调用（trace 维度失真已在 fork 路径修复）。
            trace_id=trace_id or task_id,
        )
