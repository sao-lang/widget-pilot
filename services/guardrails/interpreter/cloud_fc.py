"""ADR-028 目标9（P1）：云端 FC 兜底解释器——cheap tier 结构化抽取。

三层降级链的第三层：rule（守门员）→ local extractor → cloud FC。解析不出/
低置信时调便宜小模型一次返回 intent+全槽位+缺槽，非"扔原文给主 LLM"。
复用 gateway cheap tier（熔断/降级/计费/追踪全继承），不另起客户端；
兜底仅触发式 + 频控（ADR-028 决策10）。

ADR-030：抽取结果优先走**原生 function calling**（submit_intent tool，
非流式 tool_calls 解析）——网关签名含 tools 参数即启用；旧网关/测试替身
（签名无 tools）鸭子探测回落 JSON 信封文本解析，双通道同 schema 校验，
零破坏。"0-LLM"语义（ADR-028 修订）：指不调**云端大模型 API** 的路径；
本层即云端，落 here 属解析兜底而非 0-LLM 链路，账目经 gateway 照常落 cheap tier。
"""
from __future__ import annotations

import inspect
import json
import logging
import re

from packages.agent_core.injection import ModelGateway
from packages.agent_core.types import Message, ModelOutput
from services.guardrails.interpreter.types import (
    FallbackReason,
    InterpretResult,
    LayerUsed,
    SlotFill,
)

logger = logging.getLogger(__name__)

__all__ = ["CloudFcInterpreter"]

VALID_INTENTS: frozenset[str] = frozenset({
    "WIDGET_GENERATION", "WIDGET_MODIFY", "WIDGET_CONTINUE",
    "WIDGET_CANCEL", "SESSION_QUERY", "OUT_OF_SCOPE",
})
"""意图白名单（schema 硬约束）：信封外意图一律 SCHEMA_MISMATCH。"""

_ALLOWED_SLOT_KEYS: frozenset[str] = frozenset({
    "grid", "host", "widget_type", "content", "style", "interaction",
    "structure", "data", "spec", "data_source",
})
"""槽位键白名单（防模型注入任意槽位键）。"""

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")

_EXTRACT_TOOL_NAME = "submit_intent"

_EXTRACT_TOOL: dict = {
    "type": "function",
    "function": {
        "name": _EXTRACT_TOOL_NAME,
        "description": "提交控件意图解析结果（唯一出口；与控件生成无关用 OUT_OF_SCOPE）",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["intent", "confidence"],
            "properties": {
                "intent": {
                    "type": "string",
                    "enum": sorted(VALID_INTENTS),
                },
                "instances": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["intent_id", "slots"],
                        "properties": {
                            "intent_id": {"type": "string"},
                            "slots": {"type": "object"},
                        },
                    },
                },
                "missing_slots": {"type": "array", "items": {"type": "string"}},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
    },
}

_SYSTEM_CONTRACT = (
    "你是控件生成意图解析器。必须调用 submit_intent 工具提交解析结果，"
    "不要输出正文。规则：解析不出的槽位不要编造（缺 grid 就写进 missing_slots）；"
    "与控件生成无关的请求 intent=OUT_OF_SCOPE；confidence 为 0-1 的置信度。"
)


class CloudFcInterpreter:
    """云端 FC 兜底（同 Interpreter Protocol）：cheap tier 一次结构化抽取。"""

    _MAX_TRACKED_SESSIONS = 1024
    """频控表容量上限：超限淘汰最早记录（防长驻进程无界增长）。"""

    def __init__(
        self, gateway: ModelGateway, *, max_calls_per_session: int = 5,
    ) -> None:
        self._gateway = gateway
        self._max_calls = max_calls_per_session
        self._call_counts: dict[str, int] = {}

    def _acquire_slot(self, session_key: str) -> bool:
        """占用一次调用额度；超限返回 False（不调云）。"""
        used = self._call_counts.get(session_key, 0)
        if used >= self._max_calls:
            return False
        if (len(self._call_counts) >= self._MAX_TRACKED_SESSIONS
                and session_key not in self._call_counts):
            oldest = next(iter(self._call_counts))
            self._call_counts.pop(oldest)
        self._call_counts[session_key] = used + 1
        return True

    def _refund_slot(self, session_key: str) -> None:
        """gateway 调用失败退还额度（失败不消耗预算，重试仍可用）。"""
        remaining = self._call_counts.get(session_key, 0) - 1
        if remaining <= 0:
            self._call_counts.pop(session_key, None)
        else:
            self._call_counts[session_key] = remaining

    def _gateway_supports_tools(self) -> bool:
        """鸭子探测：网关 complete 签名含 tools 参数才走原生 FC（ADR-030）。

        旧实现/测试替身（ModelGateway 修订前签名）自动回落 JSON 信封文本
        解析——双通道同 schema 校验，存量零破坏。
        """
        try:
            params = inspect.signature(self._gateway.complete).parameters
        except (TypeError, ValueError):
            return False
        return "tools" in params

    def interpret(self, description: str, attachments=(), fields=None) -> InterpretResult:
        fields = fields or {}
        session_key = str(fields.get("session_id") or "_global")
        if not self._acquire_slot(session_key):
            logger.info("cloud FC 频控达上限（session=%s），诚实降级", session_key)
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason="RATE_LIMITED", confidence=0.0,
            )
        messages = [
            Message("system", _SYSTEM_CONTRACT),
            Message("user", description),
        ]
        try:
            if self._gateway_supports_tools():
                output: ModelOutput = self._gateway.complete(
                    messages, tier="cheap", stream=False,
                    tools=[_EXTRACT_TOOL],
                )
            else:
                output = self._gateway.complete(messages, tier="cheap", stream=False)
        except Exception as exc:  # noqa: BLE001 - 调云失败退额度+诚实降级
            self._refund_slot(session_key)
            logger.warning("cloud FC gateway 调用失败（session=%s）：%s", session_key, exc)
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.LAYER_UNAVAILABLE,
            )
        # ADR-030：原生 tool_calls 优先（submit_intent 唯一出口）；为空回落
        # 文本信封解析（旧网关/模型未调用工具时——同 schema 校验不双标）。
        if output.tool_calls:
            return self._parse_tool_call(output.tool_calls[0])
        return self._parse_envelope(str(output.content or ""))

    def _parse_tool_call(self, call: dict) -> InterpretResult:
        """tool_calls[0] → function.arguments JSON → 同一套信封校验。"""
        function = call.get("function")
        args_raw = function.get("arguments") if isinstance(function, dict) else ""
        name = str(function.get("name") or "") if isinstance(function, dict) else ""
        if name != _EXTRACT_TOOL_NAME:
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.SCHEMA_MISMATCH,
            )
        try:
            data = json.loads(args_raw) if isinstance(args_raw, str) else None
        except Exception as exc:  # noqa: BLE001 - arguments 非 JSON 诚实降级
            logger.info("cloud FC tool arguments 解析失败：%s", exc)
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.SCHEMA_MISMATCH,
            )
        if not isinstance(data, dict):
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.SCHEMA_MISMATCH,
            )
        return self._parse_envelope_dict(data)

    def _parse_envelope(self, content: str) -> InterpretResult:
        """文本信封解析 + schema 校验（非法不猜，诚实降级）。"""
        stripped = _FENCE_RE.sub("", content.strip()).strip()
        try:
            data = json.loads(stripped)
        except Exception as exc:  # noqa: BLE001 - 非 JSON 诚实降级
            logger.info("cloud FC 信封解析失败：%s", exc)
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.SCHEMA_MISMATCH,
            )
        if not isinstance(data, dict):
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.SCHEMA_MISMATCH,
            )
        return self._parse_envelope_dict(data)

    def _parse_envelope_dict(self, data: dict) -> InterpretResult:
        """信封 dict 的统一 schema 校验（文本信封与 tool_calls 两通道共用）。"""
        intent = str(data.get("intent") or "")
        if intent not in VALID_INTENTS:
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.SCHEMA_MISMATCH,
            )
        confidence = data.get("confidence")
        confidence = float(confidence) if isinstance(confidence, (int, float)) else 0.0
        missing = tuple(
            str(m) for m in data.get("missing_slots", []) if isinstance(m, str)
        )
        instances_raw = data.get("instances")
        instances: list[SlotFill] = []
        if intent == "OUT_OF_SCOPE":
            instances.append(SlotFill(
                intent_id="OUT_OF_SCOPE", instance_id="fc-0",
                confidence=confidence,
                evidence=("cloud_fc:out_of_scope",),
            ))
        elif isinstance(instances_raw, list):
            for i, item in enumerate(instances_raw):
                if not isinstance(item, dict):
                    continue
                raw_slots = item.get("slots")
                slots = {
                    str(k): v for k, v in raw_slots.items()
                    if isinstance(k, str) and k in _ALLOWED_SLOT_KEYS and v not in ("", None)
                } if isinstance(raw_slots, dict) else {}
                # D-6 不推断：GENERATION 缺 grid 不硬编——转缺槽追问。
                if intent == "WIDGET_GENERATION" and "grid" not in slots and "grid" not in missing:
                    missing = (*missing, "grid")
                instances.append(SlotFill(
                    intent_id=str(item.get("intent_id") or intent),
                    instance_id=f"fc-{i}",
                    slots=slots,
                    confidence=confidence,
                ))
        if intent == "OUT_OF_SCOPE":
            return InterpretResult(
                kind="compiled", instances=tuple(instances),
                layer_used=LayerUsed.CLOUD, confidence=confidence,
                evidence=("out_of_scope:cloud_fc",),
            )
        if missing:
            return InterpretResult(
                kind="clarification", layer_used=LayerUsed.CLOUD,
                missing_slots=missing, question_kind="slot",
                confidence=confidence,
            )
        if not instances:
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.CLOUD,
                reason=FallbackReason.SCHEMA_MISMATCH,
            )
        return InterpretResult(
            kind="compiled", instances=tuple(instances),
            layer_used=LayerUsed.CLOUD, confidence=confidence,
        )
