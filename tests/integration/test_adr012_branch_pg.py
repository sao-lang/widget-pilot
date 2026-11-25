"""ADR-012 分支真 PG 集成测试（review B1/S6：Fake 躲过的唯一约束/归属问题在此暴露）。

需要真 PG（迁移 0021 已应用）；容器未起时 skip（环境守卫，不假绿）。
"""
from __future__ import annotations

import os
import uuid

import pytest

from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import Session, User
from services.control_plane.models_tasks import GenerationTask
from services.control_plane.turns.branch import BranchService
from services.control_plane.turns.pg_branch import PgBranchStore
from services.orchestrator.tasks.pg_stores import PgTaskTurnStore, TaskTurnData
from tests.support.adr012 import FakeBranchAudit

DSN = os.getenv("DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not DSN, reason="DATABASE_URL 未设置（真 PG 集成守卫）")


def _seed_task(dsn: str) -> tuple[str, str, str]:
    """建 user/session/generation_task + 一条 main turn，返回 (user, session, task)。"""
    suffix = uuid.uuid4().hex[:8]
    user_id, session_id, task_id = f"u-{suffix}", f"s-{suffix}", f"t-{suffix}"
    factory = make_session_factory(dsn)
    with session_scope(factory) as s:
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        s.add(User(id=user_id, email=f"{user_id}@e.com", password_hash="x",
                   role="user", created_at=now))
        s.add(Session(id=session_id, user_id=user_id, state="COMPLETED", title="t",
                      grid="2x2", grid_source="default", clarify_count=0,
                      clarification_answer="", original_description="d", last_seq=0,
                      checkpoint_rev=0, run_id="", reason_code="", evidence_ref="",
                      bundle_ref="bundle-main", created_at=now, updated_at=now))
        s.add(GenerationTask(
            id=task_id, session_id=session_id, parent_run_id=f"r-{suffix}",
            run_id=f"run-{suffix}", original_description="d", description="d",
            task_index=0, task_total=1, state="COMPLETED", current_bundle_ref="bundle-main",
            root_task_id=task_id, active_branch_id="main", branch_head_turn=1,
        ))
    store = PgTaskTurnStore(dsn)
    turn_id = f"turn-{suffix}"
    store.append(TaskTurnData(
        id=turn_id, task_id=task_id, turn_index=1, parent_run_id=f"r-{suffix}",
        run_id=f"run-{suffix}", user_intent="原始", result_bundle_ref="bundle-main",
        state="DONE", branch_id="main",
    ))
    return user_id, session_id, task_id


def test_b1_create_branch_no_unique_violation():
    """review B1：create_branch 不再撞 uq_generation_task_parent_index。"""
    dsn = DSN.replace("+asyncpg", "+pg8000")
    _user_id, _session_id, task_id = _seed_task(dsn)
    store = PgBranchStore(dsn)
    br = store.create_branch(task_id, forked_from=1, bundle_ref="bundle-main", state="COMPLETED")
    assert br.branch_id.startswith("b-")
    assert br.task_id == task_id


def test_branch_list_and_activate_restores_session():
    """S1/S4：分支列表可见新分支，activate 恢复会话 bundle_ref/state。"""
    dsn = DSN.replace("+asyncpg", "+pg8000")
    user_id, session_id, task_id = _seed_task(dsn)
    store = PgBranchStore(dsn)
    service = BranchService(store, FakeBranchAudit())
    turn = store.get_turn(task_id, f"turn-{task_id[2:]}")  # seed 的 turn_id
    assert turn is not None
    result = service.fork(task_id, turn_id=turn[0], description="改成日历", user_id=user_id)
    branches = service.list_branches(task_id, user_id=user_id)
    assert any(b.branch_id == result.branch_id for b in branches)

    # review B5/R2 + B6：断言必须在 fork 之后、显式 activate 之前（否则被覆盖成假绿）。
    # fork 追加新一轮后会话必须停在合法 RUNNING，且 worker complete() 可成功（无死信重投）。
    from packages.contracts.enums import SessionState
    from services.control_plane.sessions.service import SessionService
    from tests.support import AuditLedger

    factory = make_session_factory(dsn)
    with session_scope(factory) as s:
        row = s.get(Session, session_id)
        assert row is not None
        assert row.bundle_ref == "bundle-main"
        assert SessionState(row.state) is SessionState.RUNNING  # 非非法 DONE/COMPLETED

    # 端到端状态机：fork 后 worker complete 路径必须可用（真 PG PgSessionStore）
    from services.control_plane.sessions.pg_stores import PgSessionStore

    real_sessions = SessionService(PgSessionStore(dsn), audit=AuditLedger())
    real_sessions.complete(session_id, "bundle-new")  # 非 RUNNING 会抛 ConflictError
    assert real_sessions.get(session_id).state is SessionState.COMPLETED

    service.activate(task_id, result.branch_id, user_id=user_id)


def test_cross_task_activate_rejected():
    """S3：不能把属于别的 task 的分支挂到当前 task。"""
    dsn = DSN.replace("+asyncpg", "+pg8000")
    _u1, _s1, t1 = _seed_task(dsn)
    _u2, _s2, t2 = _seed_task(dsn)
    store = PgBranchStore(dsn)
    br = store.create_branch(t2, forked_from=1, bundle_ref=None, state="COMPLETED")
    with pytest.raises(ValueError, match="does not belong"):
        store.activate(t1, br.branch_id)


def test_fork_keeps_main_branch_turns_isolated():
    """复审修复：fork 新增分支后，main 分支的轮次与 root head 不得被污染。"""
    from sqlalchemy import select

    from services.control_plane.models_tasks import TaskTurn

    dsn = DSN.replace("+asyncpg", "+pg8000")
    user_id, _session_id, task_id = _seed_task(dsn)
    store = PgBranchStore(dsn)
    turn = store.get_turn(task_id, f"turn-{task_id[2:]}")
    assert turn is not None

    with session_scope(make_session_factory(dsn)) as s:
        main_ids_before = set(
            s.scalars(
                select(TaskTurn.id).where(
                    TaskTurn.task_id == task_id, TaskTurn.branch_id == "main"
                )
            ).all()
        )
        root = s.get(GenerationTask, task_id)
        assert root is not None
        head_before = root.last_turn_index

    service = BranchService(store, FakeBranchAudit())
    result = service.fork(task_id, turn_id=turn[0], description="分支编辑", user_id=user_id)

    with session_scope(make_session_factory(dsn)) as s:
        main_ids_after = set(
            s.scalars(
                select(TaskTurn.id).where(
                    TaskTurn.task_id == task_id, TaskTurn.branch_id == "main"
                )
            ).all()
        )
        root = s.get(GenerationTask, task_id)
        assert root is not None
    # main 分支轮次不变；新分支轮独立落库
    assert main_ids_after == main_ids_before, "fork 不得改动 main 分支轮次"
    assert root.last_turn_index == head_before, "fork 不得推进 root task 的 last_turn_index"
    branch_turns = store.turns_of(task_id, result.branch_id)
    assert branch_turns == [1], f"新分支应只有一轮，实际 {branch_turns}"


def test_downgrade_merge_removes_cross_branch_duplicates():
    """复审修复：downgrade 的归并 SQL 清除多分支重复 turn_index，使旧唯一约束可重建。"""
    from sqlalchemy import text

    dsn = DSN.replace("+asyncpg", "+pg8000")
    _user_id, _session_id, task_id = _seed_task(dsn)
    store = PgBranchStore(dsn)
    br = store.create_branch(task_id, forked_from=1, bundle_ref=None, state="COMPLETED")
    # 造同 (task_id, turn_index=1) 跨分支重复行——原 downgrade 会在建旧约束时违反
    store.append_turn(task_id, br.branch_id, "分支轮")
    with session_scope(make_session_factory(dsn)) as s:
        before = s.execute(
            text("SELECT count(*) FROM task_turn WHERE task_id=:t AND turn_index=1"),
            {"t": task_id},
        ).scalar_one()
    assert before == 2, f"应存在跨分支重复 turn_index，实际 {before}"

    # 执行与迁移 downgrade 相同的归并语义
    with session_scope(make_session_factory(dsn)) as s:
        s.execute(text("DELETE FROM task_turn WHERE branch_id IS DISTINCT FROM 'main'"))
        s.execute(text(
            "DELETE FROM generation_task "
            "WHERE root_task_id IS NOT NULL AND root_task_id <> id"
        ))
        after = s.execute(
            text("SELECT count(*) FROM task_turn WHERE task_id=:t AND turn_index=1"),
            {"t": task_id},
        ).scalar_one()
    assert after == 1, f"归并后同 turn_index 应无重复，实际 {after}"
    # 验证旧唯一约束可在此数据上重建（真 PG 执行 DDL）
    with session_scope(make_session_factory(dsn)) as s:
        s.execute(text(
            "ALTER TABLE task_turn ADD CONSTRAINT uq_test_downgrade "
            "UNIQUE (task_id, turn_index)"
        ))
        s.execute(text("ALTER TABLE task_turn DROP CONSTRAINT uq_test_downgrade"))
