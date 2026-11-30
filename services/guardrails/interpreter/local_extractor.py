"""ADR-028 目标9（P2 3.3/3.4/3.6）：本地结构化抽取解释器——同 Protocol 取代 kNN。

意图 = 确定性词族级联（规则守门员快路径复用，_intent_category 单一事实源）；
槽位 = GLiNER schema 绑定实体抽取 → 确定性后处理（grid GridSpec 校验 /
槽位白名单 / 值 token 边界校验——ADR-022 防线延续）→ 置信度低于阈值弃权
（clarification，不硬猜）。后端不可用/加载失败 → LAYER_UNAVAILABLE 诚实降级。
"""
from __future__ import annotations

import logging
import re

from services.guardrails.interpreter.types import (
    FallbackReason,
    InterpretResult,
    LayerUsed,
    SlotFill,
)

logger = logging.getLogger(__name__)

__all__ = ["LocalExtractorInterpreter"]

VALID_GRIDS: frozenset[str] = frozenset({
    "2x1", "1x2", "2x2", "2x3", "2x4", "3x2", "4x2", "4x3", "4x4", "5x3",
})
"""GridSpec 封闭枚举（契约单一事实源值集）。"""

_SLOT_BY_LABEL: dict[str, str] = {
    "规格": "grid", "宿主": "host", "内容": "content", "风格": "style",
    "交互": "interaction", "结构": "structure", "数据源": "data_source",
}

_MIN_CONFIDENCE = 0.5


def _token_in_description(value: str, description: str) -> bool:
    """带边界的 token 匹配（沿 kNN review S5 纪律）：禁止 `2x2` 命中 `12x20`。"""
    return bool(re.search(
        r"(?<![0-9A-Za-z])" + re.escape(value) + r"(?![0-9A-Za-z])",
        description, re.IGNORECASE,
    ))


class LocalExtractorInterpreter:
    """本地抽取层解释器（同 Interpreter Protocol，消费方零改动替换）。"""

    def __init__(
        self, backend: object | None = None, *, min_confidence: float = _MIN_CONFIDENCE,
        model_path: str | None = None,
    ) -> None:
        self._backend = backend
        self._min_confidence = min_confidence
        self._model_path = model_path
        if backend is None:
            from services.guardrails.interpreter.gliner_backend import GlinerBackend

            self._backend = GlinerBackend(model_path)  # type: ignore[arg-type]

    def interpret(self, description: str, attachments=(), fields=None) -> InterpretResult:
        # 安全守门（职责保留在规则层）：越界/负向词表 → rejected 语义证据。
        from services.guardrails.interpreter.rule import is_out_of_scope_text

        if is_out_of_scope_text(description):
            return InterpretResult(
                kind="clarification", question_kind="intent",
                missing_slots=("intent",), layer_used=LayerUsed.LOCAL,
                evidence=("out_of_scope@local_extractor",),
            )
        try:
            if not self._backend.health():  # type: ignore[attr-defined]
                return InterpretResult(
                    kind="fallback", layer_used=LayerUsed.LOCAL,
                    reason=FallbackReason.LAYER_UNAVAILABLE,
                )
            from services.guardrails.interpreter.gliner_backend import EXTRACT_LABELS

            entities = self._backend.extract(  # type: ignore[attr-defined]
                description, list(EXTRACT_LABELS),
            )
        except Exception as exc:  # noqa: BLE001 - 推理异常诚实降级
            logger.warning("本地抽取层异常，诚实降级：%s", exc)
            return InterpretResult(
                kind="fallback", layer_used=LayerUsed.LOCAL,
                reason=FallbackReason.LAYER_UNAVAILABLE,
            )
        slots, confidence = self._post_process(description, entities)
        intent = self._intent_for(description)
        # ADR-022 ④ 沿革：修改/继续/取消无 grid 允许 compiled——规格继承目标
        # bundle/任务书（channel resolve_target 口径），不为意图族硬要槽位。
        # 置信度如实上报（3.6 弃权阈值语义只作用于 GENERATION 硬要槽位的路径，
        # 不为放行决定抬分——ADR-028 Open ③ 收口）。
        if intent in ("WIDGET_MODIFY", "WIDGET_CONTINUE", "WIDGET_CANCEL"):
            return InterpretResult(
                kind="compiled",
                instances=(SlotFill(
                    intent_id=intent, instance_id="extract-0",
                    slots=slots, confidence=confidence,
                ),),
                layer_used=LayerUsed.LOCAL,
                confidence=confidence,
                evidence=("modify_family:slots_inherited",) if confidence < self._min_confidence else (),
            )
        if confidence < self._min_confidence:
            return InterpretResult(
                kind="clarification", layer_used=LayerUsed.LOCAL,
                missing_slots=tuple(
                    key for key in ("grid",) if key not in slots
                ) or ("slot_confidence",),
                question_kind="slot", confidence=confidence,
            )
        # D-6 不推断：GENERATION 迁移/抽取后必须带 grid 才 compiled
        # （ADR-022 ④ 同款纪律；缺 grid 追问，不硬编规格）。
        if "grid" not in slots:
            return InterpretResult(
                kind="clarification", layer_used=LayerUsed.LOCAL,
                missing_slots=("grid",), question_kind="slot",
                confidence=confidence,
            )
        return InterpretResult(
            kind="compiled",
            instances=(SlotFill(
                intent_id=intent, instance_id="extract-0",
                slots=slots, confidence=confidence,
            ),),
            layer_used=LayerUsed.LOCAL,
            confidence=confidence,
        )

    def _intent_for(self, description: str) -> str:
        """意图词族级联（守门员快路径复用，不从 CLS 臆测）。"""
        from services.guardrails.interpreter.rule import _intent_category

        return _intent_category(description)

    def _post_process(
        self, description: str, entities: list[dict],
    ) -> tuple[dict[str, object], float]:
        """确定性后处理（3.4）：白名单 / GridSpec 校验 / token 边界 / 置信度。"""
        slots: dict[str, object] = {}
        scores: list[float] = []
        for entity in entities:
            label = str(entity.get("label", ""))
            key = _SLOT_BY_LABEL.get(label)
            if key is None:
                continue
            value = str(entity.get("text", "")).strip()
            score = float(entity.get("score", 0.0))
            scores.append(score)
            if not value:
                continue
            # 值必须带边界出现在描述中（ADR-022 防线 S5：禁止 `2x2` 命中 `12x20`，
            # 解码 span 与原文不符即弃用不硬塞）。
            if not _token_in_description(value, description):
                continue
            if key == "grid" and value not in VALID_GRIDS:
                continue  # 3.4：grid 不合法 GridSpec 枚举 → 丢弃不硬塞
            slots.setdefault(key, value)
        confidence = sum(scores) / len(scores) if scores else 0.0
        return slots, confidence
