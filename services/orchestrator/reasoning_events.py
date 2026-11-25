"""ADR-008 L2 确定性解释的生产 emit 接线（零 LLM）。

把 harness 状态迁移解释归一成 AgentEvent(kind=reasoning) 并经 TypedEventEmitter
写事件总线；不进 prompt / 路由 / 终态 / 审计正文。L1 provider 摘要由
ReasoningPolicy.normalize 处理（无真实 provider summary 时零 L1）。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from packages.contracts.types import JsonObject
from services.orchestrator.reasoning import (
    ReasoningEvent,
    ReasoningPolicy,
    ReasoningStage,
)


@runtime_checkable
class EventEmitterPort(Protocol):
    """事件发射端口（TypedEventEmitter 满足；测试替身在 tests/support/）。"""

    def emit(
        self,
        kind: str,
        payload: JsonObject,
        *,
        task_id: str | None = None,
        branch_id: str | None = None,
        phase: str = "RUNNING",
    ) -> None: ...


@runtime_checkable
class ReasoningSink(Protocol):
    """L2 解释写入端口（生产 ReasoningEmitter；测试替身在 tests/support/）。"""

    def emit_harness(
        self,
        text: str,
        stage: ReasoningStage,
        *,
        task_id: str | None = None,
        branch_id: str | None = None,
        session_id: str = "",
        run_id: str = "",
    ) -> None: ...


class ReasoningEmitter:
    """ReasoningSink 生产实现：经 EventEmitterPort 发 reasoning 事件。

    emitter 由调用方按当前 session/run/trace 构造（dispatcher 每次 process_one
    都有确定的 session/run），本类不自行创建 seq/连接。
    """

    def __init__(self, emitter: EventEmitterPort, policy: ReasoningPolicy | None = None) -> None:
        self._emitter = emitter
        self._policy = policy or ReasoningPolicy()

    def emit_harness(
        self,
        text: str,
        stage: ReasoningStage,
        *,
        task_id: str | None = None,
        branch_id: str | None = None,
        session_id: str = "",
        run_id: str = "",
    ) -> None:
        # 复审修复（BLOCKER）：原写死 run_id="" 使 segment_id 恒为 ":harness:{stage}"，
        # 多轮同 stage 的前端按段聚合被合并成一段。真实 run_id 由 dispatcher 透传。
        event: ReasoningEvent = self._policy.harness(
            text=text, stage=stage, run_id=run_id, session_id=session_id, seq=0
        )
        self._emitter.emit(
            "reasoning", event.to_payload(), task_id=task_id, branch_id=branch_id
        )
