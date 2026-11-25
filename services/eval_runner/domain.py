"""M10 评测运行域数据契约（§6.1 EvalCase/EvalRun/Report）。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class EvalDataset:
    """评测集引用（私有集/离线回放集/人工抽检集）。"""

    dataset_kind: str
    case_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RegressionVerdict:
    """回归门禁结论（§3.2 流程 C，GATE OK/FAIL/INEFFECTIVE_OPTIMIZATION）。"""

    verdict: str
    reasons: tuple[str, ...]
    evidence_ref: str
