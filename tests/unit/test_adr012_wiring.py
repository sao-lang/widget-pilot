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
    """迁移 0021 可被导入且 revision 链正确（非行为测试；行为闭环见真 PG 集成用例）。

    复审修复：原纯字符串包含断言无法证明迁移可执行。此处改为 import 模块校验
    revision 符号为真、模块可加载；真实 upgrade→downgrade→upgrade 行为由
    tests/integration/test_adr012_branch_pg.py::test_migration_downgrade_roundtrip 覆盖。
    """
    import importlib.util
    from pathlib import Path

    mig = Path("services/control_plane/migrations/versions/0021_turn_branch.py")
    assert mig.exists()
    spec = importlib.util.spec_from_file_location("_m0021", mig)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "0021_turn_branch"
    assert mod.down_revision == "0020_agent_event_history"
    assert callable(mod.upgrade) and callable(mod.downgrade)
