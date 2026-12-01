"""M20 provider_switch / provider_health 真实 PG 留痕测试（I8 留证 + X11 hash 链）。

PG 不可达则 skip（不冒充通过）。前置：迁移 0025。
"""
from __future__ import annotations

from typing import cast

import pytest

from services.control_plane.providers.store import (
    PgProviderSwitchStore,
    ProviderHealthRow,
    ProviderSwitchRow,
)
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"


@pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")
class TestProviderSwitchStore:
    """切换留痕真 PG 读写。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE provider_switch, provider_health")

    def test_draft_insert_and_state_transitions_with_hash_chain(self) -> None:
        """DRAFT 建行 → 状态推进；prev_hash 随每步推进变化（链可回溯，X11）。"""
        store = PgProviderSwitchStore(PG_DSN)
        store.insert_draft(
            ProviderSwitchRow(
                switch_id="psw_t1", switch_kind="PROVIDER_SWAP",
                from_config_version="v1", to_config_version="v2", state="DRAFT",
            )
        )
        h1 = store.update_state("psw_t1", "REGRESSED", regression_run_id="eval-1")
        row = store.get("psw_t1")
        assert row is not None
        assert row["state"] == "REGRESSED"
        assert row["regression_run_id"] == "eval-1"
        h2 = store.update_state("psw_t1", "ACTIVE")
        assert h1 != h2  # 状态推进必换链 hash（防篡改）
        row = store.get("psw_t1")
        assert row is not None and row["state"] == "ACTIVE"

    def test_update_unknown_switch_raises(self) -> None:
        """未建行直接推进 → ValueError（推进前必须先留痕）。"""
        store = PgProviderSwitchStore(PG_DSN)
        with pytest.raises(ValueError):
            store.update_state("psw_missing", "REGRESSED")

    def test_duplicate_draft_is_idempotent(self) -> None:
        """同 switch_id 重复发起幂等跳过（I8 幂等推进）。"""
        store = PgProviderSwitchStore(PG_DSN)
        row = ProviderSwitchRow(
            switch_id="psw_t2", switch_kind="MODEL_BUMP",
            from_config_version="v1", to_config_version="v2", state="DRAFT",
        )
        store.insert_draft(row)
        store.insert_draft(row)
        got = store.get("psw_t2")
        assert got is not None and got["state"] == "DRAFT"

    def test_health_history_appended_and_read(self) -> None:
        """探测历史只追加可读（供 M11 归因）。"""
        store = PgProviderSwitchStore(PG_DSN)
        store.append_health(ProviderHealthRow(provider="provider_a", status="HEALTHY"))
        store.append_health(ProviderHealthRow(provider="provider_a", status="UNAVAILABLE"))
        rows = store.health_history("provider_a")
        assert len(rows) == 2
        # cast 仅静态收窄 JsonValue 为哈希键；运行时字符串与断言不变。
        assert {cast(str, r["status"]) for r in rows} == {"HEALTHY", "UNAVAILABLE"}
