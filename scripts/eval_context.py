#!/usr/bin/env python3
"""ADR-028 目标7：eval_context——上下文健康评测门禁（exit-code）。

断言：①compaction 关键事实保留率=1.0（任务/失败原因/取消条目全保留，硬红线）
②概览体积 ≤ 阈值 ③ContextBudget quota 合规（六槽和=1.0、任务书槽在场）
④两级组装口径：当前任务档案全量 + 会话概览裁剪，旧轮原文不进 prompt。
退出码 0 = 通过。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BLOCKERS: list[str] = []


def main() -> int:
    from packages.agent_core.context.budget import ContextBudget
    from services.orchestrator.memory.compaction import compact_overview
    from services.orchestrator.memory.fact_summary import FactSummary, FactTask

    # ---- ① compaction 保留率硬红线 ----
    fact = FactSummary(session_id="eval", turn_index=8, tasks=(
        FactTask(widget_type="custom", grid="2x2", palette="#3366ff",
                 key_features=("时钟", "秒针"), last_intent="做一个时钟",
                 turn_count=1, task_id="t-1"),
        FactTask(widget_type="custom", grid="3x3", palette=None,
                 key_features=("天气",), last_intent="改天气卡片",
                 turn_count=2, task_id="t-2", status="failed",
                 reason_code="SANDBOX_TEST_FAILED"),
        FactTask(widget_type="custom", grid=None, palette=None,
                 key_features=(), last_intent="取消日历",
                 turn_count=3, task_id="t-3", status="cancelled",
                 reason_code="USER_CANCELLED"),
    ))
    current_brief = "当前任务书：把 3x3 天气卡片改成深色主题，加秒针"
    overview = compact_overview(fact, current_brief=current_brief)
    for needle in ("t-1", "t-2", "t-3", "SANDBOX_TEST_FAILED", "USER_CANCELLED",
                   current_brief):
        if needle not in overview:
            BLOCKERS.append(f"compaction 丢失关键事实: {needle}")
    if len(overview) > 4000:
        BLOCKERS.append(f"概览体积超阈值: {len(overview)} > 4000")

    # ---- ③ ContextBudget quota 合规 ----
    budget = ContextBudget(total_tokens=100_000)
    slots_sum = (
        budget.catalog_ratio + budget.retrieval_ratio + budget.attachment_ratio
        + budget.memory_ratio + budget.interp_ratio + budget.conclusion_ratio
        + budget.brief_ratio
    )
    if abs(slots_sum - 1.0) > 1e-6:
        BLOCKERS.append(f"六槽比例和 {slots_sum} != 1.0")
    for slot in ("brief", "interp", "conclusion", "memory", "retrieval",
                 "attachment", "catalog", "contract"):
        if budget.quota(slot) <= 0:
            BLOCKERS.append(f"槽 {slot} 配额非正")

    # ---- ④ 两级组装口径（组装纯函数化后直接断言） ----
    from packages.agent_core.context.budget import assemble_messages  # noqa: F401
    from packages.agent_core.context.slots import assemble
    from packages.agent_core.types import State

    st = State.initial("eval", "r1", "把 3x3 天气卡片改成深色主题", None)
    messages = assemble(st, _slots_with(st, current_brief))
    joined = "\n".join(m.content for m in messages)
    if current_brief[:10] not in joined:
        BLOCKERS.append("两级组装：当前任务档案未进 prompt")
    # 旧轮原文（历史对话消息）不进生成 prompt：State.messages 不被装配
    st_with_old = st.bump(spec=st.spec.model_copy(update={
        "messages": [{"role": "user", "content": "三年前我们聊过股票App"}],
    }))
    joined2 = "\n".join(m.content for m in assemble(st_with_old, _slots_with(st_with_old, current_brief)))
    if "三年前我们聊过股票App" in joined2:
        BLOCKERS.append("两级组装：旧轮原文渗入生成 prompt（两级口径违反）")

    for b in BLOCKERS:
        print(f"BLOCKER: {b}")
    if not BLOCKERS:
        print("eval_context: PASS（保留率=1.0 / 体积合规 / quota 合规 / 两级口径）")
    return 1 if BLOCKERS else 0


def _slots_with(state, brief: str):
    from packages.agent_core.types import SlotConfig

    return SlotConfig(fact_summary=brief, interp_context=brief,
                      include_retrieval=False, include_memory=False)


if __name__ == "__main__":
    raise SystemExit(main())
