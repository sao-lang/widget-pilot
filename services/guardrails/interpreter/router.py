"""意图解析统一路由（ADR-032 决策2/3/4/5）：前置校验之后的先分流、再解析。

三层管线（``InterpreterRouter`` 保留为统一接口）：
1. **复杂度路由器**（``route_complexity``）：解析之前唯一分流判定，只回答
   "能否由简易路径一次性完整解析"；COMPLEXITY_ROUTE span 留证三维理由；
2. **简易路径（关键词）**：只对 SIMPLE_PATH 做意图+槽位归约（``RuleInterpreter``
   收敛为"简单快路径 + 安全否决"）；KEYWORD_PARSE span 留证；缺槽/歧义 →
   ASK_USER 澄清重入；重入仍不通过转本地层；
3. **本地小模型路径**：SLM（0.6B–1.7B）+ 约束解码一次产完整 IntentIR，
   本地 judge 二次受约束调用打分（均分 0–1），[0.50,0.80) 降温度+简化 schema
   重试 1 次；LOCAL_PARSE / LOCAL_JUDGE / RETRY span 留证；
4. **主 LLM 最终兜底**：两路均失败（SLM 不可用 / judge 不过 / schema 失败）→
   fallback 结果带失败类别与 parse_degraded 标记交 run()（MAIN_LLM_FALLBACK
   span 由通道发射）；cloud_fc 中间层已按 ADR-032 物理删除。

任何路径都不产代码，代码生成仍唯一交 run()（ADR-024 v2 不变量）。
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, cast

from packages.agent_core.types import JsonObject, JsonValue
from packages.contracts.enums import IntentFamily, ParseLayer
from services.guardrails.interpreter.complexity import (
    ComplexityRoute,
    route_complexity,
)
from services.guardrails.interpreter.intent_ir import (
    InstanceIR,
    IntentIR,
    family_from_legacy,
    legacy_from_family,
    multi_variant,
)
from services.guardrails.interpreter.local_slm import (
    ACCEPT_THRESHOLD,
    RETRY_THRESHOLD,
    LocalSlmInterpreter,
)
from services.guardrails.interpreter.types import InterpretResult, LayerUsed, SlotFill

logger = logging.getLogger(__name__)

SpanFactory = Callable[..., AbstractContextManager[Any]]
"""span 工厂：(node, session_id, **attrs) -> 上下文管理器；None=no-op。"""


def _null_span(node: str, session_id: str = "", **attrs: object) -> AbstractContextManager[Any]:
    """无追踪装配的 no-op span（观测缺失不阻断业务，不编造归属）。"""
    del node, session_id, attrs
    return contextlib.nullcontext()


def _str_list(obj: JsonObject, key: str) -> list[str]:
    """JsonObject 取 string 列表（pyright 收窄；运行时形状守门不变）。"""
    raw = obj.get(key)
    if not isinstance(raw, list):
        return []
    return [str(m) for m in raw if m is not None]


def _slot_dict(item: JsonObject) -> dict[str, object]:
    """实例 slots 收窄（模型输出守门后转 SlotFill 形态）。"""
    raw = item.get("slots")
    return dict(raw) if isinstance(raw, dict) else {}


def _missing_list(item: JsonObject) -> tuple[str, ...]:
    """实例 missing_slots 收窄。"""
    raw = item.get("missing_slots")
    if not isinstance(raw, list):
        return ()
    return tuple(str(m) for m in raw if isinstance(m, (str, int, float)))


def _family(value: str) -> IntentFamily | None:
    try:
        return IntentFamily(value)
    except ValueError:
        return None


def intent_ir_from_result(
    result: InterpretResult, *, layer: ParseLayer, retries: int = 0,
    score: float | None = None,
) -> IntentIR:
    """InterpretResult → IntentIR（关键词路径 / 通道澄清的统一出口）。"""
    if result.kind == "fallback":
        return IntentIR(
            intent=IntentFamily.CLARIFY,
            layer_used=ParseLayer.MAIN_LLM,
            evidence=("parse_degraded", str(result.reason)),
        )
    out_of_scope = any(str(e).startswith("out_of_scope") for e in result.evidence)
    if result.kind == "clarification" and out_of_scope:
        return IntentIR(
            intent=IntentFamily.OUT_OF_SCOPE,
            slots={},
            evidence=tuple(result.evidence),
            layer_used=layer, retries=retries, score=score,
        )
    if result.kind == "clarification":
        return IntentIR(
            intent=IntentFamily.CLARIFY,
            slots={},
            missing_slots=tuple(result.missing_slots),
            evidence=tuple(result.evidence),
            layer_used=layer, retries=retries, score=score,
            clarification_needed={
                "question_kind": result.question_kind,
                "missing_slots": list(result.missing_slots),
            },
        )
    instances = tuple(
        InstanceIR(
            instance_id=inst.instance_id,
            slots=dict(cast("dict[str, JsonValue]", inst.slots)),
            missing_slots=tuple(inst.missing_slots),
        )
        for inst in result.instances
    )
    first_intent = (
        result.instances[0].intent_id if result.instances else "WIDGET_GENERATION"
    )
    family = multi_variant(family_from_legacy(first_intent), len(instances))
    merged_slots: dict[str, JsonValue] = {}
    for inst in result.instances:
        for key, value in inst.slots.items():
            merged_slots.setdefault(key, cast(JsonValue, value))
    return IntentIR(
        intent=family,
        instances=instances,
        slots=dict(merged_slots),
        missing_slots=tuple(result.missing_slots),
        evidence=tuple(result.evidence),
        layer_used=layer, retries=retries, score=score,
    )


class InterpreterRouter:
    """三层解析管线统一接口（ADR-032）；cloud_fc 中间层已物理删除。"""

    def __init__(
        self, *, rule=None, slm: LocalSlmInterpreter | None = None,
        threshold: float = 0.8, span_factory: SpanFactory | None = None,
    ) -> None:
        self._rule = rule
        self._slm = slm
        self.threshold = threshold
        self._span = span_factory or _null_span
        # 最终路由结论（可观测；供通道/评测读取）
        self.last_route: str = ""
        self.last_route_reasons: tuple[str, ...] = ()
        self._last_clarification: InterpretResult | None = None
        self.failure_category: str = ""

    # ── 对外主入口 ────────────────────────────────────────────────────
    def interpret(self, description: str, attachments=(), fields=None) -> InterpretResult:
        fields = fields or {}
        session_id = str(fields.get("session_id") or "")
        reentry = bool(str(fields.get("clarification_answer") or "").strip())
        self._last_clarification = None
        self.failure_category = ""

        route_t0 = time.monotonic()
        verdict = route_complexity(description, attachments, fields)
        route_ms = int((time.monotonic() - route_t0) * 1000)
        self.last_route = verdict.route.value
        self.last_route_reasons = verdict.reasons
        with self._span(
            "COMPLEXITY_ROUTE", session_id,
            route=verdict.route.value, reasons=list(verdict.reasons),
            latency_ms=route_ms, description_head=description[:60],
        ):
            pass

        # 简易路径：关键词解析（重入不通过 → 转本地层）
        if verdict.route is ComplexityRoute.SIMPLE_PATH:
            result = self._keyword_parse(description, attachments, fields, session_id)
            if result is not None:
                return result
            clarification = self._last_clarification
            if clarification is not None:
                evidence = tuple(clarification.evidence)
                if any(str(e).startswith("out_of_scope") for e in evidence):
                    # 安全否决：拒绝类不进任何模型（I14）
                    return dataclasses.replace(
                        clarification,
                        intent_ir=intent_ir_from_result(
                            clarification, layer=ParseLayer.KEYWORD,
                        ).to_dict(),
                    )
                if not reentry:
                    # 首轮缺槽/歧义 → ASK_USER 澄清（重入后仍不通过才转本地层）
                    return dataclasses.replace(
                        clarification,
                        intent_ir=intent_ir_from_result(
                            clarification, layer=ParseLayer.KEYWORD,
                        ).to_dict(),
                    )

        # 本地小模型路径（LOCAL 直入；SIMPLE 澄清重入仍不通过也落本层）。
        # 三维理由转解析提示：只透传影响意图族选择的信号（实例数/目标确定性）；
        # 槽位级理由（grid 缺失）不进提示——会诱导小模型把生成误判成取消/澄清。
        family_hints = [
            reason for reason in verdict.reasons
            if reason.startswith(("instance_count", "target:"))
        ]
        local = self._local_parse(description, session_id, hints=family_hints)
        if local is not None:
            return local
        # 两路均失败 → 主 LLM 最终兜底（fallback 交 run()；MAIN_LLM_FALLBACK 由通道发射）
        return InterpretResult(
            kind="fallback", layer_used=LayerUsed.MAIN_LLM,
            reason=self.failure_category or "ALL_LAYERS_FAILED",
            evidence=("parse_degraded",),
        )

    # ── 第 1 层：关键词快路径 ────────────────────────────────────────
    def _keyword_parse(self, description: str, attachments, fields, session_id: str):
        if self._rule is None:
            return None
        t0 = time.monotonic()
        result = self._rule.interpret(description, attachments, fields)
        latency_ms = int((time.monotonic() - t0) * 1000)
        with self._span(
            "KEYWORD_PARSE", session_id,
            hit=result.kind == "compiled", intent=(
                result.instances[0].intent_id if result.instances else ""
            ),
            missing_slots=list(result.missing_slots),
            question_kind=result.question_kind, latency_ms=latency_ms,
        ):
            pass
        if result.kind == "compiled":
            return dataclasses.replace(
                result,
                intent_ir=intent_ir_from_result(result, layer=ParseLayer.KEYWORD).to_dict(),
            )
        self._last_clarification = result
        return None  # 澄清/安全否决交由 interpret 决定去留

    # ── 第 2 层：本地小模型 + judge + 重试 ───────────────────────────
    def _local_parse(self, description: str, session_id: str,
                     hints: list[str] | None = None):
        slm = self._slm
        if slm is None:
            self.failure_category = "LOCAL_LAYER_UNCONFIGURED"
            return None
        backend = slm.backend
        if not backend.available:
            self.failure_category = f"LOCAL_LAYER_UNAVAILABLE:{backend.unavailable_reason}"
            with self._span(
                "LOCAL_PARSE", session_id,
                status="unavailable", reason=backend.unavailable_reason,
                latency_ms=0,
            ):
                pass
            return None
        parsed = slm.parse(description, simplified=False, hints=hints)
        with self._span(
            "LOCAL_PARSE", session_id, layer="local", intent=(
                str(parsed.get("intent")) if parsed else ""
            ),
            instances=len(cast("list[JsonObject]", parsed["instances"])) if parsed else 0,
            backend_latency_ms=backend.last_latency_ms(),
            status="ok" if parsed else "schema_mismatch",
        ):
            pass
        if parsed is None:
            self.failure_category = "LOCAL_SCHEMA_MISMATCH"
            return None

        retries = 0
        parse_json = json.dumps(parsed, ensure_ascii=False)
        score, dims = self._judge(slm, description, parse_json, session_id)
        if score is not None and RETRY_THRESHOLD <= score < ACCEPT_THRESHOLD:
            # 重试 1 次：降温度 + 简化 schema（ADR-032 拍板）
            retry_t0 = time.monotonic()
            parsed_retry = slm.parse(description, simplified=True)
            retry_ms = int((time.monotonic() - retry_t0) * 1000)
            next_score, next_dims = (None, {})
            if parsed_retry is not None:
                next_score, next_dims = self._judge(
                    slm,
                    description,
                    json.dumps(parsed_retry, ensure_ascii=False), session_id,
                )
            with self._span(
                "RETRY", session_id, attempt=1,
                strategy="lower-temperature+simplified-schema",
                prev_score=round(score, 3) if score is not None else None,
                new_score=round(next_score, 3) if next_score is not None else None,
                latency_ms=retry_ms,
            ):
                pass
            if next_score is not None:
                retries = 1
                parsed = parsed_retry
                score, dims = next_score, next_dims

        if score is None or score < ACCEPT_THRESHOLD:
            self.failure_category = (
                f"LOCAL_JUDGE_BELOW_THRESHOLD:{score if score is not None else 'judge-unavailable'}"
            )
            return None
        if parsed is None:  # 理论不可达（score 判定前已守门）；显式窄化
            self.failure_category = "LOCAL_SCHEMA_MISMATCH"
            return None
        return self._to_result(parsed, score, dims, retries)

    def _judge(self, slm, description: str, parse_json: str, session_id: str):
        t0 = time.monotonic()
        outcome = slm.judge(description, parse_json)
        latency_ms = int((time.monotonic() - t0) * 1000)
        if outcome is None:
            with self._span(
                "LOCAL_JUDGE", session_id, status="failed",
                latency_ms=latency_ms,
            ):
                pass
            return None, {}
        score, dims = outcome
        with self._span(
            "LOCAL_JUDGE", session_id, passed=score >= ACCEPT_THRESHOLD,
            score=round(score, 3), dims={k: round(v, 3) for k, v in dims.items()},
            latency_ms=latency_ms,
        ):
            pass
        return score, dims

    def _to_result(self, parsed: JsonObject, score: float, dims: JsonObject,
                   retries: int) -> InterpretResult:
        """受约束解析 dict → InterpretResult（legacy intent_id 供通道分支消费）。"""
        family = _family(str(parsed["intent"]))
        if family is None:
            return InterpretResult.fallback("SCHEMA_MISMATCH")
        missing = tuple(_str_list(parsed, "missing_slots"))
        att_refs = tuple(_str_list(parsed, "attachment_refs"))
        judge_evidence = f"judge_dims:{json.dumps(dims, ensure_ascii=False)}"
        if family is IntentFamily.OUT_OF_SCOPE:
            return InterpretResult(
                kind="clarification", question_kind="intent",
                missing_slots=("intent",), layer_used=LayerUsed.LOCAL,
                evidence=("out_of_scope:local_slm",),
                intent_ir=IntentIR(
                    intent=IntentFamily.OUT_OF_SCOPE, layer_used=ParseLayer.LOCAL_SLM,
                    score=score, retries=retries,
                    evidence=("out_of_scope:local_slm", judge_evidence),
                ).to_dict(),
            )
        if family is IntentFamily.CLARIFY:
            return InterpretResult(
                kind="clarification", question_kind="slot",
                missing_slots=missing or ("intent",), layer_used=LayerUsed.LOCAL,
                intent_ir=IntentIR(
                    intent=IntentFamily.CLARIFY, layer_used=ParseLayer.LOCAL_SLM,
                    score=score, retries=retries, missing_slots=missing,
                    clarification_needed={"question_kind": "slot",
                                          "missing_slots": list(missing)},
                ).to_dict(),
            )
        raw_raw = parsed.get("instances")
        raw_instances = [
            item for item in (raw_raw if isinstance(raw_raw, list) else [])
            if isinstance(item, dict)
        ]
        instances = tuple(
            SlotFill(
                intent_id=legacy_from_family(family),
                instance_id=f"slm:{i}",
                slots=_slot_dict(item),
                missing_slots=_missing_list(item),
                evidence=(f"judge_score:{score:.2f}",),
                confidence=score,
            )
            for i, item in enumerate(raw_instances)
        )
        ir = IntentIR(
            intent=family,
            instances=tuple(
                InstanceIR(
                    instance_id=f"slm:{i}",
                    slots=cast("dict[str, JsonValue]", _slot_dict(item)),
                    missing_slots=_missing_list(item),
                )
                for i, item in enumerate(raw_instances)
            ),
            missing_slots=missing,
            attachment_refs=att_refs,
            score=score, layer_used=ParseLayer.LOCAL_SLM, retries=retries,
            evidence=(judge_evidence,),
        )
        if missing and family in (IntentFamily.GENERATE_SINGLE, IntentFamily.GENERATE_MULTI):
            # D-6 不推断：生成族缺槽转澄清追问（与关键词路径同语义）
            return InterpretResult(
                kind="clarification", question_kind="slot", missing_slots=missing,
                layer_used=LayerUsed.LOCAL, intent_ir=ir.to_dict(),
                confidence=score,
            )
        return InterpretResult(
            kind="compiled", instances=instances, layer_used=LayerUsed.LOCAL,
            missing_slots=missing, confidence=score, intent_ir=ir.to_dict(),
            evidence=(f"judge_score:{score:.2f}",),
        )


__all__ = ["InterpreterRouter", "intent_ir_from_result"]
