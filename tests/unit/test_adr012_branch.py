"""ADR-012 分支领域测试：分叉 / 快照恢复 / 幂等 / 切分支 / 越权 / 审计。

桩在 tests/support/adr012.py；生产代码只有真实 PG 实现 + Protocol。
"""
from __future__ import annotations

import pytest

from services.control_plane.turns.branch import BranchPort, BranchService
from tests.support.adr012 import FakeBranchAudit, FakeBranchPort


def _svc(store: FakeBranchPort) -> BranchService:
    return BranchService(store, audit=FakeBranchAudit())


def test_e01_fork_keeps_old_branch():
    """E01：编辑第 2 轮 → 新分支 head=1，旧分支 3 轮完整保留。"""
    store = FakeBranchPort(turns=[(1, "原始描述一"), (2, "原始描述二"), (3, "原始描述三")])
    svc = _svc(store)
    result = svc.fork("t1", turn_id="turn-2", description="改成日历", user_id="u1")
    assert result.branch_id != "main"
    assert result.new_turn_index == 1
    assert len(store.branches("t1")) == 2
    assert len(store.turns_of("t1", "main")) == 3  # 旧分支不动


def test_e01_fork_snapshots_bundle_and_state():
    """分叉点快照：bundle_ref/state 恢复到该 turn。"""
    store = FakeBranchPort(turns=[(1, "one"), (2, "two")])
    store.set_turn_head(2, bundle_ref="bundle-at-2", state="COMPLETED")
    svc = _svc(store)
    result = svc.fork("t1", turn_id="turn-2", description="edit", user_id="u1")
    br = store.get_branch(result.branch_id)
    assert br is not None
    assert br.forked_from == 2
    assert br.state == "RUNNING"  # 新一轮进行中
    assert store.bundle_ref_of(result.branch_id) == "bundle-at-2"


def test_e04_idempotent_fork():
    """E04：同 turn+description 短窗重复 → 同一 branchId，不产第二条分支。"""
    store = FakeBranchPort(turns=[(1, "one")])
    svc = _svc(store)
    r1 = svc.fork("t1", turn_id="turn-1", description="same", user_id="u1")
    r2 = svc.fork("t1", turn_id="turn-1", description="same", user_id="u1")
    assert r1.branch_id == r2.branch_id
    assert len(store.branches("t1")) == 2  # main + 一条


def test_e03_activate_restores_state():
    """E03：切回旧分支 activate → state/bundle_ref 恢复，不调模型。"""
    store = FakeBranchPort(turns=[(1, "one"), (2, "two")])
    store.set_turn_head(1, bundle_ref="bundle-at-1", state="COMPLETED")
    svc = _svc(store)
    svc.fork("t1", turn_id="turn-2", description="edit", user_id="u1")
    # 复审修复：原 `assert result.model_calls == 0` 是恒真断言（默认 0 且无人改），
    # 不构成「不调模型」证据。改为快照 activate 前的分支/轮次，之后断言完全未变。
    branches_before = sorted(b.branch_id for b in store.branches("t1"))
    main_turns_before = list(store.turns_of("t1", "main"))
    # 现在 active = 新分支；切回 main
    result = svc.activate("t1", "main", user_id="u1")
    assert result.active_branch_id == "main"
    assert result.state == "COMPLETED"
    assert result.current_bundle_ref == "bundle-at-1"
    assert sorted(b.branch_id for b in store.branches("t1")) == branches_before, \
        "activate 是纯指针切换，不得新建/删除分支"
    assert store.turns_of("t1", "main") == main_turns_before, \
        "activate 不得产生新轮次或改动轮次序列"


def test_e06_cross_user_403():
    """E06：跨用户编辑他人 turn → ForbiddenError，不建分支。"""
    store = FakeBranchPort(turns=[(1, "one")], owner_id="owner")
    svc = _svc(store)
    with pytest.raises(PermissionError):
        svc.fork("t1", turn_id="turn-1", description="steal", user_id="attacker")
    assert len(store.branches("t1")) == 1


def test_e05_guard_rejection_audited():
    """E05：护栏拒绝 → 不建分支，TURN_EDIT_REJECT 审计留证。"""
    store = FakeBranchPort(turns=[(1, "one")])
    audit = FakeBranchAudit()
    svc = BranchService(store, audit=audit)
    with pytest.raises(ValueError):
        svc.fork("t1", turn_id="turn-1", description="bad input", user_id="u1", allowed=False)
    assert len(store.branches("t1")) == 1
    assert any(a["action"] == "TURN_EDIT_REJECT" for a in audit.entries)


def test_fork_and_activate_audited():
    """分叉与切分支都留审计（TURN_EDIT_FORK / BRANCH_ACTIVATE）。"""
    store = FakeBranchPort(turns=[(1, "one")])
    audit = FakeBranchAudit()
    svc = BranchService(store, audit=audit)
    r = svc.fork("t1", turn_id="turn-1", description="edit", user_id="u1")
    svc.activate("t1", r.branch_id, user_id="u1")
    actions = [a["action"] for a in audit.entries]
    assert "TURN_EDIT_FORK" in actions
    assert "BRANCH_ACTIVATE" in actions


def test_branch_port_is_protocol():
    assert isinstance(FakeBranchPort(), BranchPort)
