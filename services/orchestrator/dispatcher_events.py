"""P1 #42：确定性命中分支的终态事件发射器工厂。

命中确定性通道跳过 run()（内部发 checkpoint/cost/done），本工厂产出的闭包
补发终态/澄清事件，seq 与主链同一 RedisSeqAllocator 域（统一 seq 域，
2026-11-27 根治：旧 next_seq(bus.all()) 内存计数与 Redis INCR 撞号），
payload 与 run.py 的 done/error 一致。生产由 worker 注入，测试可直接调闭包断言。
"""
from __future__ import annotations

from typing import cast

from packages.agent_core.events import seq as events_seq
from packages.agent_core.injection import Deps
from packages.agent_core.types import (
    Decision,
    DecisionKind,
    JsonObject,
    State,
    TerminalKind,
)
from packages.contracts.enums import AgentEventKind, SessionState

__all__ = [
    "make_ask_user_event_emitter",
    "make_notice_event_emitter",
    "make_terminal_event_emitter",
]


def make_notice_event_emitter(deps: Deps):
    """构造 ``Callable[[session_id, run_id, payload], None]``：直发 NOTICE 事件帧。

    ADR-028 目标3（失败原因反馈回路·人类可读通道）：续做命中失败任务时，
    失败摘要文案经本发射器进会话流（前端任务面板/notice 渲染），与 LLM
    结构化通道（interp_context.target.failure_summary）双轨并行。
    """
    def emit(session_id: str, run_id: str, payload: JsonObject) -> None:
        seq = (
            deps.seq_allocator.next(session_id)
            if deps.seq_allocator is not None
            else events_seq.next_seq(deps.event_bus.all(), session_id)
        )
        events_seq.emit(
            seq, SessionState.RUNNING, Decision(DecisionKind.DONE),
            bus=deps.event_bus, session_id=session_id, run_id=run_id,
            trace_id=f"trace-notice-{run_id}", payload=payload,
            now=deps.clock.now(), kind=AgentEventKind.NOTICE.value,
        )

    return emit


def make_ask_user_event_emitter(deps: Deps):
    """构造 ``Callable[[session_id, run_id, payload], None]``：直发 ASK_USER 事件帧。

    补 ADR-024 N1 question 事件化缺口：run() 主循环的 LLM ask_user 与确定性
    命中分支（terminal_event_emitter）都发澄清事件，但 validate_chain 语义
    挂起与扇出子任务澄清此前只回写会话状态、不发事件帧——前端实时路径
    拿不到挂起信息。本工厂供 dispatcher 在这两处补发（同一 seq 域）。
    """
    def emit(session_id: str, run_id: str, payload: JsonObject) -> None:
        seq = (
            deps.seq_allocator.next(session_id)
            if deps.seq_allocator is not None
            else events_seq.next_seq(deps.event_bus.all(), session_id)
        )
        events_seq.emit(
            seq, SessionState.AWAITING_INPUT, Decision(DecisionKind.DONE),
            bus=deps.event_bus, session_id=session_id, run_id=run_id,
            trace_id=f"trace-ask-{run_id}", payload=payload,
            now=deps.clock.now(), kind=AgentEventKind.ASK_USER.value,
        )

    return emit


def make_terminal_event_emitter(deps: Deps):
    """构造 ``Callable[[State], None]``：按 state 发 DONE/ERROR/ASK_USER 事件。"""
    def emit(state: State) -> None:
        session_id = state.session_id
        # 统一 seq 域：生产注入 allocator 时走同一 Redis 计数器；未注入的
        # 测试形态退回窗口计数（bus.all() max+1）。
        seq = (
            deps.seq_allocator.next(session_id)
            if deps.seq_allocator is not None
            else events_seq.next_seq(deps.event_bus.all(), session_id)
        )
        terminal = state.terminal
        payload: JsonObject
        if terminal is not None:
            kind = (
                AgentEventKind.DONE
                if terminal.kind is TerminalKind.DONE
                else AgentEventKind.ERROR
            )
            # snapshot()["terminal"] 含 None 值，严格类型非 JsonValue；与
            # run.py:425 同款 cast 收窄（结构已由 Terminal 不变量保证）。
            payload = cast(JsonObject, {"terminal": state.snapshot()["terminal"]})
        else:
            kind = AgentEventKind.ASK_USER
            # NB2（review Round2）：State.pause 不写 spec.reason，精准反问载荷
            # （reason + choices 五字段）由 dispatcher 存 contextvar；SSE 必须
            # 带出，否则前端拿不到候选、只能死循环追问。
            import json

            from services.orchestrator.request_context import clarification_payload_var

            raw = clarification_payload_var.get()
            parsed = json.loads(raw) if raw else {}
            question = str(parsed.get("reason") or state.spec.reason or "需要补充信息")
            payload = cast(JsonObject, {
                "question": question,
                "question_kind": str(parsed.get("question_kind") or ""),
                "choices": parsed.get("choices") or [],
                "missing_slots": parsed.get("missing_slots") or [],
                "evidence_ref": raw,
            })
        events_seq.emit(
            seq, state.phase, Decision(DecisionKind.DONE),
            bus=deps.event_bus, session_id=state.session_id, run_id=state.run_id,
            trace_id=f"trace-det-{state.run_id}", payload=payload,
            now=deps.clock.now(), kind=kind.value,
        )

    return emit
