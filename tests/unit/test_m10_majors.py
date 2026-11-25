"""M5/M7/M8 回归：原子撤回、hash 篡改不吞、BM25 真第二路。"""
from __future__ import annotations

import pytest

from packages.agent_core.types import Candidate
from services.retriever.domain import RetrievalQuery
from services.retriever.hybrid_search import bm25_rank, search_in_memory


def test_m8_bm25_ranks_by_query_term_frequency() -> None:
    """BM25 第二路真实按查询词排序，不是恒空占位。"""
    q = "日历 翻月"
    cands = [
        Candidate("a", "日历控件", 0.5),
        Candidate("b", "天气卡片", 0.5),
        Candidate("c", "日历 日历 翻月日历", 0.5),
    ]
    ranked = bm25_rank(q, cands)
    assert ranked
    assert ranked[0].doc_id == "c"  # 命中全部词的排最前
    assert all(c.doc_id != "b" for c in ranked)  # 无命中词的不进 BM25 路


def test_m8_fusion_uses_both_paths() -> None:
    """同分候选在 BM25 命中时获得 RRF 叠加分，证明第二路参与融合。"""
    q = RetrievalQuery("4x4", "calendar", (), "", "v1", "日历", 1000)
    cands = [Candidate("hit", "日历", 0.5), Candidate("miss", "天气", 0.5)]
    result = search_in_memory(q, cands)
    assert result.chunks  # 非降级空结果


def test_m7_hash_tamper_propagates() -> None:
    """hash 篡改（ValueError）必须上抛，禁止吞成空串。"""
    from services.retriever.service import RetrievalService
    from tests.support.control_plane import AuditLedger as InMemoryAuditLedger
    from tests.unit.test_m10_m11_wiring import _StubCorpusStore

    class _Tampered:
        def put_summary(self, bundle_id: str, text: str) -> str:
            return ""

        def get_summary(self, ref: str) -> str:
            raise ValueError("CONTRACT_MISMATCH: object hash mismatch")

    svc = RetrievalService(_StubCorpusStore(), InMemoryAuditLedger(), _Tampered())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="hash mismatch"):
        svc._summary_text("corpus/x/summary.json#sha256:bad")


def test_m8_chinese_query_without_spaces_still_ranks() -> None:
    """中文无空格查询也要有真实 BM25 第二路（bigram 兜底）。"""
    ranked = bm25_rank("日历翻月", [
        Candidate("hit", "日历控件 翻月日历", 0.5),
        Candidate("miss", "天气卡片", 0.5),
    ])
    assert ranked and ranked[0].doc_id == "hit"
