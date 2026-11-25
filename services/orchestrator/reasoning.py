"""ADR-008 受控推理归一（§5.3）：L1 provider 摘要过滤/限长/脱敏，L0 raw 剥离，L2 harness 解释。

红线：原始 chain-of-thought（reasoning_content / reasoning）在 adapter 边界即丢弃；
只产出「推理摘要 + 确定性解释」，不进 prompt / 路由 / 终态 / 审计正文。
零 LLM：本模块纯函数 + 现有 PII/敏感词机制，不调任何模型端点。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from packages.agent_core.types import Delta, JsonObject, JsonValue, ModelOutput
from packages.contracts.enums import (
    MAX_REASONING_DELTA_CHARS,
    MAX_REASONING_SEGMENT_CHARS,
    MAX_REASONING_SEGMENTS_PER_RUN,
)
from services.guardrails.rule_registry import default_registry, scan
from services.guardrails.sensitive import default_sensitive_detector

# 单一事实来源：契约 enums.source.json.$constants（gen:enums 生成物）
MAX_DELTA_CHARS = MAX_REASONING_DELTA_CHARS
MAX_SEGMENT_CHARS = MAX_REASONING_SEGMENT_CHARS
MAX_SEGMENTS_PER_RUN = MAX_REASONING_SEGMENTS_PER_RUN
REDACTED_TEXT = "<redacted:REASONING>"


class ReasoningStage(str, Enum):
    INTENT = "INTENT"
    CONTEXT = "CONTEXT"
    SPEC = "SPEC"
    CODE = "CODE"
    GUARD = "GUARD"
    SANDBOX = "SANDBOX"
    REPAIR = "REPAIR"


class ReasoningSource(str, Enum):
    PROVIDER_SUMMARY = "PROVIDER_SUMMARY"
    HARNESS_DETERMINISTIC = "HARNESS_DETERMINISTIC"


@dataclass(frozen=True)
class ReasoningEvent:
    """归一后的 reasoning 事件值（emit 前纯数据，不含 seq/ts/trace，由调用方组装 AgentEvent）。"""

    segment_id: str
    stage: ReasoningStage
    source: ReasoningSource
    text: str
    final: bool = False
    redacted: bool = False
    truncated: bool = False
    run_id: str = ""
    session_id: str = ""
    seq: int = 0

    def to_payload(self) -> JsonObject:
        """转成契约 reasoningPayload（camelCase 无关；payload 字段名是 snake_case）。"""
        return {
            "kind": "reasoning",
            "segment_id": self.segment_id,
            "stage": self.stage.value,
            "source": self.source.value,
            "text": self.text,
            "final": self.final,
            "redacted": self.redacted,
            "truncated": self.truncated,
        }


_REASONING_KEYS = frozenset({"reasoning", "reasoning_content", "reasoning_summary", "reasoning_tokens"})


def _strip_keys(value: JsonValue) -> JsonValue:
    """递归删除原始推理字段（不修改入参，返回新结构）。"""
    if isinstance(value, dict):
        result: JsonObject = {}
        for key, v in value.items():
            if isinstance(key, str) and key.lower() in _REASONING_KEYS:
                continue
            result[key] = _strip_keys(v)
        return result
    if isinstance(value, list):
        return [_strip_keys(v) for v in value]
    return value


def strip_raw_reasoning(output: ModelOutput) -> ModelOutput:
    """L0 红线：从 ModelOutput.raw 递归剥离推理字段，返回新实例（不改原对象）。"""
    cleaned = _strip_keys(output.raw)
    return ModelOutput(
        content=output.content,
        usage=output.usage,
        finish_reason=output.finish_reason,
        tier=output.tier,
        raw=cleaned if isinstance(cleaned, dict) else {},
    )


class ReasoningPolicy:
    """L1 归一策略：对 provider summary delta 过滤、限长、脱敏，产出受控事件。

    同一 run 的段累计由实例状态维护（注入到 worker，单实例单 run 序列）；
    truncated 触及后停止该 run 后续 L1（L2 不受影响）。
    """

    def __init__(self) -> None:
        self._segment_chars: dict[str, int] = {}
        self._segment_seq: dict[str, int] = {}
        self._truncated_runs: set[str] = set()

    def _sensitive(self, text: str) -> bool:
        if scan(text, default_registry()):
            return True
        return default_sensitive_detector().scan(text) is not None

    def _segment_id(self, run_id: str, stage: ReasoningStage) -> str:
        return f"{run_id}:{stage.value}"

    def normalize(
        self,
        delta: Delta,
        *,
        stage: ReasoningStage,
        run_id: str,
        session_id: str,
        seq: int,
    ) -> list[ReasoningEvent]:
        """把 provider summary delta 归一成 L1 事件；content 通道/无摘要返回空。"""
        if delta.channel != "reasoning" or delta.done:
            return []
        if run_id in self._truncated_runs:
            return []
        seg = self._segment_id(run_id, stage)
        if self._segment_seq.get(seg, 0) >= MAX_SEGMENTS_PER_RUN:
            self._truncated_runs.add(run_id)
            return []

        text = delta.text
        redacted = False
        if self._sensitive(text) or re.search(r"\d{11}", text):
            text = REDACTED_TEXT
            redacted = True

        truncated = False
        if len(text) > MAX_DELTA_CHARS:
            text = text[:MAX_DELTA_CHARS]
            truncated = True
        used = self._segment_chars.get(seg, 0)
        if used + len(text) > MAX_SEGMENT_CHARS:
            text = text[: max(0, MAX_SEGMENT_CHARS - used)]
            truncated = True
        if truncated:
            self._truncated_runs.add(run_id)
        self._segment_chars[seg] = used + len(text)
        self._segment_seq[seg] = self._segment_seq.get(seg, 0) + 1
        return [
            ReasoningEvent(
                segment_id=seg, stage=stage, source=ReasoningSource.PROVIDER_SUMMARY,
                text=text, final=delta.reasoning_final, redacted=redacted,
                truncated=truncated, run_id=run_id, session_id=session_id, seq=seq,
            )
        ]

    def harness(
        self,
        *,
        text: str,
        stage: ReasoningStage,
        run_id: str,
        session_id: str,
        seq: int,
    ) -> ReasoningEvent:
        """L2 确定性解释：零 LLM，只含结论式短句；不受 L1 限流影响。"""
        return ReasoningEvent(
            segment_id=f"{run_id}:harness:{stage.value}",
            stage=stage, source=ReasoningSource.HARNESS_DETERMINISTIC,
            text=text[:MAX_DELTA_CHARS], run_id=run_id, session_id=session_id, seq=seq,
        )
