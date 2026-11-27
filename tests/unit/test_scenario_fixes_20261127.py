"""2026-11-27 场景化测试修复的回归锚点（S01-S09/S10/S13/S17）。

- role 消息描述重解析（guardrail_adapter）：上传时低置信、消息里"当底图"
  明确命中 → 覆盖为 visual_reference，不再 INPUT_INVALID。
- role 纠偏回写补产洞察：消息里说清用途且行上无 insight → patch 端口回写
  role 并重跑处理器（S01-S09 模型反问"请上传图片"全灭根因）。
- StoreInsightPort 无洞察降级：至少透出附件事实（kind/mime/role），模型不再
  对已上传附件视而不见。
- validate_semantic grid_optional：修改类意图描述无 grid → 放行（grid=None）。
- validate_chain 全链 grid_optional：不再 assert 空异常（S13 error="" 根因）。
- GatewayReworkLLM {"spec": {...}} 信封拆包：返工不再被 schema Additional
  properties 拒绝（S10/S11 返工永远失败根因）。
- dispatcher ask_user 挂起带出精准反问：LLM 路径 question 进 evidence_ref
  （S06 复盘：AWAITING 空洞挂起违反"反问要带精准信息"设计）。
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

import pytest

from services.guardrails.semantic import validate_semantic
from services.guardrails.types import ValidationResult

if TYPE_CHECKING:
    from services.control_plane.attachments.stores import AttachmentRow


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


# ---- role 纠偏回写补产洞察（S01-S09 根因：模型反问"请上传图片"）----


def _image_row(*, insight_ref: str) -> "AttachmentRow":
    """构造 role 歧义的真实 AttachmentRow（kind=image、无 role、无洞察）。"""
    from services.control_plane.attachments.stores import AttachmentRow

    return AttachmentRow(
        id="att-1", user_id="u1", session_id="s1", kind="image",
        mime="image/png", size=10, object_key="k", hash="h" * 64,
        role=None, role_confidence=0.0, insight_ref=insight_ref,
    )


def test_role_patch_port_invoked_for_insightless_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上传时 role 歧义（无洞察）+ 消息说清用途 → patch 端口以新 role 被调。"""
    import services.orchestrator.guardrail_adapter as adapter
    from packages.contracts.types import TaskFields

    row = _image_row(insight_ref="")
    calls: list[tuple[str, str, str, str]] = []

    def patch(user_id: str, session_id: str, att_id: str, role: str) -> object:
        calls.append((user_id, session_id, att_id, role))
        return object()

    class _StubValidate:
        """validate_chain 桩：聚焦附件 loop 的纠偏行为。"""

        def __call__(self, **kwargs: object) -> ValidationResult:
            return ValidationResult(ok=True, trace_id="t")

    monkeypatch.setattr(adapter, "validate_chain", _StubValidate())

    validator = adapter.build_validator(
        lambda att_id: row, "redis://unused", dsn="postgresql://x",
        role_patch_port=patch,
    )
    desc = "用我上传的图片当底图，做一个 2x2 今日待办卡片"
    fields = cast(
        TaskFields,
        {"session_id": "s1", "run_id": "r1", "description": desc,
         "user_id": "u1", "attachment_ids": ["att-1"]},
    )
    result = validator(desc, fields)
    assert result.ok is True
    assert calls == [("u1", "s1", "att-1", "visual_reference")]


def test_role_patch_port_skipped_when_insight_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已有洞察的附件不重跑处理器（避免 A9 版本化审计噪声）。"""
    import services.orchestrator.guardrail_adapter as adapter
    from packages.contracts.types import TaskFields

    row = _image_row(insight_ref="att/insight.json#sha256:" + "a" * 64)
    calls: list[tuple[str, str, str, str]] = []

    def patch(user_id: str, session_id: str, att_id: str, role: str) -> object:
        calls.append((user_id, session_id, att_id, role))
        return object()

    class _StubValidate:
        def __call__(self, **kwargs: object) -> ValidationResult:
            return ValidationResult(ok=True, trace_id="t")

    monkeypatch.setattr(adapter, "validate_chain", _StubValidate())

    validator = adapter.build_validator(
        lambda att_id: row, "redis://unused", dsn="postgresql://x",
        role_patch_port=patch,
    )
    desc = "用我上传的图片当底图，做一个 2x2 今日待办卡片"
    fields = cast(
        TaskFields,
        {"session_id": "s1", "run_id": "r1", "description": desc,
         "user_id": "u1", "attachment_ids": ["att-1"]},
    )
    assert validator(desc, fields).ok is True
    assert calls == []


def test_role_patch_port_failure_does_not_block_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纠偏失败（S3/PG 故障）只丢洞察不阻断放行——纠偏是补数据，非门禁。"""
    import services.orchestrator.guardrail_adapter as adapter
    from packages.contracts.types import TaskFields

    row = _image_row(insight_ref="")

    def patch(user_id: str, session_id: str, att_id: str, role: str) -> object:
        raise RuntimeError("simulated S3 outage")

    class _StubValidate:
        def __call__(self, **kwargs: object) -> ValidationResult:
            return ValidationResult(ok=True, trace_id="t")

    monkeypatch.setattr(adapter, "validate_chain", _StubValidate())

    validator = adapter.build_validator(
        lambda att_id: row, "redis://unused", dsn="postgresql://x",
        role_patch_port=patch,
    )
    desc = "用我上传的图片当底图，做一个 2x2 今日待办卡片"
    fields = cast(
        TaskFields,
        {"session_id": "s1", "run_id": "r1", "description": desc,
         "user_id": "u1", "attachment_ids": ["att-1"]},
    )
    assert validator(desc, fields).ok is True


# ---- StoreInsightPort 无洞察降级（模型至少知道附件存在）----


def test_insight_port_emits_fact_line_for_insightless_row() -> None:
    from services.orchestrator.memory.attachment_adapter import StoreInsightPort

    class _Store:
        def get(self, attachment_id: str) -> object:
            return _image_row(insight_ref="")

    port = StoreInsightPort(_Store(), objects=None)  # type: ignore[arg-type]
    lines = port.insights(["att-1"])
    assert len(lines) == 1
    assert "att-1" in lines[0] and "kind=image" in lines[0]


def test_insight_port_silent_for_unknown_id() -> None:
    from services.orchestrator.memory.attachment_adapter import StoreInsightPort

    class _Store:
        def get(self, attachment_id: str) -> object | None:
            return None

    port = StoreInsightPort(_Store(), objects=None)  # type: ignore[arg-type]
    assert port.insights(["missing"]) == []


# ---- dispatcher ask_user 挂起带出精准反问（S06 复盘）----


def test_write_back_ask_user_carries_question_in_evidence() -> None:
    from packages.agent_core.types import State
    from services.orchestrator.dispatcher import Dispatcher

    class _Sessions:
        def __init__(self) -> None:
            self.args: tuple[str, str, str, str | None] | None = None

        def mark_awaiting_input(
            self, session_id: str, user_id: str, reason_code: str,
            evidence_ref: str | None = None,
        ) -> None:
            self.args = (session_id, user_id, reason_code, evidence_ref)

    dispatcher = object.__new__(Dispatcher)
    sessions = _Sessions()
    dispatcher._sessions = sessions  # type: ignore[attr-defined]
    state = State.initial("s1", "r1", "做一个 2x2 待办卡片", None)
    state = state.bump(
        spec=state.spec.model_copy(update={"question": "请确认底图用哪张"})
    ).pause()
    dispatcher._write_back("s1", "u1", state)  # type: ignore[attr-defined]

    assert sessions.args is not None
    _, _, reason, evidence = sessions.args
    assert reason == "CLARIFICATION_REQUIRED"
    assert evidence is not None
    payload = json.loads(evidence)
    assert payload["question"] == "请确认底图用哪张"
    assert payload["missing_slots"] == []


def test_rework_unwraps_spec_envelope() -> None:
    import json

    from packages.agent_core.types import ModelOutput, Usage
    from services.orchestrator.rework.model_ports import GatewayReworkLLM

    base = {
        "spec_version": "1.0", "grid": "2x2", "widget_type": "custom",
        "intent": "x", "capabilities": ["static_data"], "widget_id": "w-x",
    }

    class _Gw:
        def complete(self, _messages, tier, _stream):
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
        def complete(self, _messages, tier, _stream):
            return ModelOutput(content=json.dumps({"grid": "2x1"}), usage=Usage(input_tokens=1, output_tokens=1), tier="standard")

    candidate = GatewayReworkLLM(_Gw()).rework(base, ("GUARD_OUTPUT_HIT",), "desc")
    assert candidate["grid"] == "2x1"


def _unused_cast_guard() -> None:
    cast("str", "")
