"""三层解释器路由（ADR-013/ADR-022）：规则 → 本地小模型 → 云端兜底。

严格单向降级，禁止「云端失败再回编译」；本地层不算 LLM（U-3）。
分流演进（ADR-022）：rule clarification 只对**拒绝类**短路——
- 带 out_of_scope 证据：短路（拒绝类不进任何模型，I14）；
- 其余 clarification（缺 grid / 长尾句式解析不出）：进本地 kNN，命中（≥阈值）
  迁移槽位 → compiled，未命中返回 rule 原 clarification（追问/由调用方分流
  LLM 兜底）。误命中防线：闲聊句无 grid token，GENERATION 迁移不出 grid 恒
  fallback（local_model 的 token 边界校验 + D-6 不推断规格）。
"""
from __future__ import annotations

import logging

from services.guardrails.interpreter.types import InterpretResult, LayerUsed

logger = logging.getLogger(__name__)


class InterpreterRouter:
    """按层调用解释器；rule=None 表示规则层不可用（测试/降级场景）。"""

    def __init__(
        self, *, rule=None, local_model=None, threshold: float = 0.8,
        cloud_fc=None,
    ) -> None:
        self._rule = rule
        self._local = local_model
        self._cloud_fc = cloud_fc
        self.threshold = threshold

    def interpret(self, description: str, attachments=(), fields=None) -> InterpretResult:
        # 第 1 层：规则（零模型）
        if self._rule is not None:
            result = self._rule.interpret(description, attachments, fields)
            if result.kind == "compiled" and result.confidence >= self.threshold:
                return result
            if result.kind == "clarification":
                # ADR-022 分流：只有拒绝类短路；其余交本地 kNN 兜底长尾句式。
                if any(str(e).startswith("out_of_scope") for e in result.evidence):
                    return result
                if self._local is not None:
                    local = self._local.interpret(description, attachments, fields)
                    if local.kind == "compiled":
                        return local
                    # 未命中 → 保持 rule 追问（不落 cloud：缺槽位是反问场景，
                    # 云端 LLM 兜底由调用方按 clarification 分流语义决定）。
                return result

        # 第 2 层：本地小模型（不出本机，不算 LLM）；rule 未注入时直接进本层
        if self._local is not None:
            result = self._local.interpret(description, attachments, fields)
            if result.kind == "compiled":
                return result

        # 第 3 层：云端 FC 兜底（ADR-028 目标9）：cheap tier 结构化抽取，
        # schema 硬约束 + 频控内聚在 CloudFcInterpreter；未注入（开关 off）
        # 保持原 fallback（诚实降级，不造假）。
        if self._cloud_fc is not None:
            fc_result = self._cloud_fc.interpret(description, attachments, fields)
            if fc_result.kind in ("compiled", "clarification"):
                return fc_result
        logger.info("解释器三层均未命中，落云端兜底（layer_used=cloud）")
        return InterpretResult(kind="fallback", layer_used=LayerUsed.CLOUD,
                               reason="ALL_LAYERS_FAILED")


__all__ = ["InterpreterRouter"]
