"""ADR-006 §5 step3-8 规划触发与 fan-out/fan-in 编排（确定性，零模型调度）。

设计澄清（本轮拷问结论，同步写回 ADR-006 §6.7）：
- ADR-006 §5 step3 写"每条请求入队规划任务一条"，§6.7 写"单任务零回归路径
  不经过规划器"——二者冲突。本实现采用保守触发：**单 widget 信号请求走现有
  run() 直路（零回归，真 PG/Redis 可验收）**；仅多 widget 信号请求走规划器。
  trigger 只回答"是否需要调规划器"，N 的裁定、描述派生、附件分配仍全由真实
  PlanLLM 完成（用户否决纯规则规划）。
- 规划器/Generator/Reviewer 均走真实模型端口，生产缺端点 fail-fast；测试 mock。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from packages.contracts.enums import GridSpec
from services.orchestrator.tasks.planner import (
    PlanValidationError,
    TaskPlanDraft,
    reason_code_for_errors,
    task_id_for,
)
from services.orchestrator.tasks.planner import (
    plan as run_plan,
)
from services.orchestrator.tasks.ports import PlanLLM, PlanningFacts

logger = logging.getLogger(__name__)

# ── ADR-033：扇出触发唯一事实源 = IntentIR（解析产物）──────────────────
# 旧关键词词表（_MULTI_SIGNAL/_GRID_SPEC/_WIDGET_OBJECTS/_CONNECTIVE_WORDS +
# needs_planning）已退役：金样本对照旧门 acc=0.8667（漏 P33、误触发 7 条
# 单控件），IntentIR 门 acc=1.0（详见 ADR-033）。
# 复杂度判定仍由 Pre-parse 三维路由器承担（两个出口都安全降级，粗判合理）；
# 任务数量判定消费解析答案——原始描述数任务数是猜，IntentIR.instances 是答案。
MULTI_FAMILIES: frozenset[str] = frozenset(
    {"GENERATE_MULTI", "MODIFY_MULTI", "CONTINUE_MULTI"}
)


def planning_gate(intent_ir: object) -> bool:
    """IntentIR 扇出门（ADR-033）：MULTI 族或 instances>1 → 调规划器。

    仅触发判定；N 裁定/描述派生/附件分配仍全由真实 PlanLLM 完成。
    解析失败（fallback/CLARIFY）与单实例请求返回 False——走单任务直路，
    与旧词表"不命中"等价，不丢能力。
    """
    if not isinstance(intent_ir, dict):
        return False
    if intent_ir.get("intent") in MULTI_FAMILIES:
        return True
    instances = intent_ir.get("instances")
    return isinstance(instances, list) and len(instances) > 1


@dataclass(frozen=True)
class FanoutTask:
    """fan-out 的单条子任务（落 generation_task + 入队）。"""

    task_id: str
    task_index: int
    task_total: int
    description: str
    grid: GridSpec | None
    attachment_ids: tuple[str, ...]


@dataclass(frozen=True)
class FanoutResult:
    """规划结果（dispatcher 据此决定 N=1 直路 / N>1 扇出 / 歧义挂起）。"""

    tasks: tuple[FanoutTask, ...]
    plan_trace_ref: str
    ambiguous_reason: str
    errors: tuple[PlanValidationError, ...]
    reason_code: str

    @property
    def should_fanout(self) -> bool:
        """N>1 才扇出并启用角色层；N=1 沿用现有单任务路径。"""
        return not self.errors and not self.ambiguous_reason and len(self.tasks) > 1


def fanout_from_plan(
    plan: TaskPlanDraft,
    facts: PlanningFacts,
    *,
    plan_trace_ref: str,
    errors: tuple[PlanValidationError, ...],
) -> FanoutResult:
    """TaskPlanDraft → FanoutResult（task_id 稳定，uuid5 幂等）。"""
    tasks = tuple(
        FanoutTask(
            task_id=task_id_for(facts.parent_run_id, t.index),
            task_index=t.index,
            task_total=len(plan.tasks),
            description=t.description,
            grid=t.grid,
            attachment_ids=t.attachment_ids,
        )
        for t in plan.tasks
    )
    return FanoutResult(
        tasks=tasks,
        plan_trace_ref=plan_trace_ref,
        ambiguous_reason=plan.ambiguous_reason,
        errors=errors,
        reason_code=reason_code_for_errors(errors),
    )


def run_fanout_planning(
    facts: PlanningFacts,
    llm: PlanLLM,
    *,
    model_id: str = "",
    model_version: str = "",
    prompt_hash: str = "",
) -> FanoutResult:
    """完整规划→校验→trace→fan-out 结构（dispatcher 消费后落库/入队）。"""
    draft, trace, errors = run_plan(
        facts, llm, model_id=model_id, model_version=model_version, prompt_hash=prompt_hash
    )
    trace_ref = f"plan-trace/{facts.session_id}/{facts.parent_run_id}#{trace.draft_hash}"
    return fanout_from_plan(draft, facts, plan_trace_ref=trace_ref, errors=errors)


__all__ = [
    "MULTI_FAMILIES",
    "FanoutResult",
    "FanoutTask",
    "fanout_from_plan",
    "planning_gate",
    "run_fanout_planning",
]
