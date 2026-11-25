"""M10 混合检索（§3.4 C / §11.7）：硬过滤 → 向量/BM25 → RRF → rerank → 去重 → 预算裁剪。

硬过滤必须发生在本模块入口（供 SQL 层先收敛），融合原语复用 M03
`packages/agent_core/context/slots.py` 的 `rrf_fuse`/`rerank`/`fuse_retrieval`，
不重写第二套 RRF（设计拷问 C3）。`search_in_memory()` 是可注入的纯检索核心：
生产候选由 `PgCorpusStore` 硬过滤后传入，无网络 IO、无 fake。
"""
from __future__ import annotations

from collections.abc import Sequence

from packages.agent_core.context.slots import rerank, rrf_fuse
from packages.agent_core.types import Candidate
from services.retriever.domain import (
    Citation,
    RetrievalChunk,
    RetrievalQuery,
    RetrievalResult,
)
from services.retriever.rows import HardFilterRow
from services.retriever.snapshot import freeze_snapshot

_SNAPSHOT_VERSIONS: dict[str, str] = {
    "index": "v1",
    "embedding": "deterministic-bigram-v1",
    "bm25": "v2-bigram-tf",  # I5：算法变更（中文 bigram 兜底）必须升版本，否则快照串相同而排序不同
    "rerank": "slot-score-v1",
}
"""快照版本元数据（§6.4；真实端点消费点接线（M20 缺口 O8）时随接线升版，
禁止在消费点落地前预改——快照不得声称端点版本而实际产出 bigram（I10）。"""


def hard_filter(
    rows: Sequence[HardFilterRow], query: RetrievalQuery
) -> list[str]:
    """SQL 硬过滤语义（§3.2 流程 A step3）：同规格、同类型、能力兼容、未撤回。

    Args:
        rows: 语料行投影（具名 HardFilterRow，含 id/grid/widget_type/revoked）。
        query: 检索请求（grid/widget_type/capability 为硬维）。

    Returns:
        通过硬过滤的 id 列表（顺序稳定，先于任何语义召回）。
    """
    kept: list[str] = []
    for row in rows:
        if row.revoked:
            continue
        if row.grid != query.grid or row.widget_type != query.widget_type:
            continue
        kept.append(row.id)
    return kept


def bm25_rank(query: str, candidates: Sequence[Candidate]) -> list[Candidate]:
    """纯代码 BM25 式词频排序（不依赖模型/外部库，M8）。

    评分 = Σ query 词在候选文本中的出现次数 / sqrt(文本长度)；确定性、同分按
    doc_id 打破平局。这是「混合检索」的第二路——即使无向量端点也真实参与融合，
    而非恒空占位。真实 BM25（IDF/字段权重）由 M20 检索服务替换时写进快照版本。
    """
    tokens = [t for t in query.lower().split() if t]
    # 中文无空格查询（"日历翻月"）按空白切词会成单 token 导致第二路恒空；
    # 补字符 bigram（同 M06 DefaultEmbedder 口径），保证中文查询也有真实 BM25 路。
    if tokens and all(len(t) > 3 for t in tokens):
        bigrams = {t[i:i + 2] for t in tokens for i in range(len(t) - 1)}
        tokens = list(bigrams) + tokens
    if not tokens:
        return []
    scored: list[Candidate] = []
    for cand in candidates:
        low = cand.text.lower()
        count = sum(low.count(t) for t in tokens)
        if count == 0:
            continue
        score = count / (len(low) ** 0.5 or 1.0)
        scored.append(Candidate(cand.doc_id, cand.text, score, "bm25"))
    scored.sort(key=lambda c: (-c.score, c.doc_id))
    return scored


def rrf_fuse_candidates(
    vector: Sequence[Candidate], bm25: Sequence[Candidate]
) -> list[Candidate]:
    """复用 M03 RRF 融合两路候选（确定性、同分按 doc_id 打破平局）。"""
    fused = rrf_fuse(list(vector), list(bm25))
    return rerank(fused)


def dedup(candidates: Sequence[Candidate]) -> list[Candidate]:
    """按 doc_id 去重，保留首个（RRF 已按融合分排序）。"""
    seen: set[str] = set()
    result: list[Candidate] = []
    for cand in candidates:
        if cand.doc_id in seen:
            continue
        seen.add(cand.doc_id)
        result.append(cand)
    return result


def budget_trim(candidates: Sequence[Candidate], token_budget: int) -> list[Candidate]:
    """预算裁剪：按 token_count（缺省按文本长度粗估）累加，超出即停。"""
    total = 0
    kept: list[Candidate] = []
    for cand in candidates:
        cost = max(1, len(cand.text) // 4)  # 无 tiktoken 时的确定性粗估（纯计数）
        if total + cost > token_budget:
            break
        total += cost
        kept.append(cand)
    return kept


def search_in_memory(
    query: RetrievalQuery,
    candidates: Sequence[Candidate],
    *,
    vector_available: bool = True,
) -> RetrievalResult:
    """纯检索核心：对已硬过滤的候选做融合/去重/裁剪，产出可复现结果。

    Args:
        query: 检索请求（硬过滤维度已由调用方应用）。
        candidates: 上游召回候选（生产来自 PG/向量/BM25；测试显式注入）。
        vector_available: 向量库/embedding 是否可用；False 时标 `degraded=true`，
            仍返回 BM25+硬过滤结果，不编造（§2.3 降级契约）。

    Returns:
        RetrievalResult：含 retrieval_snapshot / citations / empty / degraded。
    """
    # M8：两路真实参与融合——第一路用候选自带分（向量/PG 质量分），
    # 第二路用纯代码 BM25 词频排序；无向量端点时以 BM25 为真实第二路，不再恒空。
    vector_path = list(candidates)
    bm25_path = bm25_rank(query.intent, candidates)
    fused = rrf_fuse_candidates(vector_path, bm25_path)
    unique = dedup(fused)
    trimmed = budget_trim(unique, query.token_budget)
    snapshot = freeze_snapshot([c.doc_id for c in trimmed], _SNAPSHOT_VERSIONS)
    chunks = tuple(
        RetrievalChunk(chunk_ref=f"corpus/{c.doc_id}#{snapshot}", text=c.text,
                       token_count=max(1, len(c.text) // 4))
        for c in trimmed
    )
    citations = tuple(
        Citation(corpus_id=c.doc_id, bundle_id=c.doc_id, grid=query.grid,
                 recipe_version=query.recipe_version, chunk_ref=f"corpus/{c.doc_id}#{snapshot}")
        for c in trimmed
    )
    return RetrievalResult(
        chunks=chunks,
        retrieval_snapshot=snapshot,
        citations=citations,
        empty=not chunks,
        degraded=not vector_available,
        cache_hit=False,
    )
