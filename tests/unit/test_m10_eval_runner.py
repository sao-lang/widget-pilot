"""M10 Eval Runner 服务化测试（FR-5 / §8.2 A17–A21）。

复用 M03 agent_core/eval 库级实现，验证不调模型、轨迹可复现、无效优化判定。
"""
from __future__ import annotations

from typing import cast

from packages.agent_core.types import (
    EvalCase,
    FingerprintInfo,
    TerminalKind,
    Trajectory,
)
from packages.contracts.types import JsonObject
from services.eval_runner.runner import (
    check_ineffective_optimization,
    replay_case,
    run_suite,
    score_case,
    trajectories_reproducible,
)


def _case(case_id: str = "c-1") -> EvalCase:
    return EvalCase(case_id=case_id, input={"intent": "日历"}, expected={"min_score": 0.0})


def _terminal(kind: str = "DONE") -> JsonObject:
    return {"kind": kind, "reason_code": "", "evidence_ref": ""}


def test_empty_events_replay_to_empty_trajectory() -> None:
    traj = replay_case(_case(), [])
    assert traj.events == []
    assert traj.terminal is None


def test_trajectories_reproducible() -> None:
    a = Trajectory(events=[{"seq": 1}], terminal=_terminal(), fingerprint=cast(FingerprintInfo, {"v": "1"}))
    b = Trajectory(events=[{"seq": 1}], terminal=_terminal(), fingerprint=cast(FingerprintInfo, {"v": "1"}))
    assert trajectories_reproducible(a, b) is True


def test_score_does_not_require_model() -> None:
    """rubric 为确定性评分，无模型调用（I11）。"""
    traj = Trajectory(events=[{"seq": 1}], terminal=_terminal(TerminalKind.DONE.value))
    score = score_case(_case(), traj)
    assert 0.0 <= score <= 1.0


def test_gate_ok_when_no_baseline_and_no_safety_veto() -> None:
    case = _case()
    result = run_suite([case], {case.case_id: []})
    assert result.verdict == "GATE_OK"
    assert result.reasons == ()


def test_gate_fail_when_trajectory_regresses_vs_baseline() -> None:
    case = _case()
    baseline = {case.case_id: Trajectory(events=[{"seq": 1}], terminal=_terminal())}
    result = run_suite([case], {case.case_id: []}, baseline=baseline)
    assert result.verdict == "GATE_FAIL"
    assert any("regressed" in r for r in result.reasons)


def test_ineffective_optimization_rule() -> None:
    assert check_ineffective_optimization(0.7, 0.8, 0.9, 0.85) is True
    assert check_ineffective_optimization(0.7, 0.8, 0.85, 0.9) is False
    assert check_ineffective_optimization(0.7, 0.6, 0.9, 0.85) is False
