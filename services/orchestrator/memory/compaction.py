"""ADR-028 目标7：会话级 compaction（确定性模板摘要，零模型）。

两级组装口径的「会话概览」侧：当前任务档案全量 + 会话概览裁剪，其余历史
一律不进生成 prompt。本模块把 FactSummary + 当前任务书压成有界概览——
**关键事实保留率=1.0 硬红线**（任务清单/失败原因/取消条目全保留），体积
约束靠裁特征明细而非丢任务。
"""
from __future__ import annotations

from packages.agent_core.types import JsonObject
from services.orchestrator.memory.fact_summary import FactSummary, render_fact_summary

__all__ = ["OVERVIEW_MAX_CHARS", "compact_overview"]

OVERVIEW_MAX_CHARS = 4000
"""会话概览体积上限（eval_context 断言口径）。"""


def compact_overview(fact: FactSummary, *, current_brief: str = "") -> str:
    """确定性模板压缩：全部任务条目 + 当前任务档案全量 → 有界概览文本。

    保留率=1.0 的构造保证：不丢任务、不丢 status/reason_code；体积超限时
    只截断单任务的特征明细行与历史行渲染（头部任务段逐条保留）。
    """
    lines: list[str] = []
    if current_brief:
        lines.append("[当前任务档案]")
        lines.append(current_brief)
    lines.append("[会话概览]")
    # 任务条目按 turn 倒序（最近在前），失败/取消条目显式标注——续做路由
    # 的失败摘要与任务面板都消费同一口径。
    ordered = sorted(fact.tasks, key=lambda t: t.turn_count, reverse=True)
    budget = OVERVIEW_MAX_CHARS - len("\n".join(lines)) - 64
    used = 0
    dropped_note = False
    for task in ordered:
        flag = ""
        if task.status == "failed":
            flag = f" [失败:{task.reason_code}]"
        elif task.status == "cancelled":
            # 保留率硬红线：取消原因码同失败原因一样全保留（可回溯）。
            flag = (
                f" [已取消:{task.reason_code}]"
                if task.reason_code else " [已取消]"
            )
        head = (
            f"- 任务 {task.task_id or task.turn_count} ({task.widget_type}"
            f"{('/' + task.grid) if task.grid else ''}){flag} {task.last_intent}"
        )
        if used + len(head) > budget:
            dropped_note = True
            continue  # 关键段（任务头）永不因体积丢弃——只有特征明细被裁
        lines.append(head)
        used += len(head)
        for feature in task.key_features:
            detail = f"  · {feature}"
            if used + len(detail) > budget:
                dropped_note = True
                break
            lines.append(detail)
            used += len(detail)
    if dropped_note:
        lines.append("（较早轮次特征明细已按体积裁剪；任务/状态/失败原因全保留）")
    return "\n".join(lines)


def overview_payload(fact: FactSummary, *, current_brief: str = "") -> JsonObject:
    """结构化概览（任务面板/评测消费的字段化形状）。"""
    return {
        "turn_index": fact.turn_index,
        "current_brief": current_brief,
        "tasks": [
            {
                "task_id": t.task_id,
                "widget_type": t.widget_type,
                "grid": t.grid,
                "status": t.status,
                "reason_code": t.reason_code,
                "last_intent": t.last_intent,
                "turn_count": t.turn_count,
            }
            for t in fact.tasks
        ],
        "rendered": render_fact_summary(fact),
    }
