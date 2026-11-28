"""M11 成本分账聚合测试（FR-8 / §8.2 A6–A8 / A25 / §5.2-1 价目表接线）。

复用 M07 PgCostLedger 的 CostEntry，做四维归因、按档位费率出账、P50/P95；
计量流中断（incomplete）时不产 P95 结论。纯计算，无 IO。
纲量纪律：token 成本（¥）与沙箱机时（分钟）独立成纲，绝不直接相加。
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from services.control_plane.cost.rollup import (
    TIER_PRICES,
    CostRollupInput,
    aggregate_by_tier,
    entry_token_cost,
    percentile,
    sandbox_minutes_total,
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


def test_tier_prices_match_provider_yaml() -> None:
    """费率快照与 model_providers.yaml 各档首选模型同源（改 yaml 必须同步）。"""
    import re

    yaml_text = (Path(__file__).resolve().parents[2]
                 / "infra" / "deploy" / "model_providers.yaml").read_text(encoding="utf-8")
    # 首选模型（tier_mapping 出现顺序）与其 cost_per_1m 行的对应关系锁定
    expected = {
        "Qwen/Qwen3-8B": ("cheap", 0.5, 1.0),
        "zai-org/GLM-5.3-Flash": ("standard", 0.8, 2.8),
        "deepseek-ai/DeepSeek-V4.1-Flash": ("frontier", 2.0, 8.0),
    }
    for model, (tier, input_rate, output_rate) in expected.items():
        # capability_matrix 段内按模型切块（models 段无费率，capmat 才有）
        capmat = yaml_text.split("capability_matrix:", 1)[1]
        block = capmat.split(f"{model}:", 1)[1].split("\n      ")[0]
        m = re.search(r"cost_per_1m:\s*\{\s*input:\s*([\d.]+),\s*output:\s*([\d.]+)", block)
        assert m, f"{model} 缺 cost_per_1m"
        assert float(m.group(1)) == input_rate and float(m.group(2)) == output_rate
        price = TIER_PRICES[tier]
        assert (price.input_per_1m, price.output_per_1m) == (input_rate, output_rate)


def test_entry_token_cost_uses_tier_rate() -> None:
    """cheap 档费率 (0.5+1.0)/2=0.75 ¥/1M：1000 tokens → 0.00075 ¥。"""
    assert entry_token_cost(_entry("cheap", 1000)) == pytest.approx(0.00075)


def test_unknown_tier_does_not_invent_rate() -> None:
    """未登记费率的档位出 0（不臆造），但档位键仍进分账（可审计发现）。"""
    entries = [_entry("unknown-tier", 1000)]
    assert entry_token_cost(entries[0]) == 0.0
    by_tier = aggregate_by_tier(entries)
    assert by_tier == {"unknown-tier": 0.0}


def test_sandbox_minutes_are_a_separate_dimension() -> None:
    """沙箱机时独立成纲（分钟），不混入货币总额（§5.2-1 纲量错误修正）。"""
    entries = [_entry("cheap", 1_000_000), _entry("frontier", 1_000_000, run="r-2")]
    assert sandbox_minutes_total(entries) == 3.0
    # 总成本只含 token 货币值：cheap 0.75 + frontier 5.0
    assert session_total(entries) == pytest.approx(0.75 + 5.0)
    by_tier = aggregate_by_tier(entries)
    assert by_tier["cheap"] == pytest.approx(0.75)
    assert by_tier["frontier"] == pytest.approx(5.0)


def test_aggregate_by_tier_reconciles_to_total() -> None:
    entries = [_entry("cheap", 10), _entry("cheap", 5, run="r-2"), _entry("frontier", 20, run="r-3")]
    by_tier = aggregate_by_tier(entries)
    assert sum(by_tier.values()) == pytest.approx(session_total(entries))


def test_percentile_p50_p95() -> None:
    assert percentile([1, 2, 3, 4, 5], 0.5) == 3
    assert percentile([1, 2, 3, 4, 5], 0.95) == 5


def test_incomplete_meter_flow_suppresses_p95() -> None:
    report = to_ledger_report(CostRollupInput(entries=(_entry("cheap", 10),), incomplete=True))
    assert report.incomplete is True
    assert report.p95 is None


def test_complete_report_has_p50_p95_ci_and_sandbox_dimension() -> None:
    report = to_ledger_report(CostRollupInput(
        entries=tuple(_entry("cheap", i + 1, run=f"r-{i}") for i in range(5))))
    assert report.incomplete is False
    assert report.p50 is not None and report.p95 is not None
    assert len(report.ci95) == 2
    assert report.p50 <= report.p95
    # 沙箱机时独立出账（5 条 × 1.5 分钟），不在 session_total_cost 里
    assert report.sandbox_minutes_total == 7.5
    assert report.session_total_cost == pytest.approx(session_total(
        tuple(_entry("cheap", i + 1, run=f"r-{i}") for i in range(5))))
