"""M11 成本分账聚合（§3.4 C / §8.2 A6–A8 / A25）。

复用 M07 `CostEntry`（四维归因：用户/会话/轮次/档位），本模块只做分账/P50/P95
与置信区间的**纯计算**，不重造账本（设计拷问 C4）。计量流中断时 `incomplete=true`
且不产 P95（A25，不用残缺数据出账）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from services.orchestrator.cost.ports import CostEntry

_TOKEN_UNIT_COST = 1.0
"""token → 金额换算占位单位（真实费率影子期校准；非原文结论）。"""


@dataclass(frozen=True, slots=True)
class CostRollupInput:
    """聚合输入：一批 CostEntry + 计量流完整性标记。"""

    entries: tuple[CostEntry, ...]
    incomplete: bool = False


@dataclass(frozen=True, slots=True)
class CostLedgerReport:
    """出账报表（§6.2 CostLedger）。"""

    user_id: str
    session_id: str
    by_tier: dict[str, float]
    session_total_cost: float
    p50: float | None
    p95: float | None
    ci95: tuple[float, float]
    incomplete: bool
    report_ref: str


def _entry_cost(entry: CostEntry) -> float:
    """单条账目金额（token + 沙箱机时 + 编译，简化为确定性加权和）。"""
    return entry.tokens * _TOKEN_UNIT_COST + entry.sandbox_minutes


def session_total(entries: tuple[CostEntry, ...] | list[CostEntry]) -> float:
    """单会话总成本（所有账目之和）。"""
    return sum(_entry_cost(e) for e in entries)


def aggregate_by_tier(entries: tuple[CostEntry, ...] | list[CostEntry]) -> dict[str, float]:
    """按模型档位分账（cheap/standard/frontier），汇总恒等于总成本。"""
    by_tier: dict[str, float] = {}
    for entry in entries:
        by_tier[entry.model_tier] = by_tier.get(entry.model_tier, 0.0) + _entry_cost(entry)
    return by_tier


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
    costs = [_entry_cost(e) for e in data.entries]
    user_id = data.entries[0].user_id if data.entries else ""
    session_id = data.entries[0].session_id if data.entries else ""
    by_tier = aggregate_by_tier(data.entries)
    ci = _ci95(costs)
    report_ref = f"cost/{user_id}/{session_id}/ledger.json"
    if data.incomplete:
        return CostLedgerReport(
            user_id, session_id, by_tier, session_total(data.entries),
            None, None, ci, True, report_ref,
        )
    return CostLedgerReport(
        user_id, session_id, by_tier, session_total(data.entries),
        percentile(costs, 0.5), percentile(costs, 0.95), ci, False, report_ref,
    )
