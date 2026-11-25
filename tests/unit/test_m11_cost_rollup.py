"""M11 成本分账聚合测试（FR-8 / §8.2 A6–A8 / A25）。

复用 M07 PgCostLedger 的 CostEntry，做四维归因、按档位分账、P50/P95；
计量流中断（incomplete）时不产 P95 结论。纯计算，无 IO。
"""
from __future__ import annotations

from datetime import UTC, datetime

from services.control_plane.cost.rollup import (
    CostRollupInput,
    aggregate_by_tier,
    percentile,
    session_total,
    to_ledger_report,
)
from services.orchestrator.cost.ports import CostEntry


def _entry(tier: str, tokens: int, sid: str = "s-1", run: str = "r-1") -> CostEntry:
    return CostEntry(
        run_id=run, session_id=sid, user_id="u-1", model_tier=tier,
        tokens=tokens, iterations=2, tool_calls=1, sandbox_minutes=1.5,
        repro_fingerprint="fp", generation_path="llm-only",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_session_total_is_sum_of_entries() -> None:
    # 成本构成 = token + sandbox 机时（1.5/条），见 §3.4 C
    entries = [_entry("cheap", 10), _entry("frontier", 20, run="r-2")]
    assert session_total(entries) == 33.0


def test_aggregate_by_tier_reconciles_to_total() -> None:
    entries = [_entry("cheap", 10), _entry("cheap", 5, run="r-2"), _entry("frontier", 20, run="r-3")]
    by_tier = aggregate_by_tier(entries)
    assert by_tier["cheap"] == 18.0   # (10+1.5)+(5+1.5)
    assert by_tier["frontier"] == 21.5  # 20+1.5
    assert sum(by_tier.values()) == session_total(entries)


def test_percentile_p50_p95() -> None:
    assert percentile([1, 2, 3, 4, 5], 0.5) == 3
    assert percentile([1, 2, 3, 4, 5], 0.95) == 5


def test_incomplete_meter_flow_suppresses_p95() -> None:
    report = to_ledger_report(CostRollupInput(entries=(_entry("cheap", 10),), incomplete=True))
    assert report.incomplete is True
    assert report.p95 is None


def test_complete_report_has_p50_p95_and_ci() -> None:
    report = to_ledger_report(CostRollupInput(entries=tuple(_entry("cheap", i + 1, run=f"r-{i}") for i in range(5))))
    assert report.incomplete is False
    assert report.p50 is not None and report.p95 is not None
    assert len(report.ci95) == 2
    assert report.p50 <= report.p95
