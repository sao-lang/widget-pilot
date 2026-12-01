"""T7 云端 FC 兜底测试（ADR-028 目标9 / P1）。

覆盖：cheap tier 结构化抽取、schema 校验诚实降级、D-6 不推断规格、频控、
router 第三层接线。fake gateway（真实 API 验证走 tests/realmodel）。
"""

from __future__ import annotations

import json

from packages.agent_core.types import JsonObject, Message, ModelOutput, Usage
from services.guardrails.interpreter.cloud_fc import CloudFcInterpreter
from services.guardrails.interpreter.router import InterpreterRouter
from services.guardrails.interpreter.types import LayerUsed


class _FakeGateway:
    """cheap tier 网关替身：按脚本返回信封 JSON 或纯文本。"""

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[dict] = []

    # tools 形参对齐 ModelGateway Protocol（ADR-030 新增可选参数）；替身不消费 tools，
    # 仅补齐签名以通过静态检查，运行时行为与断言保持不变。
    def complete(
        self, messages: list[Message], tier: str, stream: bool,
        tools: list[JsonObject] | None = None,
    ) -> ModelOutput:
        self.calls.append({"tier": tier, "n_messages": len(messages)})
        return ModelOutput(content=self._replies.pop(0), usage=Usage(10, 10))


def _envelope(intent: str, slots: dict, confidence: float = 0.9) -> str:
    return json.dumps({
        "intent": intent,
        "instances": [{"intent_id": intent, "slots": slots}],
        "missing_slots": [],
        "confidence": confidence,
    }, ensure_ascii=False)


def test_cloud_fc_compiles_longtail() -> None:
    """长尾句式：rule/kNN 未命中 → cheap tier 一次返回 intent+全槽位 → compiled。"""
    gw = _FakeGateway([_envelope("WIDGET_GENERATION", {"grid": "2x2", "host": "桌面"})])
    fc = CloudFcInterpreter(gateway=gw)
    result = fc.interpret("帮我整一个放桌面的小玩意儿")
    assert result.kind == "compiled"
    assert result.layer_used is LayerUsed.CLOUD
    assert result.instances[0].slots["grid"] == "2x2"
    assert gw.calls and gw.calls[0]["tier"] == "cheap"


def test_cloud_fc_invalid_json_honest_fallback() -> None:
    """非 JSON 输出 → 诚实 fallback（SCHEMA_MISMATCH），不猜。"""
    gw = _FakeGateway(["抱歉，我理解不了这个需求。"])
    fc = CloudFcInterpreter(gateway=gw)
    result = fc.interpret("随便说点什么")
    assert result.kind == "fallback"
    assert result.reason == "SCHEMA_MISMATCH"


def test_cloud_fc_rejects_unknown_intent() -> None:
    """intent 不在白名单 → SCHEMA_MISMATCH fallback（schema 硬约束）。"""
    gw = _FakeGateway([_envelope("BUY_STOCKS", {"grid": "2x2"})])
    fc = CloudFcInterpreter(gateway=gw)
    result = fc.interpret("帮我买点股票")
    assert result.kind == "fallback"
    assert result.reason == "SCHEMA_MISMATCH"


def test_cloud_fc_out_of_scope_intent() -> None:
    """OUT_OF_SCOPE 意图信封 → rejected 语义由 channel 分流（此处如实透传）。"""
    gw = _FakeGateway([_envelope("OUT_OF_SCOPE", {})])
    fc = CloudFcInterpreter(gateway=gw)
    result = fc.interpret("今天天气怎么样")
    assert result.kind == "compiled"
    assert result.instances[0].intent_id == "OUT_OF_SCOPE"


def test_cloud_fc_generation_without_grid_does_not_guess() -> None:
    """D-6 不推断：GENERATION 信封缺 grid → clarification 缺槽追问，不硬编规格。"""
    gw = _FakeGateway([_envelope("WIDGET_GENERATION", {"host": "桌面"})])
    fc = CloudFcInterpreter(gateway=gw)
    result = fc.interpret("整一个放桌面的小东西")
    assert result.kind == "clarification"
    assert "grid" in result.missing_slots


def test_cloud_fc_rate_limit() -> None:
    """频控（ADR-028 决策10）：超 max_calls_per_session 不再调云，诚实 fallback。"""
    gw = _FakeGateway([_envelope("WIDGET_GENERATION", {"grid": "2x2"}) for _ in range(3)])
    fc = CloudFcInterpreter(gateway=gw, max_calls_per_session=2)
    fields = {"session_id": "s1"}
    assert fc.interpret("描述一", (), fields).kind == "compiled"
    assert fc.interpret("描述二", (), fields).kind == "compiled"
    third = fc.interpret("描述三", (), fields)
    assert third.kind == "fallback"
    assert len(gw.calls) == 2  # 第三次未触云


def test_router_third_layer_invoked() -> None:
    """router 接线：rule/kNN 未命中 → cloud_fc 实调（不再只标注）。"""
    gw = _FakeGateway([_envelope("WIDGET_GENERATION", {"grid": "2x2"})])
    fc = CloudFcInterpreter(gateway=gw)
    router = InterpreterRouter(rule=None, local_model=None, cloud_fc=fc)
    result = router.interpret("帮我整一个放桌面的小玩意儿")
    assert result.kind == "compiled"
    assert result.layer_used is LayerUsed.CLOUD
    assert len(gw.calls) == 1


def test_router_without_cloud_fc_keeps_fallback() -> None:
    """未注入 cloud_fc（开关 off）→ 原 fallback 行为不变（诚实降级）。"""
    router = InterpreterRouter(rule=None, local_model=None)
    result = router.interpret("随便说点什么")
    assert result.kind == "fallback"
    assert result.reason == "ALL_LAYERS_FAILED"
