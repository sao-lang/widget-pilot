"""ADR-008 B3：L2 确定性解释必须在 dispatcher 关键节点真 emit（零 LLM）。

用 tests/support 注入的 RecordingSink 捕获，生产 worker 装配走 ReasoningEmitter。
"""
from __future__ import annotations

from typing import cast

import pytest

from services.orchestrator.reasoning import ReasoningStage
from services.orchestrator.reasoning_events import EventEmitterPort, ReasoningEmitter
from tests.support.adr008 import RecordingEventEmitter


def test_reasoning_emitter_emits_harness_reasoning_event():
    """ReasoningEmitter 把 L2 解释写成 AgentEvent(kind=reasoning)。"""
    emitter = RecordingEventEmitter()
    sink = ReasoningEmitter(cast(EventEmitterPort, emitter))
    sink.emit_harness("意图校验通过，开始执行", ReasoningStage.INTENT, task_id="t1")
    assert len(emitter.events) == 1
    kind, payload, kwargs = emitter.events[0]
    assert kind == "reasoning"
    assert payload["source"] == "HARNESS_DETERMINISTIC"
    assert payload["text"] == "意图校验通过，开始执行"
    assert kwargs["task_id"] == "t1"


def test_reasoning_emitter_uses_contract_limits():
    """限长常量来自契约单一事实来源。"""
    from packages.contracts.enums import MAX_REASONING_DELTA_CHARS

    emitter = RecordingEventEmitter()
    ReasoningEmitter(cast(EventEmitterPort, emitter)).emit_harness("x" * 500, ReasoningStage.REPAIR)
    payload = cast(dict[str, object], emitter.events[0][1])
    assert len(str(payload["text"])) <= MAX_REASONING_DELTA_CHARS


def test_dispatcher_calls_reasoning_sink_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """B3 核心：process_one 在护栏通过/终态两个节点真触发 L2 sink（生产零 LLM）。"""
    from packages.agent_core.injection import Deps
    from packages.agent_core.types import State, Terminal, TerminalKind
    from services.control_plane.sessions.service import SessionService
    from services.guardrails.types import GridSpec, ValidationResult
    from services.orchestrator import dispatcher as disp_module
    from services.orchestrator.dispatcher import Dispatcher
    from tests.conftest import (
        FakeClock,
        FakeLeaseProvider,
        InMemoryCheckpointStore,
        InMemoryEventBus,
        InMemoryIdempotencyStore,
    )
    from tests.support import AuditLedger, InMemorySessionStore

    class _Queue:
        def __init__(self, session_id: str) -> None:
            self.session_id = session_id
            self.sent = True

        def consume(self, batch: int) -> list[dict[str, object]]:
            if not self.sent:
                return []
            self.sent = False
            return [{
                "session_id": self.session_id, "user_id": "u1", "run_id": "r-l2",
                "trace_id": "trace-l2",
                "description": "做一个日历", "grid": "4x4",
            }]

        def ack(self, task: object) -> None: pass
        def dead_letter(self, task: object) -> None: pass

    sessions = SessionService(InMemorySessionStore(), audit=AuditLedger())
    sid = sessions.create("u1", "t", "4x4").id
    sessions.submit_message(sid, "u1", "做一个日历", [])
    deps = Deps(
        model=object(),  # type: ignore[arg-type]
        checkpoint_store=InMemoryCheckpointStore(),  # type: ignore[arg-type]
        idempotency_store=InMemoryIdempotencyStore(),  # type: ignore[arg-type]
        event_bus=InMemoryEventBus(),  # type: ignore[arg-type]
        clock=FakeClock(), lease_provider=FakeLeaseProvider(FakeClock()),  # type: ignore[arg-type]
        owner="test",
    )

    def fake_run(session_id: str, run_id: str, inp: object, dep: Deps, cost_sink: object = None) -> State:
        return State.initial(session_id, run_id, "", grid="4x4").bump(
            terminal=Terminal(kind=TerminalKind.DONE, bundle_ref="b-l2")
        )

    monkeypatch.setattr(disp_module, "run", fake_run)

    sink_calls: list[tuple[str, object]] = []
    class _Sink:
        def emit_harness(self, text: str, stage: object, **kw: object) -> None:
            sink_calls.append((text, stage))

    d = Dispatcher(
        queue=_Queue(sid),  # type: ignore[arg-type]
        deps=deps, sessions=sessions,
        validator=lambda desc, fields: ValidationResult(ok=True, grid=GridSpec._4X4),
        reasoning_sink_factory=lambda s, r: _Sink(),
    )
    assert d.process_one() == 1
    assert len(sink_calls) >= 2, "护栏通过 + 终态两节点都要 emit L2"
    assert any("校验通过" in text for text, _ in sink_calls)
    assert any("完成" in text for text, _ in sink_calls)
