"""T2 状态机改造测试（ADR-028 目标6/红线4）：CANCELLED 重入 + run_id 竞态守卫 + AWAITING 新意图优先。

回归锁定（验收标准第 3 条）：旧 run 迟到回写不覆盖新任务会话状态。
"""

from __future__ import annotations

from typing import cast

from packages.agent_core.types import State, Terminal, TerminalKind
from packages.contracts.enums import SessionState
from services.control_plane.audit.ledger import AuditActions
from services.control_plane.sessions.service import (
    ConflictError,
    SessionService,
)
from tests.support import AuditLedger as FakeAuditLedger
from tests.support import InMemorySessionStore as FakeSessionStore


def _svc_with_state(state: SessionState) -> tuple[SessionService, str]:
    """造一个指定状态的会话（经状态机合法路径迁移）。"""
    store = FakeSessionStore()
    svc = SessionService(store, FakeAuditLedger())
    row = svc.create("u1", "无限对话", None)
    if state is not SessionState.DRAFT:
        svc.submit_message(row.id, "u1", "做一个 2x2 时钟", [])
    if state in (SessionState.COMPLETED, SessionState.FAILED, SessionState.CANCELLED):
        # 直置终态（等价于 run() 回写后的会话态）
        row2 = svc.get(row.id)
        row2.state = state
        row2.run_id = row2.run_id  # run_id 不变
        store.update(row2, SessionState.RUNNING)
    if state is SessionState.AWAITING_INPUT:
        svc.mark_awaiting_input(row.id, "u1", "SPEC_MISSING", None)
    return svc, row.id


def test_submit_message_accepts_cancelled() -> None:
    """CANCELLED 会话可重入（ADR-028 决策1）：新 run_id，不再 400。"""
    svc, sid = _svc_with_state(SessionState.CANCELLED)
    old_run = svc.get(sid).run_id
    row = svc.submit_message(sid, "u1", "继续做刚才那个任务", [])
    assert row.state is SessionState.RUNNING
    assert row.run_id != old_run


def test_submit_message_accepts_awaiting_new_intent_wins() -> None:
    """AWAITING_INPUT 收到明确新消息：取消澄清重新路由（ADR-028 决策7）。"""
    svc, sid = _svc_with_state(SessionState.AWAITING_INPUT)
    row = svc.submit_message(sid, "u1", "重新做一个天气卡片", [])
    assert row.state is SessionState.RUNNING
    assert row.run_id  # 新 run


def test_submit_message_still_rejects_running() -> None:
    """RUNNING 仍拒（运行中改需求走 submit_revision，语义不混淆）。"""
    svc, sid = _svc_with_state(SessionState.RUNNING)
    try:
        svc.submit_message(sid, "u1", "再改一下", [])
    except ConflictError:
        pass
    else:
        raise AssertionError("RUNNING 应仍走 ConflictError（用 submit_revision）")


class _SessionStub:
    """write_back 竞态测试用会话替身：记录状态调用，可配 run_id/state。"""

    def __init__(self, run_id: str, state: SessionState) -> None:
        self.run_id = run_id
        self.state = state
        self.fail_args: tuple | None = None
        self.complete_args: tuple | None = None
        self.audits: list[dict] = []
        self.audit = self  # SessionService.audit 接口：.append(...) 直达本替身

    def get(self, session_id: str) -> _SessionStub:
        return self

    def append(self, **kwargs: object) -> None:  # audit port 形状
        self.audits.append(kwargs)

    def fail(self, session_id: str, reason: str, evidence: str) -> None:
        self.fail_args = (session_id, reason, evidence)

    def complete(self, session_id: str, bundle_ref: str) -> None:
        self.complete_args = (session_id, bundle_ref)


def _failed_state(run_id: str) -> State:
    """构造 run_id 归属的 FAILED 终态。"""
    st = State.initial("s1", run_id, "做一个 2x2 时钟", None)
    return st.bump(
        terminal=Terminal(
            kind=TerminalKind.FAILED,
            reason_code="MODEL_ERROR",
            evidence_ref="evidence/s1/r1",
            finished_at="2026-11-30T00:00:00Z",
        )
    )


def test_write_back_stale_run_does_not_overwrite() -> None:
    """竞态守卫（验收第 3 条）：旧 run 迟到回写只写审计，不覆盖新 run 的状态。"""
    from services.orchestrator.dispatch.write_back import WriteBack

    sessions = _SessionStub(run_id="run-new", state=SessionState.RUNNING)
    wb = WriteBack(
        # cast 仅静态满足 SessionService 端口，运行时仍是同一个测试替身。
        deps=None, sessions=cast(SessionService, sessions), fact_summary_store=None,
        task_store=None, task_turn_store=None,
        llm_artifact_sink=None, artifact_verifier=None,
    )
    wb.write_back("s1", "u1", _failed_state("run-old"))

    assert sessions.fail_args is None, "旧 run 迟到回写不得把新任务覆盖成 FAILED"
    assert sessions.complete_args is None
    stale = [a for a in sessions.audits if a.get("decision") == "STALE_WRITE_BACK_SKIPPED"]
    assert stale, "迟到回写必须留审计证据"


def test_write_back_same_run_failed_still_lands() -> None:
    """run_id 一致的正常失败回写不受守卫影响（守卫不误伤）。"""
    from services.orchestrator.dispatch.write_back import WriteBack

    sessions = _SessionStub(run_id="run-same", state=SessionState.RUNNING)
    wb = WriteBack(
        # cast 仅静态满足 SessionService 端口，运行时仍是同一个测试替身。
        deps=None, sessions=cast(SessionService, sessions), fact_summary_store=None,
        task_store=None, task_turn_store=None,
        llm_artifact_sink=None, artifact_verifier=None,
    )
    wb.write_back("s1", "u1", _failed_state("run-same"))

    assert sessions.fail_args is not None, "同 run 的失败回写应正常落地"
    assert sessions.fail_args[1] == "MODEL_ERROR"


def test_audit_action_constant_declared() -> None:
    """STALE_WRITE_BACK_SKIPPED 进 AuditActions（语义字符串具名纪律）。"""
    assert AuditActions.STALE_WRITE_BACK_SKIPPED == "stale_write_back_skipped"
