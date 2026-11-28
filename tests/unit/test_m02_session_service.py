"""M02 会话服务状态机测试：提交门槛 / 失败重试 / 取消终态（ADR-009 v0.3）。"""

from __future__ import annotations

import pytest

from packages.agent_core.errors import CoreError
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


def test_cancelled_session_stays_terminal() -> None:
    """CANCELLED 保持终态：用户主动放弃语义不可静默复活（重试=开新会话）。"""
    svc = SessionService(InMemorySessionStore(), audit=AuditLedger())
    sid = svc.create("u1", "做一个时钟", None).id
    svc.cancel(sid, "u1")
    with pytest.raises((CoreError, Exception)) as exc_info:
        svc.submit_message(sid, "u1", "换一个", [])
    assert "DRAFT/COMPLETED/FAILED" in str(exc_info.value)
