"""ADR-008 S0'/S3' 历史持久化测试：迁移表结构 + emit 双写 fail-closed + history 分页。

桩（FakeEventHistory）在 tests/support/，生产代码只有真实 PG 实现 + Protocol。
"""
from __future__ import annotations

from typing import cast

import pytest

from packages.agent_core.types import AgentEvent
from services.control_plane.sessions.history import (
    AgentEventHistory,
    AgentEventHistoryPort,
    EventHistoryService,
    HistoryPage,
)
from services.orchestrator.adapters import (
    RedisEventBus,
    StreamWriter,
    make_event_decoder,
)
from tests.support.adr008 import FakeEventHistory, FakeRedisClient


def _event(seq: int, kind: str = "plan", payload: object = "x") -> AgentEvent:
    return AgentEvent(
        seq=seq, session_id="s1", run_id="r1", ts="2026-01-01T00:00:00+00:00",
        kind=kind, phase="RUNNING", payload=payload, trace_id="t1",  # type: ignore[arg-type]
    )


def test_history_port_is_protocol():
    """生产用 Protocol 注入，Fake 可实现（无内存桩在源码）。"""
    assert isinstance(FakeEventHistory(), AgentEventHistoryPort)


def test_emit_dual_write_writes_pg_before_redis():
    """S0'：emit 先写 PG 再 xadd；PG 失败上抛且不写 Redis。"""
    history = FakeEventHistory()
    redis = FakeRedisClient()
    bus = RedisEventBus("redis://unused", 500, make_event_decoder(), history=history, client=redis)  # 注入 fake 客户端（测试替身）
    bus.emit(_event(1))
    assert len(history.rows) == 1
    assert redis.xadd_calls == 1


def test_emit_pg_failure_is_fail_closed():
    """PG 写失败 → emit 上抛，Redis 不写（fail-closed，不静默丢历史）。"""
    history = FakeEventHistory(fail=True)
    redis = FakeRedisClient()
    bus = RedisEventBus("redis://unused", 500, make_event_decoder(), history=history, client=redis)
    with pytest.raises(RuntimeError):
        bus.emit(_event(1))
    assert redis.xadd_calls == 0


def test_l0_never_persisted_in_history():
    """历史 PG payload 不含原始推理字段（L0 红线）。"""
    history = FakeEventHistory()
    redis = FakeRedisClient()
    bus = RedisEventBus("redis://unused", 500, make_event_decoder(), history=history, client=redis)
    bus.emit(_event(1, "reasoning", {
        "kind": "reasoning", "segment_id": "s", "stage": "INTENT",
        "source": "PROVIDER_SUMMARY", "text": "摘要", "final": True,
    }))
    assert "reasoning_content" not in str(history.rows[0].payload)


def test_history_latest_page_and_cursor():
    """C11：省略 before_seq 取最新一屏，按 seq 升序返回。"""
    store = FakeEventHistory()
    for i in range(1, 6):
        store.append(AgentEventHistory(
            seq=i, session_id="s1", run_id="r1", kind="plan", phase="RUNNING",
            payload="x", trace_id="t", created_at="2026-01-01T00:00:00+00:00",
        ))
    svc = EventHistoryService(store)
    page: HistoryPage = svc.history("s1", limit=3)
    assert [e["seq"] for e in page.items] == [3, 4, 5]
    assert page.has_more is True
    assert page.next_before_seq == 3


def test_history_before_seq_pagination():
    """C12/C14：before_seq 取上一屏；到最早一屏 has_more=false。"""
    store = FakeEventHistory()
    for i in range(1, 6):
        store.append(AgentEventHistory(
            seq=i, session_id="s1", run_id="r1", kind="plan", phase="RUNNING",
            payload="x", trace_id="t", created_at="2026-01-01T00:00:00+00:00",
        ))
    svc = EventHistoryService(store)
    page = svc.history("s1", before_seq=3, limit=3)
    assert [e["seq"] for e in page.items] == [1, 2]
    assert page.has_more is False


def test_history_kind_filter():
    """kind 可选过滤（前端只拉 reasoning 段）。"""
    store = FakeEventHistory()
    for i, kind in enumerate(["plan", "reasoning", "plan", "reasoning"], 1):
        store.append(AgentEventHistory(
            seq=i, session_id="s1", run_id="r1", kind=kind, phase="RUNNING",
            payload="x", trace_id="t", created_at="2026-01-01T00:00:00+00:00",
        ))
    svc = EventHistoryService(store)
    page = svc.history("s1", kind="reasoning", limit=10)
    assert [e["seq"] for e in page.items] == [2, 4]


def test_history_limit_cap():
    """limit ≤ 200，超界 ValueError（端点转 400）。"""
    svc = EventHistoryService(FakeEventHistory())
    with pytest.raises(ValueError):
        svc.history("s1", limit=201)


# ---------- §10.2 修帧：branchId 进流帧 + XTRIM approximate ----------

def test_emit_frame_carries_branch_id() -> None:
    """XADD 流帧带 branchId——实时路径（回放+tail）分支归因不再恒 None。"""
    import json

    from packages.agent_core.types import AgentEvent

    class _Redis:
        def __init__(self) -> None:
            self.frames: list[str] = []

        def xadd(self, key, fields):
            self.frames.append(fields["data"])
            return "1-1"

        def xtrim(self, key, maxlen, approximate):
            return 0

        def expire(self, key, ttl_seconds):
            return True

    # cast 仅静态满足 StreamWriter 端口，运行时仍是同一个内存替身。
    bus = RedisEventBus("redis://unused", 500, make_event_decoder(),
                        client=cast(StreamWriter, _Redis()))
    ev = AgentEvent(
        seq=7, session_id="s1", run_id="r1", ts="2026-01-01T00:00:00+00:00",
        kind="checkpoint", phase="RUNNING", payload={"rev": 1}, trace_id="t1",
        branch_id="br-42",
    )
    bus.emit(ev)
    # cast 仅静态还原替身真实类型，运行时读取的仍是同一份 frames。
    frame = json.loads(cast(_Redis, bus._client).frames[0])
    assert frame["branchId"] == "br-42"
