"""M11 成本分账聚合（§3.4 C / §8.2 A6–A8 / A25，§5.2-1 价目表接线）。

复用 M07 `CostEntry`（四维归因：用户/会话/轮次/档位），本模块只做分账/P50/P95
与置信区间的**纯计算**，不重造账本（设计拷问 C4）。计量流中断时 `incomplete=true`
且不产 P95（A25，不用残缺数据出账）。

纲量纪律（§5.2-1 修正）：token 成本（¥，按档位费率）与沙箱机时（分钟）**独立
成纲**，绝不直接相加（旧实现 tokens×1.0 + minutes 是纲量错误）。费率快照与
infra/deploy/model_providers.yaml 的 cost_per_1m 同源（各 tier 取首选模型）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from services.orchestrator.cost.ports import CostEntry

_TOKENS_PER_YUAN_UNIT = 1_000_000
"""费率口径：¥ / 1M tokens。"""


@dataclass(frozen=True, slots=True)
class TierPrice:
    """档位费率（¥/1M tokens；取该档首选模型的 input/output 价）。"""

    input_per_1m: float
    output_per_1m: float


TIER_PRICES: dict[str, TierPrice] = {
    "cheap": TierPrice(0.5, 1.0),      # Qwen/Qwen3-8B（model_providers.yaml:55）
    "standard": TierPrice(0.8, 2.8),   # zai-org/GLM-5.3-Flash（:66）
    "frontier": TierPrice(2.0, 8.0),   # deepseek-ai/DeepSeek-V4.1-Flash（:88）
}
"""档位费率常量快照；改 yaml 费率必须同步本表（test_m11_cost_rollup 锁定）。"""


def entry_token_cost(entry: CostEntry) -> float:
    """单条账目的 token 成本（¥）。

    CostEntry.tokens 目前是输入+输出合计（拆分待账本 schema 迁移，§5.2-1
    登记）；按 (input+output)/2 估算单价，拆分后应改为分段计价。
    未知档位费率为 0（不臆造费率，档位键仍出现在分账中可被审计发现）。
    """
    price = TIER_PRICES.get(entry.model_tier)
    if price is None:
        return 0.0
    blended = (price.input_per_1m + price.output_per_1m) / 2
    return entry.tokens / _TOKENS_PER_YUAN_UNIT * blended


@dataclass(frozen=True, slots=True)
class CostRollupInput:
    """聚合输入：一批 CostEntry + 计量流完整性标记。"""

    entries: tuple[CostEntry, ...]
    incomplete: bool = False


@dataclass(frozen=True, slots=True)
class CostLedgerReport:
    """出账报表（§6.2 CostLedger）。

    ``by_tier``/``session_total_cost``/``p50``/``p95``/``ci95`` 全部是 token
    货币纲（¥）；沙箱机时是独立纲（分钟），在 ``sandbox_minutes_total``
    单独出账，不与货币值相加。
    """

    user_id: str
    session_id: str
    by_tier: dict[str, float]
    session_total_cost: float
    sandbox_minutes_total: float
    p50: float | None
    p95: float | None
    ci95: tuple[float, float]
    incomplete: bool
    report_ref: str


def session_total(entries: tuple[CostEntry, ...] | list[CostEntry]) -> float:
    """单会话 token 成本合计（¥，货币纲）。"""
    return sum(entry_token_cost(e) for e in entries)


def aggregate_by_tier(entries: tuple[CostEntry, ...] | list[CostEntry]) -> dict[str, float]:
    """按模型档位分账（¥，cheap/standard/frontier），汇总恒等于总成本。"""
    by_tier: dict[str, float] = {}
    for entry in entries:
        by_tier[entry.model_tier] = by_tier.get(entry.model_tier, 0.0) + entry_token_cost(entry)
    return by_tier


def sandbox_minutes_total(entries: tuple[CostEntry, ...] | list[CostEntry]) -> float:
    """沙箱机时合计（分钟，独立纲，不与货币值相加）。"""
    return sum(e.sandbox_minutes for e in entries)


def percentile(values: tuple[float, ...] | list[float], p: float) -> float:
    """最近秩分位数（确定性、无第三方依赖）；空序列返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(p * len(ordered)) - 1))
    return float(ordered[index])


def _ci95(values: tuple[float, ...] | list[float]) -> tuple[float, float]:
    """95% 置信区间（正态近似：mean ± 1.96*sd/sqrt(n)，n<2 时退化为点值）。"""
    if len(values) < 2:
        v = float(values[0]) if values else 0.0
        return (v, v)
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    margin = 1.96 * math.sqrt(variance / len(values))
    return (mean - margin, mean + margin)


def to_ledger_report(data: CostRollupInput) -> CostLedgerReport:
    """产出可出账报表；计量流中断时不产 P95（A25）。"""
    costs = [entry_token_cost(e) for e in data.entries]
    user_id = data.entries[0].user_id if data.entries else ""
    session_id = data.entries[0].session_id if data.entries else ""
    by_tier = aggregate_by_tier(data.entries)
    ci = _ci95(costs)
    report_ref = f"cost/{user_id}/{session_id}/ledger.json"
    if data.incomplete:
        return CostLedgerReport(
            user_id, session_id, by_tier, session_total(data.entries),
            sandbox_minutes_total(data.entries), None, None, ci, True, report_ref,
        )
    return CostLedgerReport(
        user_id, session_id, by_tier, session_total(data.entries),
        sandbox_minutes_total(data.entries),
        percentile(costs, 0.5), percentile(costs, 0.95), ci, False, report_ref,
    )
