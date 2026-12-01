"""Dispatcher 扇出门测试的脚本化通道 runner 替身（ADR-033；tests/support 显式注入）。

ADR-033 后扇出门消费 IntentIR（解析前移）——dispatcher 级扇出管线测试注入本
替身充当确定性通道（按脚本返回 prepared + 指定 IntentIR），聚焦规划/扇出/
fan-in 编排语义；通道本体语义由 channel/interpreter 单测覆盖。
"""
from __future__ import annotations

from typing import Any

from packages.agent_core.types import JsonObject


def scripted_channel_runner(
    intent_ir: JsonObject,
    *,
    branch: str = "prepared",
    parse_route: str = "LOCAL_MODEL_PATH",
) -> Any:
    """构造确定性通道 runner 替身：恒返回 scripted ChannelResult。

    ``intent_ir`` 直接进 ``interp_context["intent_ir"]``（ADR-033 扇出门消费点）；
    ``branch=prepared``（默认）→ state=None 走扇出门 + run()；
    其余分支值（clarification/rejected）由调用方按需构造。
    """
    def runner(inp: object, session_id: str, run_id: str) -> dict[str, object]:
        return {
            "branch": branch,
            "interp_context": {
                "task_type": "create",
                "intent_id": "",
                "description": str(getattr(inp, "text", "")),
                "intent_ir": dict(intent_ir),
                "parse_route": parse_route,
            },
            "missing_slots": [],
            "question_kind": "",
            "generation_path": "llm-prepared",
            "reason": "",
            "target_choices": None,
            "session_items": None,
            "intent_ir": dict(intent_ir),
            "parse_route": parse_route,
        }

    return runner


def multi_ir(intent: str = "GENERATE_MULTI", n: int = 2) -> JsonObject:
    """构造 MULTI 族 IntentIR（instances=n）。"""
    return {
        "intent": intent,
        "instances": [{"slots": {}, "missing_slots": []} for _ in range(n)],
        "slots": {},
        "missing_slots": [],
        "evidence": ["scripted"],
        "layer_used": "LOCAL_SLM",
        "retries": 0,
    }


def single_ir(intent: str = "GENERATE_SINGLE") -> JsonObject:
    """构造单实例 IntentIR。"""
    return {
        "intent": intent,
        "instances": [{"slots": {"grid": "2x2"}, "missing_slots": []}],
        "slots": {"grid": "2x2"},
        "missing_slots": [],
        "evidence": [],
        "layer_used": "KEYWORD",
        "retries": 0,
    }
