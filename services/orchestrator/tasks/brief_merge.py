"""ADR-028 目标4：任务书确定性合并器（纯函数，四规则 + 幂等 + append-only）。

合并永远基于目标任务链**最新任务书全量**（非逐轮拼接）；写库侧由调用方派生
kind=merged/continuation 新行并指向父任务书（append-only，绝不 UPDATE）。
"""
from __future__ import annotations

from packages.agent_core.types import JsonObject, JsonValue

__all__ = ["merge_brief_payload"]


def _slot_value(v: JsonValue) -> bool:
    """空值不覆盖（None/空串视为未提及）。"""
    return v is not None and v != ""


def _merge_attachments(
    existing: JsonValue, new_ids: tuple[str, ...] | list[str],
) -> list[JsonValue]:
    """附件引用去重保序：既有清单在前，新引用按序去重追加。"""
    merged: list[JsonValue] = []
    seen: set[str] = set()
    if isinstance(existing, list):
        for item in existing:
            att_id = str(item.get("id", "")) if isinstance(item, dict) else str(item)
            if att_id and att_id not in seen:
                merged.append(item)
                seen.add(att_id)
    for att_id in new_ids:
        if att_id and att_id not in seen:
            merged.append({"id": att_id})
            seen.add(att_id)
    return merged


def merge_brief_payload(
    target_payload: JsonObject,
    new_description: str,
    new_slots: JsonObject,
    new_attachment_ids: tuple[str, ...] | list[str],
) -> JsonObject:
    """确定性合并：目标任务书 payload + 本轮新描述/槽位/附件 → 合并 payload。

    规则（ADR-028 目标4）：
    1. 新描述覆盖同名槽位（非空值才覆盖）；2. 未知槽位追加（同一遍历）；
    3. 附件引用去重保序；4. 目标引用原样继承。append-only：不改入参。
    """
    existing_slots = target_payload.get("slots")
    slots: JsonObject = dict(existing_slots) if isinstance(existing_slots, dict) else {}
    for key, value in new_slots.items():
        if _slot_value(value):
            slots[key] = value

    return {
        "description": new_description,
        "slots": slots,
        "attachments": _merge_attachments(target_payload.get("attachments"), new_attachment_ids),
        # 规则4：目标引用继承（目标任务/bundle 引用不动）
        "target": target_payload.get("target"),
    }
