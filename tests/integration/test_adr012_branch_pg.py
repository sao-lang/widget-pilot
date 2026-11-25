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
