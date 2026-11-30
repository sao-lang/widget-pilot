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
    """question_kind 收编进契约：既有 5 值 + 选任务/附件角色新值。"""
    assert list(enums.QuestionKind) == [
        "slot",
        "intent",
        "target",
        "session_query",
        "cancel",
        "select_task",
        "attachment_role",
    ]
    assert _SOURCE["QuestionKind"][-2:] == ["select_task", "attachment_role"]


def test_trace_node_type_enum_complete() -> None:
    """node_type 统一枚举（ADR-028 决策11）：12 节点全覆盖。"""
    expected = [
        "HTTP_ENTRY",
        "INTERPRET",
        "PREPARE",
        "CLARIFY",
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
    for required in (
        "brief_id",
        "task_id",
        "session_id",
        "kind",
        "task_type",
        "source_description",
        "slots",
        "attachments",
        "interp_context",
        "created_at",
    ):
        assert required in props, f"task_brief schema 缺必需字段 {required}"
    # append-only 语义字段：merged/continuation 必须能指向父任务书
    assert "parent_brief_id" in props
    sample = {
        "brief_id": "brf_abc123",
        "task_id": "tsk_abc123",
        "session_id": "sess_abc123",
        "kind": "initial",
        "task_type": "create",
        "parent_brief_id": None,
        "source_description": "做一个 2x2 时钟",
        "slots": {"grid": "2x2", "content": "时钟"},
        "attachments": [{"id": "att_1", "role": "data_source", "confidence": 0.9}],
        "target": None,
        "interp_context": {"intent": "WIDGET_GENERATION"},
        "failure_summary": None,
        "created_at": "2026-11-30T00:00:00Z",
    }
    jsonschema.validate(sample, schema["task_brief"])
    bad = {**sample, "kind": "unknown_kind"}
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
