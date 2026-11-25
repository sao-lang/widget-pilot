"""ADR-008 S0 契约测试：reasoning 完整受控 payload + fail-closed discriminator + branchId。

C01：kind=reasoning 且 payload 缺 segment_id → 校验失败；error/notice discriminator 不回归。
"""
from __future__ import annotations

import json

import pytest
from jsonschema import ValidationError, validators

from packages.agent_core.types import AgentEvent
from packages.contracts.enums import AgentEventKind

SCHEMA = "packages/contracts/events.schema.json"
ENUMS = "packages/contracts/enums.source.json"


def _validator():
    with open(SCHEMA, encoding="utf-8") as f:
        schema = json.load(f)
    return validators.validator_for(schema)(schema)


def _event(kind: str, payload: object, **extra: object) -> dict:
    e = AgentEvent(
        seq=1, session_id="s", run_id="r", ts="2026-01-01T00:00:00+00:00",
        kind=kind, phase="RUNNING", payload=payload, trace_id="t",  # type: ignore[arg-type]
    )
    d = e.to_dict()
    for key, value in extra.items():
        d[key] = value  # type: ignore[assignment]
    return d


def _reasoning(**over: object) -> dict:
    base = {
        "kind": "reasoning", "segment_id": "seg-1", "stage": "INTENT",
        "source": "HARNESS_DETERMINISTIC", "text": "正在识别意图", "final": True,
    }
    base.update(over)
    return base  # type: ignore[return-value]


def test_kind_count_stays_18_reasoning_present():
    """B1：kind 权威=18，reasoning 已存在，不新增。"""
    assert len(AgentEventKind) == 18
    assert AgentEventKind.REASONING.value == "reasoning"


def test_c01_full_reasoning_payload_validates():
    """reasoning 完整受控字段通过 schema 校验。"""
    _validator().validate(_event("reasoning", _reasoning()))


def test_c01_reasoning_missing_segment_id_fails():
    """C01：缺 segment_id → 校验失败（fail-closed discriminator）。"""
    payload = _reasoning()
    del payload["segment_id"]
    with pytest.raises(ValidationError):
        _validator().validate(_event("reasoning", payload))


def test_c01_reasoning_bad_source_fails():
    """source 必须是 PROVIDER_SUMMARY/HARNESS_DETERMINISTIC，旧小写 provider/harness 失败。"""
    with pytest.raises(ValidationError):
        _validator().validate(_event("reasoning", _reasoning(source="provider")))


def test_c01_reasoning_text_over_limit_fails():
    """text 单条 ≤ 280 字符。"""
    with pytest.raises(ValidationError):
        _validator().validate(_event("reasoning", _reasoning(text="x" * 281)))


def test_c01_error_notice_discriminator_no_regression():
    """error/notice discriminator 不回归。"""
    _validator().validate(_event("error", {"code": "MODEL_ERROR", "evidenceRef": "e#sha256:a"}))
    _validator().validate(_event("notice", {"code": "SPEC_MISSING", "message": "hi"}))
    with pytest.raises(ValidationError):
        _validator().validate(_event("error", {"code": "MODEL_ERROR"}))


def test_branch_id_optional_field():
    """B2/AgentEvent：branchId 可选，带值时通过校验。"""
    _validator().validate(_event("run", "x", branchId="b-abc123"))
    _validator().validate(_event("run", "x"))


def test_reasoning_constants_in_enums():
    """ADR §4.2：三个限长常量进契约源。"""
    with open(ENUMS, encoding="utf-8") as f:
        enums = json.load(f)
    c = enums["$constants"]
    assert c["MAX_REASONING_DELTA_CHARS"] == 280
    assert c["MAX_REASONING_SEGMENT_CHARS"] == 2000
    assert c["MAX_REASONING_SEGMENTS_PER_RUN"] == 20
