"""M11 治理状态 PG 存储（B10）：kill_switch_state / alert_event 真读写。

复用迁移 0020 已建表；生产由 worker/api 装配，失败 fail-closed（不静默放行开关）。
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select, text

from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import AlertEvent, KillSwitchState


class PgKillSwitchStore:
    """kill_switch_state 真 PG 读写（全局/用户/档位/能力粒度）。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN。"""
        self._factory = make_session_factory(dsn)

    def ping(self) -> None:
        """启动自检：表缺失/DB 不可达即 fail-fast（迁移 0020 未跑时显式失败）。"""
        with session_scope(self._factory) as session:
            session.execute(text("SELECT 1 FROM kill_switch_state LIMIT 1"))

    def enabled_scopes(self) -> tuple[tuple[str, str], ...]:
        """读所有已启用开关（scope,target）；PG 失败上抛（fail-closed 由调用方判）。"""
        with session_scope(self._factory) as session:
            rows = session.scalars(
                select(KillSwitchState).where(KillSwitchState.enabled.is_(True))
            ).all()
        return tuple((r.scope, r.target) for r in rows)

    def set(self, scope: str, target: str, enabled: bool, reason: str) -> None:
        """设置开关（upsert，幂等）。"""
        with session_scope(self._factory) as session:
            row = session.get(KillSwitchState, (scope, target))
            if row is None:
                session.add(KillSwitchState(
                    scope=scope, target=target, enabled=enabled, reason=reason
                ))
            else:
                row.enabled = enabled
                row.reason = reason


class PgAlertStore:
    """alert_event 真 PG 只追加（每条必带 trace_id + runbook_ref）。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN。"""
        self._factory = make_session_factory(dsn)

    def append(
        self,
        metric: str,
        value: float,
        threshold: float,
        severity: str,
        trace_id: str,
        runbook_ref: str,
    ) -> str:
        """写一条告警；缺 trace_id/runbook_ref 由 AlertManager 在调用前拦截。"""
        alert_id = uuid4().hex
        with session_scope(self._factory) as session:
            session.add(AlertEvent(
                id=alert_id, metric=metric, value=value, threshold=threshold,
                severity=severity, state="FIRING", trace_id=trace_id,
                runbook_ref=runbook_ref,
            ))
        return alert_id

    def list_for_trace(self, trace_id: str) -> tuple[AlertEvent, ...]:
        """按 trace_id 读回告警（M18 可视化数据面）。"""
        with session_scope(self._factory) as session:
            rows = session.scalars(
                select(AlertEvent).where(AlertEvent.trace_id == trace_id)
            ).all()
        return tuple(rows)
