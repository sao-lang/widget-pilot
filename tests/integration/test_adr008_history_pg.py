"""ADR-008 事件历史真 PG 集成测试：emit 双写 fail-closed + 游标分页。

需要真 PG（迁移 0020）；容器未起时 skip（环境守卫，不假绿）。
"""
from __future__ import annotations

import os
import uuid

import pytest

from packages.agent_core.types import AgentEvent
from services.control_plane.sessions.history import EventHistoryService
from services.control_plane.sessions.pg_history import PgEventHistoryStore
from services.orchestrator.adapters import RedisEventBus, make_event_decoder

DSN = os.getenv("DATABASE_URL", "")
REDIS = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")

pytestmark = pytest.mark.skipif(not DSN, reason="DATABASE_URL 未设置（真 PG 集成守卫）")


def _event(seq: int, session_id: str, kind: str = "reasoning") -> AgentEvent:
    return AgentEvent(
        seq=seq, session_id=session_id, run_id="r1", ts="2026-01-01T00:00:00+00:00",
        kind=kind, phase="RUNNING", payload={
            "kind": "reasoning", "segment_id": "s1", "stage": "INTENT",
            "source": "HARNESS_DETERMINISTIC", "text": "结论式解释", "final": True,
        }, trace_id="t1",
    )


def test_emit_dual_write_and_history_pagination():
    """emit 双写 PG + Redis，history 端点可分页取回 reasoning 段。"""
    dsn = DSN.replace("+asyncpg", "+pg8000")
    store = PgEventHistoryStore(dsn)
    bus = RedisEventBus(REDIS, 500, make_event_decoder(), history=store)
    sid = f"adr008-{uuid.uuid4().hex[:8]}"
    for seq in range(1, 6):
        bus.emit(_event(seq, sid))
    svc = EventHistoryService(store)
    page = svc.history(sid, limit=3)
    assert [e["seq"] for e in page.items] == [3, 4, 5]
    assert page.has_more is True
    older = svc.history(sid, before_seq=3, limit=3)
    assert [e["seq"] for e in older.items] == [1, 2]
    assert older.has_more is False
    # L0 红线：历史 payload 不含原始推理字段
    assert "reasoning_content" not in str(page.items)


def test_emit_pg_failure_does_not_write_redis():
    """PG 写失败 → emit 上抛（fail-closed），Redis 不写。"""
    from tests.support.adr008 import FakeEventHistory, FakeRedisClient

    history = FakeEventHistory(fail=True)
    client = FakeRedisClient()
    bus = RedisEventBus(REDIS, 500, make_event_decoder(), history=history, client=client)
    with pytest.raises(RuntimeError):
        bus.emit(_event(1, "fail-session"))
    assert client.xadd_calls == 0
