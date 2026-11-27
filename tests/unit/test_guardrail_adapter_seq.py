"""护栏事件桥接的统一 seq 域单测（Bug2 修复：撞号消除）。

锁定契约：``_make_event_sink`` 的 seq 必须经共享 ``RedisSeqAllocator``（主链
``wp:eventseq:`` 域，0-based）分配，不得再 INCR 独立前缀 ``wp:guardrail:eventseq:``
（旧实现 1-based 独立计数器，与主链同写一条 ``checkpoint:events:{sid}`` 流，
同会话必然撞号——前端按 seq 去重静默丢弃 guard 事件、SSE 续传丢/重）。

真 Redis 的端到端回归在 ``tests/integration/test_m06_wiring_pg.py::
test_guard_events_share_main_seq_domain``（真依赖集成守卫）。
"""

from __future__ import annotations

import json
from typing import cast

import redis

from services.guardrails.types import EventPayload
from services.orchestrator.guardrail_adapter import _make_event_sink
from services.orchestrator.tasks.events import RedisSeqAllocator


class _StubAllocator:
    """共享 seq 分配器桩（对齐 RedisSeqAllocator.next 语义：0-based 单调）。"""

    def __init__(self) -> None:
        self._counters: dict[str, int] = {}

    def next(self, session_id: str) -> int:
        self._counters[session_id] = self._counters.get(session_id, -1) + 1
        return self._counters[session_id]


class _StubRedis:
    """最小 Redis 桩：只覆盖 sink 用到的 incr / xadd 两个操作。"""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.xadded: list[tuple[str, dict[str, str]]] = []

    def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    def xadd(self, key: str, fields: dict[str, str]) -> None:
        self.xadded.append((key, fields))


def test_guardrail_sink_uses_shared_allocator() -> None:
    """sink 的 seq 来自共享 allocator（0-based），且不再 INCR 独立前缀。"""
    redis_stub = _StubRedis()
    allocator = _StubAllocator()
    sink = _make_event_sink(
        cast("redis.Redis", redis_stub),
        "s1",
        cast(RedisSeqAllocator, allocator),
    )

    sink(EventPayload(kind="guard", payload={"hit": True}))
    sink(EventPayload(kind="routing", payload={}))

    key, _ = redis_stub.xadded[0]
    assert key == "checkpoint:events:s1"
    seqs = [json.loads(fields["data"])["seq"] for _, fields in redis_stub.xadded]
    assert seqs == [0, 1], f"seq 应由共享 allocator 0-based 单调分配，实际 {seqs}"
    assert redis_stub.counters == {}, "不得再 INCR 独立前缀计数器（撞号根源）"
