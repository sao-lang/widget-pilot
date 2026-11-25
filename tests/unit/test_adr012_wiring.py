"""ADR-012 接线测试：GET turns 补 id / 3 端点挂载 / 迁移结构。

真装配用 FastAPI TestClient + tests/support 桩（无生产内存实现）。
"""
from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import cast

from fastapi import routing
from fastapi.testclient import TestClient

from services.control_plane.api.server import create_app
from services.control_plane.turns.branch import BranchService
from services.orchestrator.tasks.ports import TaskTurnStorePort
from tests.support import (
    AuditLedger,
    InMemorySessionStore,
    InMemoryUserStore,
    SSEWindow,
)
from tests.support.adr012 import FakeBranchAudit, FakeBranchPort

_SECRET = "test-secret-not-production-32bytes-minimum"


def _app(turns: Sequence[object] | None = None, branch_service: BranchService | None = None):
    class _TurnStore:
        def list_by_task(self, task_id: str):
            return turns or []

    return create_app(
        InMemoryUserStore(),
        InMemorySessionStore(),
        _SECRET,
        event_source=SSEWindow(window_n=500),
        attachment_service=None,
        audit=AuditLedger(),
        task_enqueuer=lambda t: "r1",
        task_turn_store=cast(TaskTurnStorePort, _TurnStore()),
        branch_service=branch_service,
    )


def _token() -> str:
    client = TestClient(_app())
    reg = client.post("/api/auth/register", json={
        "email": "wiring@example.com", "password": "pass-phrase",
    })
    assert reg.status_code == 200
    return reg.json()["data"]["access_token"]


def test_get_turns_returns_id_anchor():
    """B8：GET /tasks/{id}/turns 响应含 id（edit 端点锚点）。"""
    turns = [SimpleNamespace(
        turn_index=1, run_id="r1", user_intent="d", result_bundle_ref="b",
        fact_summary_ref=None, state="DONE", id="turn-1",
    )]
    client = TestClient(_app(turns=turns))
    reg = client.post("/api/auth/register", json={
        "email": "id-anchor@example.com", "password": "pass-phrase",
    })
    assert reg.status_code == 200
    hdr = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}
    resp = client.get("/api/tasks/t1/turns", headers=hdr)
    assert resp.status_code == 200
    assert resp.json()["data"]["turns"][0]["id"] == "turn-1"


def test_branch_endpoints_mounted():
    """ADR-012 三端点挂载：GET branches / POST activate / POST edit。"""
    app = _app(branch_service=BranchService(FakeBranchPort(), FakeBranchAudit()))
    paths = {
        (cast(routing.APIRoute, r).path, tuple(sorted(cast(routing.APIRoute, r).methods or ())))
        for r in app.routes
        if isinstance(r, routing.APIRoute)
    }
    assert ("/api/tasks/{task_id}/branches", ("GET",)) in paths
    assert ("/api/tasks/{task_id}/branches/{branch_id}/activate", ("POST",)) in paths
    assert ("/api/sessions/{session_id}/turns/{turn_id}/edit", ("POST",)) in paths


def test_migration_0021_structure():
    """迁移 0021 存在：branch 列 + 唯一约束变更 + 存量回填（静态结构核对）。"""
    from pathlib import Path

    mig = Path("services/control_plane/migrations/versions/0021_turn_branch.py")
    assert mig.exists()
    text = mig.read_text(encoding="utf-8")
    assert 'revision = "0021_turn_branch"' in text
    assert 'down_revision = "0020_agent_event_history"' in text
    assert "active_branch_id" in text and "branch_id" in text and "parent_turn_id" in text
    assert "uq_task_turn_task_turn" in text  # 旧约束删除
