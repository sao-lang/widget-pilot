"""M10 召回质量评测：hit@k(recall@k)/MRR/nDCG@k 纯函数 + 多排序配置对比。

评测口径（contract f76a7264-recall-rerank）：数据集自包含（query + 显式注入
corpus 候选 + relevant ids），不读生产 PG，与存储解耦；指标全部确定性、
同输入同输出。`compare_configs` 对比 bm25-only / rrf / rrf+lexical 三种
排序配置，供 `scripts/eval_recall.py` CLI 门禁消费（优化必须可证明）。
"""
from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from packages.agent_core.types import Candidate

__all__ = [
    "RecallReport",
    "RecallRow",
    "compare_configs",
    "evaluate_recall",
    "hit_at_k",
    "load_rows",
    "mrr",
    "ndcg_at_k",
    "rank_configs",
]


@dataclass(frozen=True)
class RecallRow:
    """一条召回评测样本：查询 + 显式候选 + 相关文档集合。"""

    row_id: str
    query: str
    grid: str
    widget_type: str
    corpus: tuple[Candidate, ...]
    relevant: frozenset[str]


@dataclass(frozen=True)
class RecallReport:
    """单配置评测报告：聚合指标 + 逐行明细（违例可逐条列出）。"""

    config_name: str
    k_values: tuple[int, ...]
    hit_at_k: dict[int, float]
    mrr: float
    ndcg_at_k: dict[int, float]
    per_row: tuple[str, ...]
    """逐行摘要行（`row_id hit@k=… mrr=…`），门禁违例时直接打印。"""


def hit_at_k(ranked: Sequence[str], relevant: Sequence[str] | frozenset[str], k: int) -> float:
    """recall@k：top-k 命中的相关文档占全部相关文档比例（分母=|relevant|）。"""
    rel = set(relevant)
    if not rel:
        return 0.0
    top = set(ranked[:k])
    return len(top & rel) / len(rel)


def mrr(ranked: Sequence[str], relevant: Sequence[str] | frozenset[str]) -> float:
    """首个相关文档排名的倒数；无相关命中返回 0.0。"""
    rel = set(relevant)
    for i, doc_id in enumerate(ranked, start=1):
        if doc_id in rel:
            return 1.0 / i
    return 0.0


def ndcg_at_k(ranked: Sequence[str], relevant: Sequence[str] | frozenset[str], k: int) -> float:
    """二值相关 nDCG@k：DCG/IDCG（IDCG 按 |relevant| 与 k 取小）。"""
    rel = set(relevant)
    if not rel:
        return 0.0
    dcg = sum(1.0 / math.log2(i + 2) for i, doc_id in enumerate(ranked[:k]) if doc_id in rel)
    ideal = min(len(rel), k)
    idcg = sum(1.0 / math.log2(i + 2) for i in range(ideal))
    return dcg / idcg if idcg else 0.0


def evaluate_recall(
    rows: Sequence[RecallRow],
    rank_fn: Callable[[RecallRow], list[str]],
    k_values: tuple[int, ...] = (1, 3, 5),
    config_name: str = "",
) -> RecallReport:
    """对每行调用 rank_fn 得到排序 doc_id，聚合各指标（均值，分母=行数）。"""
    if not rows:
        raise ValueError("评测集为空——拒绝产出无意义报告")
    n = len(rows)
    hit_sum: dict[int, float] = {k: 0.0 for k in k_values}
    mrr_sum = 0.0
    ndcg_sum: dict[int, float] = {k: 0.0 for k in k_values}
    per_row: list[str] = []
    for row in rows:
        ranked = rank_fn(row)
        line = f"{row.row_id} " + " ".join(f"hit@{k}={hit_at_k(ranked, row.relevant, k):.2f}" for k in k_values)
        per_row.append(line)
        for k in k_values:
            hit_sum[k] += hit_at_k(ranked, row.relevant, k)
            ndcg_sum[k] += ndcg_at_k(ranked, row.relevant, k)
        mrr_sum += mrr(ranked, row.relevant)
    return RecallReport(
        config_name=config_name,
        k_values=k_values,
        hit_at_k={k: v / n for k, v in hit_sum.items()},
        mrr=mrr_sum / n,
        ndcg_at_k={k: v / n for k, v in ndcg_sum.items()},
        per_row=tuple(per_row),
    )


def load_rows(path: Path) -> list[RecallRow]:
    """从 jsonl 数据集加载评测行（packages/datasets/retrieval_golden.jsonl）。"""
    rows: list[RecallRow] = []
    with Path(path).open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            corpus = tuple(
                Candidate(
                    doc_id=c["doc_id"],
                    text=c["text"],
                    score=float(c["score"]),
                    source=c.get("source", "vector"),
                )
                for c in raw["corpus"]
            )
            rows.append(
                RecallRow(
                    row_id=str(raw["id"]),
                    query=str(raw["query"]),
                    grid=str(raw.get("grid", "")),
                    widget_type=str(raw.get("widget_type", "")),
                    corpus=corpus,
                    relevant=frozenset(raw["relevant"]),
                )
            )
    return rows


def rank_configs() -> dict[str, Callable[[str, tuple[Candidate, ...]], list[str]]]:
    """三种参与对比的排序配置（与 hybrid_search 生产路径同一套原语）。"""
    from services.retriever.hybrid_search import (
        bm25_rank,
        dedup,
        lexical_rerank,
        rrf_fuse_candidates,
    )

    def bm25_only(query: str, corpus: tuple[Candidate, ...]) -> list[str]:
        return [c.doc_id for c in bm25_rank(query, list(corpus))]

    def _fused(query: str, corpus: tuple[Candidate, ...]) -> list[Candidate]:
        return dedup(rrf_fuse_candidates(list(corpus), bm25_rank(query, list(corpus))))

    def rrf(query: str, corpus: tuple[Candidate, ...]) -> list[str]:
        return [c.doc_id for c in _fused(query, corpus)]

    def rrf_lexical(query: str, corpus: tuple[Candidate, ...]) -> list[str]:
        return [c.doc_id for c in lexical_rerank(query, _fused(query, corpus))]

    return {"bm25-only": bm25_only, "rrf": rrf, "rrf+lexical": rrf_lexical}


def compare_configs(
    rows: Sequence[RecallRow], k_values: tuple[int, ...] = (1, 3, 5)
) -> dict[str, RecallReport]:
    """对全部排序配置跑同一评测集，返回 {配置名: 报告}。"""
    configs = rank_configs()
    return {
        name: evaluate_recall(rows, lambda row, _f=f: _f(row.query, row.corpus),
                              k_values=k_values, config_name=name)
        for name, f in configs.items()
    }
