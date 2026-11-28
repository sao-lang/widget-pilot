"""M03 契约测试：T14 事件 schema（21 种 kind）/ T15 错误码分类（17 码不重不漏）。"""
from __future__ import annotations

import json

from jsonschema import validators

from packages.agent_core.errors import (
    BUSINESS_FAILURE,
    INFRA_FAILURE,
    assert_partition,
)
from packages.agent_core.types import AgentEvent, JsonValue
from packages.contracts.enums import AgentEventKind, ReasonCode

SCHEMA = "packages/contracts/events.schema.json"


# ---- T14：18 种 AgentEventKind 事件全部通过 schema 校验 ----
def test_T14_all_event_kinds_validate():
    # ADR-003 删 skill（17）；ADR-008 +reasoning（18）；ADR-011 删角色层三 kind（18）
    assert len(AgentEventKind) == 18
    with open(SCHEMA, encoding="utf-8") as f:
        schema = json.load(f)
    validator = validators.validator_for(schema)(schema)
    # 每种 kind 的枚举值都在 schema 的 kind enum 中
    allowed = set(schema["properties"]["kind"]["enum"])
    assert {k.value for k in AgentEventKind} <= allowed
    # M3（v1.8）：error/notice kind 的 discriminator 已生效（string 兜底移除，
    # 必填约束生效），故按 kind 给合法 payload，其余 kind 仍用字符串（命中 plan 兜底）。
    # T14 仍聚焦 kind 值合法与字段齐备，不再依赖事件级宽松兜底。
    def _payload_for(kind: AgentEventKind) -> JsonValue:
        """按 discriminator 要求提供合法 payload。"""
        if kind is AgentEventKind.ERROR:
            return {"code": "MODEL_ERROR", "evidenceRef": "evidence/x#sha256:abc"}
        if kind is AgentEventKind.NOTICE:
            return {"code": "SPEC_MISSING", "message": "请选择规格"}
        if kind is AgentEventKind.REASONING:
            # ADR-008 S0：reasoning 已按完整受控形状收窄（fail-closed discriminator）
            return {
                "kind": "reasoning", "segment_id": "seg-1", "stage": "INTENT",
                "source": "HARNESS_DETERMINISTIC", "text": "结论式解释", "final": True,
            }
        if kind is AgentEventKind.COST:
            # cost payload 已按生产者真实形状收窄（costPayload discriminator，
            # 四维预算快照，源 packages/agent_core/budget/meter.py）
            return {
                "budget_used": {
                    "tokens": 0, "iterations": 1, "tool_calls": 0, "sandbox_minutes": 0.0,
                },
            }
        return "plan text"

    for kind in AgentEventKind:
        event = AgentEvent(
            seq=1, session_id="s", run_id="r", ts="2026-01-01T00:00:00+00:00",
            kind=kind.value, phase="RUNNING", payload=_payload_for(kind), trace_id="t",
        )
        validator.validate(event.to_dict())  # 不抛即通过


def test_T14_event_required_fields():
    with open(SCHEMA, encoding="utf-8") as f:
        schema = json.load(f)
    required = set(schema["required"])
    assert {"seq", "sessionId", "runId", "ts", "kind", "phase", "payload", "traceId"} <= required


# ---- T15：17 个 ReasonCode 恰好归入 business/infra 一类，不重不漏 ----
def test_T15_reason_code_count():
    assert len(ReasonCode) == 18  # v2: +USER_CANCELLED（生成中取消，ADR-024 §4.2-B）


def test_T15_partition_exhaustive_and_disjoint():
    assert assert_partition() is True
    all_codes = {c.value for c in ReasonCode}
    assert (BUSINESS_FAILURE | INFRA_FAILURE) == all_codes
    assert (BUSINESS_FAILURE & INFRA_FAILURE) == set()


def test_T15_new_v13_codes_are_business():
    for code in ("SPEC_MISSING", "CLARIFICATION_REQUIRED", "CLARIFICATION_LIMIT"):
        assert code in BUSINESS_FAILURE
        assert code not in INFRA_FAILURE
