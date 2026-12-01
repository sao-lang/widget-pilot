"""M11 治理 REST（B10）：kill switch 查询/设置 + 告警列表，挂 control-plane。

管理员权限按 M02 Q2 定稿复用 `curator` 角色扩展；user_id 从 JWT 取，不信任前端。
告警/开关只暴露结构化数据面，不提供在线关闭安全门禁的接口（D-2 硬约束）。

purity-exempt-file: FastAPI 路由的 user/authorization 参数是 JWT 鉴权依赖的声明载体——
即使函数体不直接读取，Depends(current_user)/Header 的存在即强制鉴权（缺参数则路由裸奔），
属框架契约而非未用参数；同 server.py 既有路由惯例。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict

from packages.contracts.types import ApiEnvelope, JsonValue
from services.control_plane.accounts.stores import UserRow
from services.control_plane.audit.pg_ledger import PgAuditLedger
from services.control_plane.governance.pg_stores import PgAlertStore, PgKillSwitchStore

_AUTH_SCHEME = "Bearer"


class SwitchReq(BaseModel):
    """kill switch 设置请求（§6.2 KillSwitchConfig）。"""

    model_config = ConfigDict(extra="forbid")
    scope: str
    target: str = ""
    enabled: bool
    reason: str


@dataclass(frozen=True, slots=True)
class GovernanceStores:
    """M11 治理数据面端口对（生产由 create_prod_app 注入真实 PG）。"""

    kill: PgKillSwitchStore
    alerts: PgAlertStore
    audit: PgAuditLedger


def _audit_governance_read(audit: PgAuditLedger, user: UserRow, action: str) -> None:
    """治理数据面读留证（查询者 actor 与动作），复用 M04 hash 链审计。"""
    audit.append(
        getattr(user, "id", ""), "", action, "OK", {"actor": getattr(user, "id", "")}, ""
    )


def _envelope(data: JsonValue) -> ApiEnvelope:
    """统一响应信封。"""
    return {
        "code": "OK", "message": "OK", "traceId": "",
        "retryable": False, "data": data,
    }


def register_governance_routes(
    app: FastAPI,
    kill: PgKillSwitchStore,
    alerts: PgAlertStore,
    audit: PgAuditLedger,
    current_user: Callable[[str | None], UserRow],
    dsn: str = "",
) -> None:
    """挂 M11 治理路由（current_user 为 create_app 的 JWT 闭包；dsn 供指标趋势聚合）。"""
    from fastapi import Depends

    from services.control_plane.governance.cost_report import cost_report
    from services.control_plane.governance.metrics_trends import metrics_trends

    CurrentUser = Depends(current_user)

    def _require_curator(user: UserRow) -> None:
        """治理写操作仅 curator（M02 Q2 扩展）；其余 403。"""
        if getattr(user, "role", "") not in ("curator", "admin"):
            raise HTTPException(403, {"code": "FORBIDDEN", "message": "curator only"})

    @app.get("/api/governance/kill-switch")
    def list_switches(
        user: UserRow = CurrentUser,
    ) -> ApiEnvelope:
        """列出启用的开关（任意登录用户可读；user 用于审计查询者身份）。"""
        _audit_governance_read(audit, user, "LIST_KILL_SWITCH")
        return _envelope({"enabled": [list(s) for s in kill.enabled_scopes()]})

    @app.put("/api/governance/kill-switch")
    def set_switch(
        req: SwitchReq,
        user: UserRow = CurrentUser,
    ) -> ApiEnvelope:
        """设置开关（仅 curator；只停新生成，不影响既存卡片）。"""
        _require_curator(user)
        if req.scope not in ("GLOBAL", "USER", "MODEL_TIER", "CAPABILITY"):
            raise HTTPException(400, {"code": "INPUT_INVALID", "message": "bad scope"})
        kill.set(req.scope, req.target, req.enabled, req.reason)
        # 治理指令写只追加审计（M11 §6.1 / 设计硬要求）：actor=当前 curator。
        audit.append(
            getattr(user, "id", ""), "", "KILL_SWITCH_SET", "OK",
            {"scope": req.scope, "target": req.target,
             "enabled": req.enabled, "reason": req.reason},
            "",
        )
        return _envelope({"scope": req.scope, "target": req.target, "enabled": req.enabled})

    @app.get("/api/governance/alerts")
    def list_alerts(
        trace_id: str = "",
        user: UserRow = CurrentUser,
    ) -> ApiEnvelope:
        """按 trace_id 查告警（M18 可视化数据面）；user 用于审计查询者身份。"""
        _audit_governance_read(audit, user, "LIST_ALERTS")
        rows = alerts.list_for_trace(trace_id) if trace_id else ()
        return _envelope({
            "alerts": [
                {"metric": r.metric, "value": r.value, "severity": r.severity,
                 "state": r.state, "trace_id": r.trace_id, "runbook_ref": r.runbook_ref}
                for r in rows
            ]
        })

    @app.get("/api/metrics/trends")
    def metrics_trends_route(
        metric: str,
        range: str = "7d",
        user: UserRow = CurrentUser,
    ) -> ApiEnvelope:
        """指标趋势（M11 §9.4 SLO 面 / M17 MetricChart 数据源）。

        权限沿用治理面（curator/admin）：跨会话聚合指标仅治理角色可见；
        user 归属限定聚合范围（只聚合本人数据 + 管理员视角待基线 Q2）。
        """
        _require_curator(user)
        try:
            trends = metrics_trends(dsn, str(user.id), metric, range)
        except ValueError as exc:
            raise HTTPException(400, {"code": "INPUT_INVALID", "message": str(exc)}) from exc
        return _envelope(trends)

    @app.get("/api/metrics/cost-report")
    def cost_report_route(
        range: str = "7d",
        user: UserRow = CurrentUser,
    ) -> ApiEnvelope:
        """成本报表（P1 成本可视化：账面四维 × 天/档位/生成路径/会话 + 供应商口径）。

        权限沿用治理面（curator/admin），user 归属限定聚合范围（只聚合本人数据）。
        """
        _require_curator(user)
        try:
            report = cost_report(dsn, str(user.id), range)
        except ValueError as exc:
            raise HTTPException(400, {"code": "INPUT_INVALID", "message": str(exc)}) from exc
        return _envelope(report)
