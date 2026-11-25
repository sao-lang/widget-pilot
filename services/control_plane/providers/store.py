"""M20 provider_switch / provider_health PG 留痕 store（§6.1 / X11）。

每次 switch_id 一行，状态经 ``update_state`` 推进（§3.3 状态机；每次更新前
保留上一状态 hash 进 prev_hash，单步防篡改；全量转移审计走 M11 AuditEvent）。
切换状态机推进的门禁执行逻辑登记 Open（等真实供应商与 M10/M18/M19 联动）。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from packages.contracts.types import JsonObject
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import ProviderHealthRecord, ProviderSwitchRecord


@dataclass(frozen=True, slots=True)
class ProviderSwitchRow:
    """一次切换全周期记录（设计 §6.1 ProviderSwitchRecord 字段）。"""

    switch_id: str
    switch_kind: str
    from_config_version: str
    to_config_version: str
    state: str
    regression_run_id: str | None = None
    shadow_report_ref: str | None = None
    canary_percent: int = 0
    rollback_to_version: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderHealthRow:
    """一条探测历史（只追加；供 M11 归因）。"""

    provider: str
    status: str
    latency_ms: int = 0
    error_summary: str = ""


def _state_hash(
    switch_id: str,
    state: str,
    regression_run_id: str | None,
    shadow_report_ref: str | None,
    canary_percent: int = 0,
) -> str:
    """状态 hash（I8 证据引用进 hash：状态推进与证据绑定，事后篡改可检出）。"""
    payload = json.dumps(
        {
            "switch_id": switch_id,
            "state": state,
            "regression_run_id": regression_run_id,
            "shadow_report_ref": shadow_report_ref,
            "canary_percent": canary_percent,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class PgProviderSwitchStore:
    """provider_switch / provider_health 真实 PG 存储（ORM 集中边界）。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN。"""
        self._factory = make_session_factory(dsn)

    def insert_draft(self, row: ProviderSwitchRow) -> None:
        """建一行 DRAFT 切换记录（同 switch_id 重复发起幂等跳过，I8 幂等推进）。"""
        stmt = (
            pg_insert(ProviderSwitchRecord)
            .values(
                switch_id=row.switch_id,
                switch_kind=row.switch_kind,
                from_config_version=row.from_config_version,
                to_config_version=row.to_config_version,
                state=row.state,
                regression_run_id=row.regression_run_id,
                shadow_report_ref=row.shadow_report_ref,
                canary_percent=row.canary_percent,
                rollback_to_version=row.rollback_to_version,
            )
            .on_conflict_do_nothing()
        )
        with session_scope(self._factory) as session:
            session.execute(stmt)

    def update_state(
        self,
        switch_id: str,
        state: str,
        *,
        regression_run_id: str | None = None,
        shadow_report_ref: str | None = None,
        canary_percent: int | None = None,
        rollback_to_version: str | None = None,
    ) -> str:
        """推进状态机（DRAFT→…→ACTIVE/ROLLED_BACK/ABORTED）；返回新状态 hash。

        门禁证据引用（I8）由调用方传入；本 store 不校验转移合法性（状态机
        执行逻辑登记 Open），只保证留痕防篡改与幂等写。

        Raises:
            ValueError: switch_id 无记录（推进前必须先 insert_draft）。
        """
        with session_scope(self._factory) as session:
            row = session.get(ProviderSwitchRecord, switch_id, with_for_update=True)
            if row is None:
                raise ValueError(f"provider_switch row missing: {switch_id}")
            prev_hash = row.prev_hash
            new_hash = _state_hash(
                switch_id, state, regression_run_id, shadow_report_ref,
                canary_percent if canary_percent is not None else row.canary_percent,
            )
            row.state = state
            if regression_run_id is not None:
                row.regression_run_id = regression_run_id
            if shadow_report_ref is not None:
                row.shadow_report_ref = shadow_report_ref
            if canary_percent is not None:
                row.canary_percent = canary_percent
            if rollback_to_version is not None:
                row.rollback_to_version = rollback_to_version
            # prev_hash 记录「上一状态」的 hash：链上每一步可回溯验证（X11）
            row.prev_hash = _prev_chain_value(prev_hash, new_hash)
            if state == "ACTIVE":
                row.activated_at = datetime.now(UTC)
            if state == "ROLLED_BACK":
                row.rolled_back_at = datetime.now(UTC)
        return new_hash

    def get(self, switch_id: str) -> JsonObject | None:
        """按 id 读切换记录；无记录返回 None。"""
        with session_scope(self._factory) as session:
            row = session.get(ProviderSwitchRecord, switch_id)
            if row is None:
                return None
            return {
                "switch_id": row.switch_id,
                "switch_kind": row.switch_kind,
                "from_config_version": row.from_config_version,
                "to_config_version": row.to_config_version,
                "state": row.state,
                "regression_run_id": row.regression_run_id,
                "shadow_report_ref": row.shadow_report_ref,
                "canary_percent": int(row.canary_percent),
                "rollback_to_version": row.rollback_to_version,
                "prev_hash": row.prev_hash,
            }

    def append_health(self, row: ProviderHealthRow) -> str:
        """写一条探测历史（只追加；id 内容寻址）。"""
        digest = hashlib.sha256(
            f"{row.provider}{row.status}{datetime.now(UTC).isoformat()}".encode()
        ).hexdigest()[:16]
        health_id = f"ph_{row.provider}_{digest}"
        stmt = (
            pg_insert(ProviderHealthRecord)
            .values(
                id=health_id,
                provider=row.provider,
                status=row.status,
                latency_ms=row.latency_ms,
                error_summary=row.error_summary,
            )
            .on_conflict_do_nothing()
        )
        with session_scope(self._factory) as session:
            session.execute(stmt)
        return health_id

    def health_history(self, provider: str, limit: int = 50) -> list[JsonObject]:
        """按 provider 倒序读探测历史（M11 归因用）。"""
        stmt = (
            select(ProviderHealthRecord)
            .where(ProviderHealthRecord.provider == provider)
            .order_by(ProviderHealthRecord.checked_at.desc())
            .limit(limit)
        )
        with session_scope(self._factory) as session:
            rows = session.scalars(stmt).all()
        return [
            {
                "id": r.id,
                "provider": r.provider,
                "status": r.status,
                "latency_ms": int(r.latency_ms),
                "error_summary": r.error_summary,
                "checked_at": r.checked_at.isoformat(),
            }
            for r in rows
        ]


def _prev_chain_value(prev_hash: str, new_state_hash: str) -> str:
    """链值：prev_hash 与新状态 hash 拼接再哈希（单步防篡改，可逐级回溯）。"""
    return hashlib.sha256(f"{prev_hash}:{new_state_hash}".encode()).hexdigest()


__all__ = [
    "PgProviderSwitchStore",
    "ProviderHealthRow",
    "ProviderSwitchRow",
]
