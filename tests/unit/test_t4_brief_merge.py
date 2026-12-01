"""T4 任务书合并器性质测试（ADR-028 目标4）。

四规则 + 幂等 + append-only 全覆盖（合并器不进解析 harness，性质测试即门禁）。
"""

from __future__ import annotations

from typing import Any, cast

from services.orchestrator.tasks.brief_merge import merge_brief_payload
from services.orchestrator.tasks.brief_store import TaskBriefStorePort
from services.orchestrator.tasks.ports import TaskStorePort


def _merge(
    target: dict[str, Any], description: str, slots: dict[str, Any],
    attachment_ids: tuple[str, ...],
) -> dict[str, Any]:
    # cast 仅静态收口 JsonObject 返回类型；运行时值与断言完全不变。
    return cast(dict[str, Any], merge_brief_payload(
        target, description, slots, attachment_ids,
    ))


def _target_payload() -> dict[str, Any]:
    return {
        "description": "做一个 2x2 时钟",
        "slots": {"grid": "2x2", "content": "时钟", "style": "极简"},
        "attachments": [{"id": "att-1", "role": "data_source"}],
        "target": {"task_id": "t-old", "bundle_ref": "bundle-1"},
    }


def test_merge_overrides_same_slot() -> None:
    """规则1：新描述覆盖同名槽位。"""
    merged = _merge(
        _target_payload(), "改成 3x3 黑色", {"grid": "3x3", "style": "黑色"}, (),
    )
    assert merged["slots"]["grid"] == "3x3"
    assert merged["slots"]["style"] == "黑色"


def test_merge_appends_unknown_slot() -> None:
    """规则2：未知槽位追加，既有槽位不丢。"""
    merged = _merge(
        _target_payload(), "加上闹钟功能", {"interaction": "点击暂停"}, (),
    )
    assert merged["slots"]["interaction"] == "点击暂停"
    assert merged["slots"]["grid"] == "2x2"  # 未提及的槽位保留
    assert merged["slots"]["content"] == "时钟"


def test_merge_empty_new_slot_does_not_override() -> None:
    """空值新槽位不覆盖（覆盖语义只对非空值生效）。"""
    merged = _merge(_target_payload(), "继续", {"style": ""}, ())
    assert merged["slots"]["style"] == "极简"


def test_merge_dedups_attachments() -> None:
    """规则3：附件引用去重保序。"""
    merged = _merge(
        _target_payload(),
        "再补一张底图",
        {},
        ("att-1", "att-2", "att-1"),
    )
    ids = [a["id"] for a in merged["attachments"]]
    assert ids == ["att-1", "att-2"]


def test_merge_inherits_target_ref() -> None:
    """规则4：目标引用继承（目标任务/bundle 引用原样传递）。"""
    merged = _merge(_target_payload(), "继续", {}, ())
    assert merged["target"] == {"task_id": "t-old", "bundle_ref": "bundle-1"}


def test_merge_idempotent() -> None:
    """幂等：同输入两次合并结果一致。"""
    once = _merge(_target_payload(), "改成 3x3", {"grid": "3x3"}, ("att-2",))
    twice = _merge(once, "改成 3x3", {"grid": "3x3"}, ("att-2",))
    assert once == twice


def test_merge_is_append_only() -> None:
    """append-only：入参 payload 不被修改（合并只产新 dict）。"""
    target = _target_payload()
    original = {**target, "slots": dict(target["slots"])}
    _merge(target, "改成 3x3", {"grid": "3x3"}, ("att-2",))
    assert target == original


def test_merge_description_carries_new_round() -> None:
    """合并结果 description=本轮新描述（source 原文在 brief 行的 source_description 列）。"""
    merged = _merge(_target_payload(), "把秒针加上", {}, ())
    assert merged["description"] == "把秒针加上"


def test_dispatcher_writes_merged_brief_for_continue() -> None:
    """接入点：续做任务落库=合并结果（kind=continuation，parent 指向目标任务书）。"""
    from services.orchestrator.dispatcher import Dispatcher

    briefs: list = []

    class _Store:
        def create_many(self, rows):  # pragma: no cover
            pass

    class _Briefs:
        def has_for_task(self, task_id):
            return False

        def append(self, brief):
            briefs.append(brief)

    d = Dispatcher.__new__(Dispatcher)
    # cast 仅静态满足 TaskStorePort，运行时仍是同一个测试替身。
    d._task_store = cast(TaskStorePort, _Store())
    # cast 仅静态满足 TaskBriefStorePort，运行时仍是同一个测试替身。
    d._brief_store = cast(TaskBriefStorePort, _Briefs())
    task = {"description": "改成 3x3 黑色", "attachment_ids": ["att-9"]}
    d._ensure_task_row(task, "s1", "run-cont", {
        "task_type": "continue",
        "instances": [{"slots": {"grid": "3x3", "style": "黑色"}}],
        "target": {
            "task_id": "t-old",
            "brief": {
                "brief_id": "brf_t-old",
                "description": "做一个 2x2 时钟",
                "slots": {"grid": "2x2", "content": "时钟"},
                "attachments": [{"id": "att-1"}],
                "target": {"task_id": "t-old"},
            },
        },
    })

    assert len(briefs) == 1
    brief = briefs[0]
    assert brief.kind == "continuation"
    assert brief.parent_brief_id == "brf_t-old"
    # 四规则在接入点生效
    assert brief.payload["slots"]["grid"] == "3x3"
    assert brief.payload["slots"]["content"] == "时钟"
    assert [a["id"] for a in brief.payload["attachments"]] == ["att-1", "att-9"]
    assert brief.payload["target"] == {"task_id": "t-old"}
