"""M11 治理 REST 路由测试（B10）：JWT 鉴权 + curator 写权限 + 审计留证。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.accounts.stores import UserRow
from services.control_plane.governance.api import register_governance_routes


class _Audit:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str]] = []

    def append(self, user_id: str, session_id: str, action: str, decision: str,
               payload: dict[str, object], trace_id: str) -> None:
        self.rows.append((action, user_id))


class _Kill:
    def __init__(self) -> None:
        self.state: dict[tuple[str, str], bool] = {}

    def enabled_scopes(self) -> tuple[tuple[str, str], ...]:
        return tuple(k for k, v in self.state.items() if v)

    def set(self, scope: str, target: str, enabled: bool, reason: str) -> None:
        self.state[(scope, target)] = enabled


class _Alerts:
    def list_for_trace(self, trace_id: str) -> tuple[object, ...]:
        return ()


def _client(role: str) -> tuple[TestClient, _Kill, _Audit]:
    app = FastAPI()
    kill, audit = _Kill(), _Audit()

    from fastapi import Header

    def current_user(authorization: str | None = Header(default=None)) -> UserRow:
        # 简单模拟：Bearer <id>:<role>；真实 JWT 校验委托 server.current_user
        raw = (authorization or "").removeprefix("Bearer ") or "u0:user"
        rid, _, rrole = raw.partition(":")
        return UserRow(id=rid, email=f"{rid}@x.com", password_hash="x", role=rrole or "user")  # type: ignore[arg-type]

    register_governance_routes(app, kill, _Alerts(), audit, current_user)  # type: ignore[arg-type]
    return TestClient(app), kill, audit


def test_set_switch_by_curator_writes_audit() -> None:
    client, kill, audit = _client("curator")
    resp = client.put(
        "/api/governance/kill-switch",
        json={"scope": "USER", "target": "u-9", "enabled": True, "reason": "test"},
        headers={"Authorization": "Bearer curator1:curator"},
    )
    assert resp.status_code == 200
    assert kill.state[("USER", "u-9")] is True
    assert any(a == "KILL_SWITCH_SET" for a, _ in audit.rows)


def test_set_switch_forbidden_for_normal_user() -> None:
    client, kill, _ = _client("user")
    resp = client.put(
        "/api/governance/kill-switch",
        json={"scope": "GLOBAL", "target": "", "enabled": True, "reason": "x"},
        headers={"Authorization": "Bearer u1:user"},
    )
    assert resp.status_code == 403
    assert kill.state == {}


def test_list_switches_leaves_audit() -> None:
    client, _, audit = _client("user")
    # 无 token 的 401 由 server.current_user（真实 JWT 闭包）保证，此处只验路由+审计
    resp = client.get(
        "/api/governance/kill-switch",
        headers={"Authorization": "Bearer u1:user"},
    )
    assert resp.status_code == 200
    assert any(a == "LIST_KILL_SWITCH" for a, _ in audit.rows)
