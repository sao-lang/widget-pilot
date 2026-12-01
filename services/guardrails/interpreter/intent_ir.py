"""IntentIR 统一中间表示（ADR-032 决策6）。

契约资产 = packages/contracts/intent_ir.schema.json（intent_ir.v1）；本模块是
其运行时镜像 + 三条路径（关键词/本地 SLM/主 LLM 兜底）的统一出口。所有路径
产同结构 IntentIR，落 task_brief 并经 render_interp_context 拼进 prompt；
任何路径都不产代码，代码生成仍唯一交 run()（ADR-024 v2 不变量）。

意图族单一事实源 = contracts IntentFamily 枚举（10 族）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import cast

from packages.agent_core.types import JsonObject, JsonValue
from packages.contracts.enums import IntentFamily, ParseLayer

INTENT_IR_VERSION = "intent_ir.v1"

# 旧内部 IntentCategory（guardrails.types，ADR-024 时代）→ 新意图族映射：
# 旧词表判定（rule 层内部沿用）与新族对外出口的桥；MULTI 变体由实例数决定。
_LEGACY_TO_FAMILY: dict[str, IntentFamily] = {
    "WIDGET_GENERATION": IntentFamily.GENERATE_SINGLE,
    "WIDGET_MODIFY": IntentFamily.MODIFY_SINGLE,
    "WIDGET_CONTINUE": IntentFamily.CONTINUE_SINGLE,
    "WIDGET_CANCEL": IntentFamily.CANCEL_TASK,
    "SESSION_QUERY": IntentFamily.SESSION_QUERY,
    "OUT_OF_SCOPE": IntentFamily.OUT_OF_SCOPE,
    "CLARIFICATION_ANSWER": IntentFamily.CLARIFY,
}

_FAMILY_TO_LEGACY: dict[IntentFamily, str] = {
    IntentFamily.GENERATE_SINGLE: "WIDGET_GENERATION",
    IntentFamily.GENERATE_MULTI: "WIDGET_GENERATION",
    IntentFamily.MODIFY_SINGLE: "WIDGET_MODIFY",
    IntentFamily.MODIFY_MULTI: "WIDGET_MODIFY",
    IntentFamily.CONTINUE_SINGLE: "WIDGET_CONTINUE",
    IntentFamily.CONTINUE_MULTI: "WIDGET_CONTINUE",
    IntentFamily.CANCEL_TASK: "WIDGET_CANCEL",
    IntentFamily.SESSION_QUERY: "SESSION_QUERY",
    IntentFamily.OUT_OF_SCOPE: "OUT_OF_SCOPE",
    IntentFamily.CLARIFY: "CLARIFICATION_ANSWER",
}


def family_from_legacy(legacy_intent: str) -> IntentFamily:
    """旧内部意图值 → 意图族（未知值按 GENERATE_SINGLE 归一，不抛）。"""
    return _LEGACY_TO_FAMILY.get(legacy_intent, IntentFamily.GENERATE_SINGLE)


def legacy_from_family(family: IntentFamily) -> str:
    """意图族 → 旧内部意图值（validate_chain route_log / 旧分支消费面兼容）。"""
    return _FAMILY_TO_LEGACY.get(family, "WIDGET_GENERATION")


def multi_variant(family: IntentFamily, n_instances: int) -> IntentFamily:
    """按实例数把 SINGLE 族升为 MULTI 族（非单实例族原样返回）。"""
    if n_instances <= 1:
        return family
    return {
        IntentFamily.GENERATE_SINGLE: IntentFamily.GENERATE_MULTI,
        IntentFamily.MODIFY_SINGLE: IntentFamily.MODIFY_MULTI,
        IntentFamily.CONTINUE_SINGLE: IntentFamily.CONTINUE_MULTI,
    }.get(family, family)


@dataclass(slots=True)
class InstanceIR:
    """单实例目标引用与槽位（多任务 instances[] 元素）。"""

    instance_id: str
    slots: dict[str, JsonValue] = field(default_factory=dict)
    missing_slots: tuple[str, ...] = ()
    target_ref: JsonObject | None = None

    def to_dict(self) -> JsonObject:
        out: JsonObject = {"instance_id": self.instance_id}
        if self.target_ref is not None:
            out["target_ref"] = cast(JsonValue, self.target_ref)
        out["slots"] = cast(JsonValue, self.slots)
        out["missing_slots"] = [str(m) for m in self.missing_slots]
        return out


@dataclass(slots=True)
class IntentIR:
    """三条解析路径的统一出口（同结构；契约 schema 见 intent_ir.schema.json）。"""

    intent: IntentFamily
    instances: tuple[InstanceIR, ...] = ()
    target_ref: JsonObject | None = None
    attachment_refs: tuple[str, ...] = ()
    slots: dict[str, JsonValue] = field(default_factory=dict)
    missing_slots: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    score: float | None = None
    layer_used: ParseLayer = ParseLayer.KEYWORD
    retries: int = 0
    clarification_needed: JsonObject | None = None

    def to_dict(self) -> JsonObject:
        """契约形态 dict（key 集合与 intent_ir.schema.json 一致）。"""
        out: JsonObject = {
            "version": INTENT_IR_VERSION,
            "intent": self.intent.value,
            "instances": [inst.to_dict() for inst in self.instances],
            "slots": cast(JsonValue, self.slots),
            "missing_slots": [str(m) for m in self.missing_slots],
            "evidence": [str(e) for e in self.evidence],
            "layer_used": self.layer_used.value,
            "retries": self.retries,
        }
        if self.target_ref is not None:
            out["target_ref"] = cast(JsonValue, self.target_ref)
        if self.attachment_refs:
            out["attachment_refs"] = [str(a) for a in self.attachment_refs]
        if self.score is not None:
            out["score"] = float(self.score)
        if self.clarification_needed is not None:
            out["clarification_needed"] = cast(JsonValue, self.clarification_needed)
        return out

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: JsonObject) -> IntentIR:
        """契约 dict → IntentIR；非法意图族/层标记抛 ValueError（fail-fast）。"""
        intent_raw = str(data.get("intent", ""))
        try:
            intent = IntentFamily(intent_raw)
        except ValueError as exc:
            raise ValueError(f"IntentIR intent 非法: {intent_raw!r}") from exc
        layer_raw = str(data.get("layer_used", ParseLayer.KEYWORD.value))
        try:
            layer = ParseLayer(layer_raw)
        except ValueError as exc:
            raise ValueError(f"IntentIR layer_used 非法: {layer_raw!r}") from exc
        instances: list[InstanceIR] = []
        raw_instances = data.get("instances")
        if isinstance(raw_instances, list):
            for i, item in enumerate(raw_instances):
                if not isinstance(item, dict):
                    continue
                slots_raw = item.get("slots")
                instances.append(InstanceIR(
                    instance_id=str(item.get("instance_id", f"i:{i}")),
                    slots=dict(cast(dict[str, JsonValue], slots_raw)) if isinstance(slots_raw, dict) else {},
                    missing_slots=(
                        tuple(str(m) for m in ms_raw if isinstance(m, (str, int, float)))
                        if isinstance(ms_raw := item.get("missing_slots"), list) else ()
                    ),
                    target_ref=(
                        dict(cast(dict[str, JsonValue], item["target_ref"]))
                        if isinstance(item.get("target_ref"), dict) else None
                    ),
                ))
        score_raw = data.get("score")
        target_raw = data.get("target_ref")
        clarify_raw = data.get("clarification_needed")
        att_raw = data.get("attachment_refs")
        slots_raw = data.get("slots")
        missing_raw = data.get("missing_slots")
        evidence_raw = data.get("evidence")
        return cls(
            intent=intent,
            instances=tuple(instances),
            target_ref=dict(cast(dict[str, JsonValue], target_raw)) if isinstance(target_raw, dict) else None,
            attachment_refs=(
                tuple(str(a) for a in att_raw if isinstance(a, (str, int, float)))
                if isinstance(att_raw, list) else ()
            ),
            slots=dict(cast(dict[str, JsonValue], slots_raw))
            if isinstance(slots_raw, dict) else {},
            missing_slots=(
                tuple(str(m) for m in missing_raw if isinstance(m, (str, int, float)))
                if isinstance(missing_raw, list) else ()
            ),
            evidence=(
                tuple(str(e) for e in evidence_raw if isinstance(e, (str, int, float)))
                if isinstance(evidence_raw, list) else ()
            ),
            score=float(score_raw) if isinstance(score_raw, (int, float)) else None,
            layer_used=layer,
            retries=int(retries_raw) if isinstance(retries_raw := data.get("retries"), (int, float)) else 0,
            clarification_needed=(
                dict(cast(dict[str, JsonValue], clarify_raw))
                if isinstance(clarify_raw, dict) else None
            ),
        )


__all__ = [
    "INTENT_IR_VERSION",
    "InstanceIR",
    "IntentIR",
    "family_from_legacy",
    "legacy_from_family",
    "multi_variant",
]
