"""降级 notice_sink 生产绑定单测（2026-11-29 缺口收口）。

覆盖三态：有会话上下文 → 发 notice 事件（session seq 域 + payload 结构）；
无上下文 → 只记日志不发事件；发射失败 → fail-open 不上抛（不影响降级决策）。
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import cast

import pytest

from packages.agent_core.injection import EventBus, SeqAllocator
from packages.agent_core.types import AgentEvent
from services.orchestrator.deps import make_provider_fallback_notice_sink
from services.orchestrator.request_context import session_id_var


class _FakeBus:
    """记录 emit 的事件总线（test-only 显式注入，非源码桩）。"""

    def __init__(self) -> None:
        self.events: list[AgentEvent] = []
        self.fail_next = False

    def emit(self, event: AgentEvent) -> None:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("redis down")
        self.events.append(event)

    def window(self, session_id: str, n: int) -> list[AgentEvent]:
        return [e for e in self.events if e.session_id == session_id][-n:]

    def all(self) -> list[AgentEvent]:
        return list(self.events)


class _FakeAllocator:
    """进程内单调 seq 分配器（test-only）。"""

    def __init__(self) -> None:
        self._counters: Counter[str] = Counter()

    def next(self, session_id: str) -> int:
        self._counters[session_id] += 1
        return self._counters[session_id] - 1


@pytest.fixture()
def _session_ctx():
    """session_id_var set/reset 配对（convention：所有 set 必须配对 reset）。"""
    token = session_id_var.set("sess-1")
    try:
        yield
    finally:
        session_id_var.reset(token)


def _make_sink() -> tuple[Callable[[str, str, str, str], None], _FakeBus]:
    bus = _FakeBus()
    sink = make_provider_fallback_notice_sink(
        cast(EventBus, bus), cast(SeqAllocator, _FakeAllocator())
    )
    return sink, bus


def test_notice_emitted_with_session_context(_session_ctx: None) -> None:
    """有会话上下文 → notice 事件落 session 事件流（统一 seq 域）。"""
    sink, bus = _make_sink()
    sink("provider fallback engaged", "PROVIDER_FALLBACK", "pa", "pb")
    assert len(bus.events) == 1
    ev = bus.events[0]
    assert ev.session_id == "sess-1"
    assert ev.kind == "notice"
    assert ev.payload == {
        "notice": "PROVIDER_FALLBACK",
        "message": "provider fallback engaged",
        "from_provider": "pa",
        "to_provider": "pb",
    }
    assert ev.seq >= 0


def test_notice_skipped_without_session_context() -> None:
    """无会话上下文（启动期探测等）→ 不发事件，不炸。"""
    sink, bus = _make_sink()
    sink("provider fallback engaged", "PROVIDER_FALLBACK", "pa", "pb")
    assert bus.events == []


def test_notice_emit_failure_is_fail_open(_session_ctx: None) -> None:
    """发射失败只吞掉（fail-open），绝不影响降级决策主流程。"""
    sink, bus = _make_sink()
    bus.fail_next = True
    sink("provider fallback engaged", "PROVIDER_FALLBACK", "pa", "pb")
    assert bus.events == []  # 未发出，但未上抛
