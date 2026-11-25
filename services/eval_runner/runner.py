"""M10 Eval Runner 服务化装配（§4.3 / §11.8）。

复用 M03 `packages/agent_core/eval/{replay,rubric,gate}` 库级实现（库级单测在 M03，
服务集成验收在 M10）；本模块不重写 rubric、不调模型、不用裁判模型打分。
"""
from __future__ import annotations

from packages.agent_core.eval.gate import gate as core_gate
from packages.agent_core.eval.replay import build_trajectory, trajectories_equal
from packages.agent_core.eval.rubric import rubric
from packages.agent_core.types import AgentEvent, EvalCase, Trajectory
from services.eval_runner.domain import RegressionVerdict


def replay_case(
    case: EvalCase,  # purity-exempt: core_gate.replay_fn 签名要求（用例 id 用于基线匹配，回放只用 events）
    events: list[AgentEvent],
) -> Trajectory:
    """从 agent_event 重放一条轨迹（不重新生成、不调模型，I10）。"""
    return build_trajectory(events)


def score_case(case: EvalCase, trajectory: Trajectory) -> float:
    """七维确定性 rubric 加权评分（不用裁判模型，I11）。"""
    return rubric(case, trajectory).total


def run_suite(
    dataset: list[EvalCase],
    events_by_case: dict[str, list[AgentEvent]],
    baseline: dict[str, Trajectory] | None = None,
) -> RegressionVerdict:
    """跑回归门禁：轨迹断言 + safety 一票否决（GATE OK/FAIL）。"""
    result = core_gate(
        dataset,
        replay_fn=lambda case: replay_case(case, events_by_case.get(case.case_id, [])),
        baseline=baseline,
    )
    return RegressionVerdict(
        verdict="GATE_OK" if result.ok else "GATE_FAIL",
        reasons=tuple(result.failures),
        evidence_ref=f"eval/runs/suite/{'ok' if result.ok else 'fail'}",
    )


def check_ineffective_optimization(
    baseline_first_pass: float,
    candidate_first_pass: float,
    baseline_sandbox_pass: float,
    candidate_sandbox_pass: float,
) -> bool:
    """无效优化判定（§9.5）：一次通过率上升但沙箱通过率下降 → True。"""
    return (
        candidate_first_pass > baseline_first_pass
        and candidate_sandbox_pass < baseline_sandbox_pass
    )


def trajectories_reproducible(a: Trajectory, b: Trajectory) -> bool:
    """同题同版本两次轨迹一致（I5 / A11 / A17）。"""
    return trajectories_equal(a, b)
