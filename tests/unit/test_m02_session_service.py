"""M02 会话服务状态机测试：提交门槛 / 失败重试 / 取消终态（ADR-009 v0.3）。"""

from __future__ import annotations

from services.control_plane.sessions.service import SessionService
from tests.support import AuditLedger, InMemorySessionStore


def test_failed_session_allows_retry_submit() -> None:
    """ADR-009 v0.3：FAILED 会话可重试——新 run 重掷，CANCELLED 仍终态。"""
    svc = SessionService(InMemorySessionStore(), audit=AuditLedger())
    sid = svc.create("u1", "做一个时钟", None).id
    svc.fail(sid, "MODEL_ERROR", "evidence/retry/1")
    row = svc.submit_message(sid, "u1", "再试一次做一个时钟", [])
    assert row.state.value == "RUNNING"
    assert row.run_id  # 新 run_id（重掷，旧证据留在审计）


def test_cancelled_session_reenters() -> None:
    """ADR-028 决策1（推翻 ADR-009 v0.3）：CANCELLED 入可重入集合，同会话可续做。"""
    svc = SessionService(InMemorySessionStore(), audit=AuditLedger())
    sid = svc.create("u1", "做一个时钟", None).id
    svc.cancel(sid, "u1")
    old_run = svc.get(sid).run_id
    row = svc.submit_message(sid, "u1", "继续做刚才那个任务", [])
    assert row.state.value == "RUNNING"
    assert row.run_id != old_run  # 新 run_id（取消键按 run_id 隔离不受影响）
