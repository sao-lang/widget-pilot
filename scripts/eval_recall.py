"""M10 召回质量评测 CLI + 门禁（contract f76a7264-recall-rerank）。

对 packages/datasets/retrieval_golden.jsonl 跑三种排序配置
（bm25-only / rrf / rrf+lexical），输出指标对比表；门禁两条：
1. rrf+lexical 配置 hit@3 ≥ bm25-only 配置（优化必须可证明，不可证明即失败）；
2. rrf+lexical 配置 hit@3 ≥ 绝对下限（WIDGETPILOT_RECALL_FLOOR，默认 0.85）。
任一不满足退出码非 0（与 eval_zero_llm.py 同风格：违例逐条列出）。
用法：.venv/Scripts/python.exe scripts/eval_recall.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATASET = ROOT / "packages" / "datasets" / "retrieval_golden.jsonl"
DEFAULT_FLOOR = 0.85


def main() -> int:
    from services.retriever.eval_recall import compare_configs, load_rows

    rows = load_rows(DATASET)
    reports = compare_configs(rows, k_values=(1, 3, 5))

    print(f"数据集: {DATASET.name}（{len(rows)} 行）\n")
    header = f"{'配置':<14} " + " ".join(f"hit@{k}" for k in (1, 3, 5)) + "   MRR"
    print(header)
    for name, report in reports.items():
        cells = "  ".join(f"{report.hit_at_k[k]:.3f}" for k in (1, 3, 5))
        print(f"{name:<14} {cells}  {report.mrr:.3f}")
    print()

    floor = float(os.environ.get("WIDGETPILOT_RECALL_FLOOR", DEFAULT_FLOOR))
    violations: list[str] = []
    rerank_hit3 = reports["rrf+lexical"].hit_at_k[3]
    bm25_hit3 = reports["bm25-only"].hit_at_k[3]
    if rerank_hit3 < bm25_hit3:
        violations.append(
            f"优化不可证明：rrf+lexical hit@3={rerank_hit3:.3f} < bm25-only hit@3={bm25_hit3:.3f}"
        )
    if rerank_hit3 < floor:
        violations.append(f"低于下限：rrf+lexical hit@3={rerank_hit3:.3f} < floor={floor}")
    if violations:
        print("门禁未过，违例：")
        for v in violations:
            print(f"  - {v}")
        print("\n逐行明细（rrf+lexical）：")
        for line in reports["rrf+lexical"].per_row:
            print(f"  {line}")
        return 1
    print(
        f"门禁通过：rrf+lexical hit@3={rerank_hit3:.3f} ≥ "
        f"bm25-only={bm25_hit3:.3f} 且 ≥ floor={floor}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
