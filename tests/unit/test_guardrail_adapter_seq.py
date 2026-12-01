"""护栏事件桥接的统一 seq 域 + ADR-031 统一写路径单测（Bug2 修复：撞号消除）。

锁定契约：``_make_event_sink`` 的 seq 必须经共享 ``RedisSeqAllocator``（主链
``wp:eventseq:`` 域，0-based）分配，不得再 INCR 独立前缀 ``wp:guardrail:eventseq:``
（旧实现 1-based 独立计数器，与主链同写一条 ``checkpoint:events:{sid}`` 流，
同会话必然撞号——前端按 seq 去重静默丢弃 guard 事件、SSE 续传丢/重）。

ADR-031：护栏不再裸 ``xadd``——统一走 ``EventBus.emit``，XTRIM/EXPIRE/PG 历史
双写由总线唯一承担；本文件用生产等价最小装配（真实 bus + tests/support 替身）
锁定该写路径与跨发射方单调性。真 Redis 端到端回归在
``tests/integration/test_m06_wiring_pg.py::test_guard_events_share_main_seq_domain``。
"""

from __future__ import annotations

import json

from services.control_plane.sessions.sse import RedisEventSource
from services.guardrails.types import EventPayload
from services.orchestrator.adapters import RedisEventBus, make_event_decoder
from services.orchestrator.guardrail_adapter import _make_event_sink
from services.orchestrator.tasks.events import (
    SEQ_KEY_PREFIX,
    HistorySeqWatermark,
    RedisSeqAllocator,
    TypedEventEmitter,
    stream_key_for,
)
from tests.support.adr008 import FakeEventHistory
from tests.support.redis_events import SeqRedisFake

_SESSION = "s-guard-seq"


def _assembly() -> tuple[SeqRedisFake, FakeEventHistory, RedisEventBus, RedisSeqAllocator]:
    shared = SeqRedisFake()
    history = FakeEventHistory()
    bus = RedisEventBus(
        "redis://unused", 500, make_event_decoder(),
        history=history, client=shared,  # type: ignore[arg-type]
    )
    allocator = RedisSeqAllocator(
        "redis://unused", watermark=HistorySeqWatermark(history)
    )
    allocator._client = shared
    return shared, history, bus, allocator


def _frame_seqs(shared: SeqRedisFake, session_id: str) -> list[int]:
    return shared.frame_seqs(stream_key_for(session_id))


def test_guardrail_sink_uses_shared_allocator_and_bus_write_path() -> None:
    """sink seq 来自共享 allocator 0-based 单调；写路径经 bus（XTRIM+EXPIRE）。"""
    shared, history, bus, allocator = _assembly()
    sink = _make_event_sink(bus, _SESSION, allocator)

    sink(EventPayload(kind="guard", payload={"hit": True}))
    sink(EventPayload(kind="routing", payload={}))

    assert _frame_seqs(shared, _SESSION) == [0, 1]
    assert not any(k.startswith("wp:guardrail:eventseq:") for k in shared.strings), (
        "不得再 INCR 独立前缀计数器（撞号根源）"
    )
    assert shared.strings[SEQ_KEY_PREFIX + _SESSION] == "2"
    key = stream_key_for(_SESSION)
    assert shared.xtrim_calls == [(key, 500, True), (key, 500, True)], (
        "护栏事件必须经 bus.emit 走 XTRIM，不能裸 xadd"
    )
    assert shared.ttl(SEQ_KEY_PREFIX + _SESSION) is not None
    assert shared.ttl(key) is not None
    assert [r.seq for r in history.rows] == [0, 1]  # 历史双写唯一由 bus 承担


def test_guardrail_and_main_chain_share_one_monotonic_domain() -> None:
    """护栏 sink 与主链 emitter 交错发射仍同域单调、无撞号。"""
    shared, _history, bus, allocator = _assembly()
    sink = _make_event_sink(bus, _SESSION, allocator)
    emitter = TypedEventEmitter(bus, allocator, _SESSION, "run-x")

    emitter.emit("checkpoint", {"rev": 1})
    sink(EventPayload(kind="guard", payload={"hit": True}))
    emitter.emit("cost", {"budget_used": {}})
    sink(EventPayload(kind="routing", payload={}))

    seqs = _frame_seqs(shared, _SESSION)
    assert seqs == [0, 1, 2, 3], f"跨路径 seq 非单调: {seqs}"
    assert len(seqs) == len(set(seqs))


def test_guardrail_sink_reseeds_after_counter_expiry() -> None:
    """计数器过期后护栏事件也从 PG 水位恢复，seq 不回退。"""
    shared, history, bus, allocator = _assembly()
    sink = _make_event_sink(bus, _SESSION, allocator)
    sink(EventPayload(kind="guard", payload={"n": 0}))
    sink(EventPayload(kind="guard", payload={"n": 1}))

    shared.expire_key(SEQ_KEY_PREFIX + _SESSION)
    sink(EventPayload(kind="guard", payload={"n": 2}))

    assert _frame_seqs(shared, _SESSION) == [0, 1, 2]
    assert [r.seq for r in history.rows] == [0, 1, 2]
    source = RedisEventSource(bus.window, 500)
    assert [int(e["seq"]) for e in source.since(1, _SESSION)] == [2]


def test_guardrail_frame_keeps_trace_fields_via_bus() -> None:
    """总线写帧保留 trace/branch 语义（AST 对齐不因收口路径丢失）。"""
    shared, _history, _bus, allocator = _assembly()
    sink = _make_event_sink(_bus, _SESSION, allocator)
    sink(EventPayload(kind="guard", payload={"stage": "INPUT"}))
    frames = [
        json.loads(fields["data"])
        for _sid, fields in shared.xrange(stream_key_for(_SESSION))
    ]
    assert frames[0]["kind"] == "guard"
    assert frames[0]["payload"] == {"stage": "INPUT"}
    assert "seq" in frames[0]
