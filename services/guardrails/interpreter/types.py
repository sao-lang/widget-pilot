"""v3 解释器共享类型（ADR-013（原 ADR-016 已合并））：SlotFill / InterpretResult / 分层枚举。

纯类型定义，无模型依赖；所有实现模块只依赖本文件。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class LayerUsed(StrEnum):
    """解释发生在哪一层（ADR-032 三层：KEYWORD/LOCAL_SLM/MAIN_LLM）。

    RULE/LOCAL/CLOUD 为 ADR-013 时代值：RULE=关键词快路径（与 KEYWORD 同义），
    LOCAL 现指本地 SLM 层；CLOUD 仅存于历史结果兼容（cloud_fc 已删除）。
    """

    RULE = "rule"
    LOCAL = "local"
    CLOUD = "cloud"
    KEYWORD = "keyword"
    LOCAL_SLM = "local_slm"
    MAIN_LLM = "main_llm"


class FallbackReason(StrEnum):
    """降级/回落归因。"""

    LAYER_UNAVAILABLE = "LAYER_UNAVAILABLE"  # 本地权重缺失/损坏
    SCHEMA_MISMATCH = "SCHEMA_MISMATCH"  # 模型输出不合 schema
    LOW_CONFIDENCE = "LOW_CONFIDENCE"  # 低于阈值
    NO_FAMILY = "NO_FAMILY"  # 意图族无样本（ADR-022：如 WIDGET_CANCEL 族）
    STUB_FAIL = "STUB_FAIL"  # mock/测试用


@dataclass(slots=True, frozen=True)
class SlotFill:
    """单个 widget 实例的结构化槽位（一次编译/解释的产物）。"""

    intent_id: str
    instance_id: str
    slots: dict[str, object] = field(default_factory=dict)
    missing_slots: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    confidence: float = 0.0


@dataclass(slots=True, frozen=True)
class InterpretResult:
    """解释器统一输出；kind 决定下游分流。

    ``intent_ir``：ADR-032 统一中间表示（契约 intent_ir.v1 的 dict 形态），
    三层管线各路径统一产出；task_brief/trace/评测共用。
    """

    kind: str  # compiled | clarification | fallback
    instances: tuple[SlotFill, ...] = ()
    layer_used: LayerUsed = LayerUsed.RULE
    missing_slots: tuple[str, ...] = ()
    question_kind: str = ""
    reason: FallbackReason | str = ""
    confidence: float = 0.0
    evidence: tuple[str, ...] = ()
    intent_ir: dict | None = None

    @classmethod
    def fallback(cls, reason: FallbackReason | str) -> InterpretResult:
        return cls(kind="fallback", reason=reason)


