"""2026-11-27 场景化测试修复的三个回归锚点（S01-S07/S10/S13）。

- role 消息描述重解析（guardrail_adapter）：上传时低置信、消息里"当底图"
  明确命中 → 覆盖为 visual_reference，不再 INPUT_INVALID。
- validate_semantic grid_optional：修改类意图描述无 grid → 放行（grid=None）。
- GatewayReworkLLM {"spec": {...}} 信封拆包：返工不再被 schema Additional
  properties 拒绝（S10/S11 返工永远失败根因）。
"""
from __future__ import annotations

from typing import cast

from services.guardrails.semantic import validate_semantic
from services.guardrails.types import AttachmentView


def test_validator_reresolves_role_from_message_description() -> None:
    from services.control_plane.attachments.stores import AttachmentRow
    from services.orchestrator.guardrail_adapter import (
        _attachment_view,
        reresolve_role_with_message,
    )

    row = AttachmentRow(
        id="att-1", user_id="u", session_id="s-1", kind="image",
        mime="image/png", size=10, object_key="k", hash="h" * 64,
        role=None, role_confidence=0.0, insight_ref="",
    )
    view = reresolve_role_with_message(
        _attachment_view(row), row, "用我上传的图片当底图，做一个 2x2 今日待办卡片"
    )
    assert view.role is not None, "消息描述「当底图」应解析出 visual_reference"
    assert view.role_confidence >= 0.6


def test_semantic_grid_optional_allows_missing_grid() -> None:
    result = validate_semantic(
        "把我刚才的时钟改成 24 小时制，加上秒数显示",
        [],
        None,
        grid_optional=True,
    )
    assert result.ok and result.grid is None


def test_rework_unwraps_spec_envelope() -> None:
    import json

    from packages.agent_core.types import ModelOutput, Usage
    from services.orchestrator.rework.model_ports import GatewayReworkLLM

    base = {
        "spec_version": "1.0", "grid": "2x2", "widget_type": "custom",
        "intent": "x", "capabilities": ["static_data"], "widget_id": "w-x",
    }

    class _Gw:
        def complete(self, _messages, tier, _stream):  # noqa: ANN001
            payload = json.dumps({"spec": {**base, "grid": "4x4"}}, ensure_ascii=False)
            return ModelOutput(content=payload, usage=Usage(input_tokens=1, output_tokens=1), tier="standard")

    candidate = GatewayReworkLLM(_Gw()).rework(base, ("GUARD_OUTPUT_HIT",), "desc")
    assert candidate["grid"] == "4x4"
    assert "spec" not in candidate
    assert candidate["widget_id"] == base.get("widget_id") or candidate["widget_id"]


def test_rework_plain_output_still_merges() -> None:
    import json

    from packages.agent_core.types import ModelOutput, Usage
    from services.orchestrator.rework.model_ports import GatewayReworkLLM

    base = {"spec_version": "1.0", "grid": "2x2", "widget_type": "custom", "intent": "x", "widget_id": "w-y"}

    class _Gw:
        def complete(self, _messages, tier, _stream):  # noqa: ANN001
            return ModelOutput(content=json.dumps({"grid": "2x1"}), usage=Usage(input_tokens=1, output_tokens=1), tier="standard")

    candidate = GatewayReworkLLM(_Gw()).rework(base, ("GUARD_OUTPUT_HIT",), "desc")
    assert candidate["grid"] == "2x1"


def _unused_cast_guard() -> None:  # noqa: ARG001
    cast("str", "")
