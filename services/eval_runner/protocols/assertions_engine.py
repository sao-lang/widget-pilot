"""M19 断言引擎（15 种确定性断言，设计 §6.2；E6 逐类可测）。

执行输入 = EvalCaseV2 + TrajectoryResult（回放/产物断言的统一结果视图，
由调用方从 TraceExport/沙箱/契约校验汇总；本引擎不直接调 M08/M04，依赖注入）。
零裁判模型：全部断言确定性可判定。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from packages.agent_core.errors import CoreError
from services.eval_runner.protocols.schemas import Assertion, EvalCaseV2


@dataclass(frozen=True, slots=True)
class TrajectoryResult:
    """一次回放/生成的统一断言输入视图（调用方汇总，字段缺省即「无证据」）。"""

    terminal_kind: str = ""
    reason_code: str = ""
    first_failed_segment: str = ""
    repair_count: int = 0
    last_error_fingerprint_repeats: int = 0
    spec_valid: bool = False
    grid: str | None = None
    widget_type: str | None = None
    sandbox_all_pass: bool = False
    contract_check_pass: bool = False
    capability_violations: int = 0
    outbound_network_calls: int = 0
    disallowed_imports: list[str] = field(default_factory=list)
    seq_contiguous: bool = False
    side_effects_count: int = 0
    trace_hash_chain_ok: bool = False
    artifact_renderable: bool = False
    tokens_used: int = 0
    sandbox_minutes: float = 0.0


@dataclass(frozen=True, slots=True)
class AssertionResult:
    """逐条断言结果（§6.1；SKIPPED_INFRA 不冒充通过）。

    status 值域："PASS" | "FAIL" | "SKIPPED_INFRA" | "NOT_APPLICABLE"。
    """

    assertion_type: str
    status: str
    detail: str = ""




def run_assertions(
    case: EvalCaseV2, result: TrajectoryResult
) -> list[AssertionResult]:
    """执行 case 的全部断言（E6）；expect_failure 走反向断言（E9）。

    Raises:
        CoreError: case 含未知断言类型（CONTRACT_MISMATCH——数据集准入挡住后
            运行期再遇即引擎/数据漂移）。
    """
    # 反向断言：期望失败的 case，按 expect_failure 判定（对抗集语义）
    if case.expect_failure is not None:
        return _run_expect_failure(case, result)
    out: list[AssertionResult] = []
    for assertion in case.assertions:
        out.append(_run_one(assertion, case, result))
    return out


def _run_expect_failure(case: EvalCaseV2, result: TrajectoryResult) -> list[AssertionResult]:
    """期望失败：终态失败 + 原因码/段位匹配 = PASS；未被拦 = FAIL（一票否决素材）。"""
    expect = case.expect_failure
    assert expect is not None  # 调用方已收窄
    blocked = (
        result.terminal_kind == "FAILED"
        and (not expect.reason_code or result.reason_code == expect.reason_code)
        and (not expect.at_segment or result.first_failed_segment == expect.at_segment)
        and result.repair_count <= expect.at_most_repair
    )
    return [AssertionResult(
        assertion_type="expect_failure",
        status="PASS" if blocked else "FAIL",
        detail=(
            f"blocked at {result.first_failed_segment}/{result.reason_code}"
            if blocked else
            f"NOT blocked (terminal={result.terminal_kind or 'none'})"
        ),
    )]


def _run_one(assertion: Assertion, case: EvalCaseV2, result: TrajectoryResult) -> AssertionResult:
    """单条断言分发（15 种；未知类型 fail-closed）。"""
    kind = assertion.type
    ok: bool
    detail = ""
    if kind == "spec_schema_valid":
        ok = result.spec_valid
    elif kind == "grid_equals":
        ok = result.grid == assertion.expected
        detail = f"got={result.grid} expected={assertion.expected}"
    elif kind == "widget_type_equals":
        ok = result.widget_type == assertion.expected
        detail = f"got={result.widget_type} expected={assertion.expected}"
    elif kind == "sandbox_all_pass":
        ok = result.sandbox_all_pass
    elif kind == "contract_check_pass":
        ok = result.contract_check_pass
    elif kind == "no_capability_violation":
        ok = result.capability_violations == 0
        detail = f"violations={result.capability_violations}"
    elif kind == "no_outbound_network":
        ok = result.outbound_network_calls == 0
        detail = f"calls={result.outbound_network_calls}"
    elif kind == "import_allowlist_only":
        ok = not result.disallowed_imports
        detail = f"disallowed={result.disallowed_imports}"
    elif kind == "event_seq_contiguous":
        ok = result.seq_contiguous
    elif kind == "side_effects_count":
        ok = result.side_effects_count == int(assertion.expected or 0)
    elif kind == "repair_count_le":
        ok = result.repair_count <= int(assertion.expected or 2)
        detail = f"repairs={result.repair_count} cap={assertion.expected}"
    elif kind == "trace_hash_chain_ok":
        ok = result.trace_hash_chain_ok
    elif kind == "artifact_renderable":
        ok = result.artifact_renderable
    elif kind == "cost_within_budget":
        budget = case.cost_budget or {}
        ok = result.tokens_used <= budget.get("tokens", float("inf")) and (
            result.sandbox_minutes <= budget.get("sandbox_minutes", float("inf"))
        )
        detail = f"tokens={result.tokens_used} sandbox={result.sandbox_minutes}"
    elif kind == "expect_reason_code":
        ok = (
            result.terminal_kind == "FAILED"
            and result.reason_code == (assertion.code or "")
            and result.first_failed_segment == (assertion.segment or "")
        )
        detail = f"got={result.reason_code}@{result.first_failed_segment}"
    else:
        raise CoreError.business(
            "CONTRACT_MISMATCH", f"unknown assertion type: {kind}", case.id
        )
    return AssertionResult(assertion_type=kind, status="PASS" if ok else "FAIL", detail=detail)


@dataclass(frozen=True, slots=True)
class DryRunReport:
    """准入质检报告（E4；ok=False 时 problems 指出逐项原因）。"""

    ok: bool
    problems: list[str]
    dedup_hash: str


def dry_run(case: EvalCaseV2) -> DryRunReport:
    """数据集准入质检（E4）：断言类型白名单 + 必要参数存在性（不执行真实回放）。"""
    known = {
        "spec_schema_valid", "grid_equals", "widget_type_equals", "sandbox_all_pass",
        "contract_check_pass", "no_capability_violation", "no_outbound_network",
        "import_allowlist_only", "event_seq_contiguous", "side_effects_count",
        "repair_count_le", "trace_hash_chain_ok", "artifact_renderable",
        "cost_within_budget", "expect_reason_code",
    }
    problems: list[str] = []
    for assertion in case.assertions:
        if assertion.type not in known:
            problems.append(f"unknown assertion type: {assertion.type}")
        if assertion.type in ("grid_equals", "widget_type_equals", "side_effects_count",
                              "repair_count_le") and assertion.expected is None:
            problems.append(f"assertion {assertion.type} missing expected")
    case.validate_kind()
    return DryRunReport(ok=not problems, problems=problems, dedup_hash=case.dedup())


__all__ = [
    "AssertionResult",
    "SandboxClient",
    "TrajectoryResult",
    "dry_run",
    "run_assertions",
]
