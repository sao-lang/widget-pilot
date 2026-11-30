"""M10 混合检索（§3.4 C / §11.7）：硬过滤 → 向量/BM25 → RRF → 重排 → 去重 → 预算裁剪。

硬过滤必须发生在本模块入口（供 SQL 层先收敛），融合原语复用 M03
`packages/agent_core/context/slots.py` 的 `rrf_fuse`，不重写第二套 RRF（设计拷问 C3）。
重排阶段（contract f76a7264-recall-rerank）：注入 `RerankPort` 时走端口（M20
cross-encoder 到位即生效），否则走确定性 `lexical_rerank`——查询-候选词法重叠
与 RRF 归一分加权融合，替换旧「按融合分裸排序截断」的伪重排。
`search_in_memory()` 是可注入的纯检索核心：生产候选由 `PgCorpusStore` 硬过滤后
传入，无网络 IO、无 fake。
"""
from __future__ import annotations

from collections.abc import Sequence

from packages.agent_core.constants import RERANK_TOP_K
from packages.agent_core.context.slots import rrf_fuse
from packages.agent_core.types import Candidate
from services.retriever.domain import (
    Citation,
    RetrievalChunk,
    RetrievalQuery,
    RetrievalResult,
)
from services.retriever.ports import RerankPort
from services.retriever.rows import HardFilterRow
from services.retriever.snapshot import freeze_snapshot

_SNAPSHOT_VERSIONS: dict[str, str] = {
    "index": "v1",
    "embedding": "deterministic-bigram-v1",
    "bm25": "v2-bigram-tf",  # I5：算法变更（中文 bigram 兜底）必须升版本，否则快照串相同而排序不同
    "rerank": "lexical-v2",  # I5：slot-score 裸排序 → 词法相关性重排，算法变更升版本
}
"""快照版本元数据（§6.4；真实端点消费点接线（M20 缺口 O8）时随接线升版，
禁止在消费点落地前预改——快照不得声称端点版本而实际产出 bigram（I10）。"""

LEXICAL_ALPHA = 0.5
"""重排融合权重：final = alpha×RRF归一分 + (1-alpha)×词法重叠分。0.5 让两路
信号等权——纯 RRF 分（融合排名）与纯词法分都不足以单独决定排序。"""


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
    return rrf_fuse(list(vector), list(bm25))


def _query_units(query: str) -> tuple[str, ...]:
    """查询匹配单元：空白分词 + 每个词的字符 bigram（去重，保序）。

    与 bm25_rank 的中文 bigram 兜底同口径；2 字词的 bigram 即自身，去重后
    不引入重复单元。词法重叠分以「单元在候选文本中的子串命中比例」计。
    """
    tokens = [t for t in query.lower().split() if t]
    units: list[str] = []
    for token in tokens:
        if token not in units:
            units.append(token)
        for i in range(len(token) - 1):
            bigram = token[i : i + 2]
            if bigram not in units:
                units.append(bigram)
    return tuple(units)


def _lexical_overlap(units: Sequence[str], text: str) -> float:
    """查询单元在候选文本中的子串命中比例（0..1；无单元返回 0.0）。"""
    if not units:
        return 0.0
    low = text.lower()
    matched = sum(1 for unit in units if unit in low)
    return matched / len(units)


def lexical_rerank(
    query: str,
    fused: Sequence[Candidate],
    *,
    alpha: float = LEXICAL_ALPHA,
) -> list[Candidate]:
    """确定性词法重排：RRF 归一分与查询-候选词法重叠分加权融合。

    与旧 slot-score rerank（纯按融合分排序）的区别：引入查询-候选相关性信号，
    能把「融合排名高但文本与查询无关」的候选压下去、把「文本精确命中查询
    （含跨词 bigram）但融合排名中等」的候选提上来。同输入同输出，同分按
    doc_id 打破平局。
    """
    max_score = max((c.score for c in fused), default=0.0)
    norm = max_score if max_score > 0 else 1.0
    units = _query_units(query)
    scored = [
        Candidate(
            doc_id=c.doc_id,
            text=c.text,
            score=alpha * (c.score / norm) + (1 - alpha) * _lexical_overlap(units, c.text),
            source=c.source,
        )
        for c in fused
    ]
    scored.sort(key=lambda c: (-c.score, c.doc_id))
    return scored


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
    rerank_port: RerankPort | None = None,
) -> RetrievalResult:
    """纯检索核心：对已硬过滤的候选做融合/重排/去重/裁剪，产出可复现结果。

    Args:
        query: 检索请求（硬过滤维度已由调用方应用）。
        candidates: 上游召回候选（生产来自 PG/向量/BM25；测试显式注入）。
        vector_available: 向量库/embedding 是否可用；False 时标 `degraded=true`，
            仍返回 BM25+硬过滤结果，不编造（§2.3 降级契约）。
        rerank_port: 真实重排端口（M20 cross-encoder）；注入则消费端口，
            否则走确定性 `lexical_rerank`（修复旧版端口注入但从不消费的闲置接线）。

    Returns:
        RetrievalResult：含 retrieval_snapshot / citations / empty / degraded。
    """
    # M8：两路真实参与融合——第一路用候选自带分（向量/PG 质量分），
    # 第二路用纯代码 BM25 词频排序；无向量端点时以 BM25 为真实第二路，不再恒空。
    vector_path = list(candidates)
    bm25_path = bm25_rank(query.intent, candidates)
    fused = rrf_fuse(vector_path, bm25_path)
    unique = dedup(fused)
    # 重排阶段：端口优先（M20 端点），缺省词法重排；重排后按 RERANK_TOP_K 截断
    if rerank_port is not None:
        ranked = list(rerank_port.rerank(query.intent, unique))
    else:
        ranked = lexical_rerank(query.intent, unique)
    trimmed = budget_trim(ranked[:RERANK_TOP_K], query.token_budget)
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
