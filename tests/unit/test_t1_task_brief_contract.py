"""T1 任务书落库契约测试（ADR-028 目标1/红线2）。

三重断言：
- 新枚举进单一事实源（QuestionKind/TraceNodeType/SpanImportance/BriefKind/BriefTaskType
  + AttachmentRole 扩 config/ignore），py 生成物与 source.json 一致；
- task_brief.schema.json 存在且结构合法（必需字段/append-only 字段齐）；
- 迁移 0028_task_brief 声明正确（revision/down_revision/建表）。
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema

from packages.contracts import enums

_CONTRACTS = Path(__file__).resolve().parents[2] / "packages" / "contracts"
_SOURCE = json.loads((_CONTRACTS / "enums.source.json").read_text(encoding="utf-8"))
_MIGRATIONS = Path(__file__).resolve().parents[2] / "services" / "control_plane" / "migrations" / "versions"


def test_question_kind_enum_has_new_values() -> None:
    """question_kind 收编进契约：ADR-032 增补 target_choice/continue_target/cancel_target/continue_limit。"""
    assert list(enums.QuestionKind) == [
        "slot",
        "intent",
        "target",
        "session_query",
        "cancel",
        "select_task",
        "attachment_role",
        "target_choice",
        "continue_target",
        "cancel_target",
        "continue_limit",
    ]
    assert _SOURCE["QuestionKind"][-4:] == [
        "target_choice", "continue_target", "cancel_target", "continue_limit",
    ]


def test_trace_node_type_enum_complete() -> None:
    """node_type 统一枚举（ADR-028 决策11 + ADR-032 解析管线 7 节点）。"""
    expected = [
        "HTTP_ENTRY",
        "INTERPRET",
        "COMPLEXITY_ROUTE",
        "KEYWORD_PARSE",
        "DB_ENRICH",
        "CLARIFY",
        "LOCAL_PARSE",
        "LOCAL_JUDGE",
        "RETRY",
        "MAIN_LLM_FALLBACK",
        "PREPARE",
        "RESOLVE_TARGET",
        "DISPATCH",
        "CALL_MODEL",
        "LOAD_CAPABILITY",
        "REPAIR",
        "WRITE_BACK",
        "COST",
        "TERMINAL",
    ]
    assert list(enums.TraceNodeType) == expected


def test_span_importance_three_levels() -> None:
    """importance 三级（ADR-028 决策11）。"""
    assert [m.value for m in enums.SpanImportance] == ["P0", "P1", "P2"]


def test_brief_kind_and_task_type_enums() -> None:
    """任务书 kind 与任务类型枚举（ADR-028 决策2）。"""
    assert [m.value for m in enums.BriefKind] == ["initial", "merged", "continuation"]
    assert [m.value for m in enums.BriefTaskType] == [
        "create",
        "modify",
        "continue",
        "cancel",
        "query",
    ]


def test_attachment_role_extended_config_ignore() -> None:
    """附件角色扩 config/ignore（ADR-028 决策9：CSS/JSON 澄清角色需要）。"""
    values = [m.value for m in enums.AttachmentRole]
    assert "config" in values
    assert "ignore" in values
    assert values == [
        "visual_reference",
        "content_extraction",
        "data_source",
        "style_reference",
        "config",
        "ignore",
    ]


def test_task_brief_schema_exists_and_valid() -> None:
    """task_brief.schema.json 存在、结构合法、样本任务书过校验。"""
    schema = json.loads((_CONTRACTS / "task_brief.schema.json").read_text(encoding="utf-8"))
    props = schema["task_brief"]["properties"]
    # B3 收口（写入端为唯一事实源）：行形状 = TaskBriefData 列 + payload 双变体。
    for required in (
        "brief_id",
        "task_id",
        "session_id",
        "kind",
        "task_type",
        "parent_brief_id",
        "source_description",
        "payload",
        "created_at",
    ):
        assert required in props, f"task_brief schema 缺必需字段 {required}"
    # brief_id 允许连字符（brief_id 由 task_id 稳定派生：brf_tsk-run-abc）
    assert "-" in props["brief_id"]["pattern"], "brief_id pattern 未放宽连字符"
    # initial 变体：payload = 裸 interp_context（dispatcher 直路落库形状）
    initial = {
        "brief_id": "brf_tsk-run-abc123",
        "task_id": "tsk-run-abc123",
        "session_id": "sess_1",
        "kind": "initial",
        "task_type": "create",
        "parent_brief_id": None,
        "source_description": "做一个 2x2 时钟",
        "payload": {"task_type": "create", "instances": [], "interp": 1},
        "created_at": "2026-11-30T00:00:00Z",
    }
    jsonschema.validate(initial, schema["task_brief"])
    # merged 变体：payload = 合并器产物（brief_merge.merge_brief_payload 形状）
    merged = {
        **initial,
        "brief_id": "brf_tsk-run-def456",
        "kind": "continuation",
        "parent_brief_id": "brf_tsk-run-abc123",
        "payload": {
            "description": "把时钟改成 4x4",
            "slots": {"grid": "4x4"},
            "attachments": [{"id": "att_1", "role": "data_source", "confidence": 0.9}],
            "target": {"task_id": "tsk-run-abc123"},
        },
    }
    jsonschema.validate(merged, schema["task_brief"])
    bad = {**initial, "kind": "unknown_kind"}
    try:
        jsonschema.validate(bad, schema["task_brief"])
    except jsonschema.ValidationError:
        pass
    else:  # pragma: no cover
        raise AssertionError("kind 枚举约束未生效：unknown_kind 被放行")


def test_migration_0028_declared() -> None:
    """迁移 0028_task_brief 存在且链正确（0027 → 0028）。"""
    path = _MIGRATIONS / "0028_task_brief.py"
    assert path.exists(), "缺 0028_task_brief 迁移"
    text = path.read_text(encoding="utf-8")
    assert 'revision = "0028_task_brief"' in text
    assert 'down_revision = "0027_m19_audit_fix"' in text
    assert '"task_brief"' in text or "'task_brief'" in text
