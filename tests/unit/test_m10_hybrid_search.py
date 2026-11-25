"""M10 混合检索纯逻辑测试（FR-3 / FR-4 / §8.2 A10–A16）。

硬过滤先于召回；RRF 复用 M03 slots.fuse_retrieval；快照可复现；
降级标记；空结果 HUMAN_REQUIRED；引用可溯源。
"""
from __future__ import annotations

from dataclasses import replace

from packages.agent_core.types import Candidate
from services.retriever.domain import RetrievalQuery
from services.retriever.hybrid_search import (
    budget_trim,
    dedup,
    hard_filter,
    rrf_fuse_candidates,
    search_in_memory,
)
from services.retriever.rows import HardFilterRow
from services.retriever.snapshot import freeze_snapshot


def _q(**overrides: object) -> RetrievalQuery:
    base = RetrievalQuery(
        grid="4x4",
        widget_type="calendar",
        capability=("date",),
        spec_hash="spec-1",
        recipe_version="v3",
        intent="日历 翻月",
        token_budget=1000,
    )
    return replace(base, **overrides)


def test_hard_filter_excludes_revoked_and_mismatched() -> None:
    rows = [
        HardFilterRow("a", "4x4", "calendar", False),
        HardFilterRow("b", "2x2", "calendar", False),
        HardFilterRow("c", "4x4", "calendar", True),
    ]
    assert hard_filter(rows, _q()) == ["a"]


def test_rrf_fuse_is_deterministic_and_fuses_two_lists() -> None:
    a = [Candidate("a", "ta", 0.9), Candidate("b", "tb", 0.8)]
    b = [Candidate("b", "tb", 0.7), Candidate("c", "tc", 0.6)]
    fused = rrf_fuse_candidates(a, b)
    assert [c.doc_id for c in fused] == [c.doc_id for c in rrf_fuse_candidates(a, b)]
    assert {c.doc_id for c in fused} == {"a", "b", "c"}
    # b 两路都命中，分数应高于只命中一路的 a
    assert next(c for c in fused if c.doc_id == "b").score > next(
        c for c in fused if c.doc_id == "a"
    ).score


def test_dedup_by_doc_id_keeps_first() -> None:
    assert [c.doc_id for c in dedup([Candidate("a", "1", 0.9), Candidate("a", "2", 0.8)])] == ["a"]


def test_budget_trim_caps_tokens() -> None:
    chunks = [Candidate("a", "0123456789", 5), Candidate("b", "0123456789", 5)]
    assert len(budget_trim(chunks, 3)) == 1


def test_empty_candidates_mark_empty_and_no_fabrication() -> None:
    result = search_in_memory(_q(), candidates=[])
    assert result.empty is True
    assert list(result.chunks) == []


def test_search_returns_citations_for_every_chunk() -> None:
    candidates = [Candidate("corpus-1", "text", 0.9, "bm25")]
    result = search_in_memory(_q(), candidates=candidates)
    assert len(result.citations) == len(result.chunks)
    assert result.citations[0].corpus_id == "corpus-1"
    assert result.degraded is False


def test_degraded_when_vector_unavailable() -> None:
    result = search_in_memory(_q(), candidates=[Candidate("c1", "t", 0.5)], vector_available=False)
    assert result.degraded is True
    assert result.chunks  # 仍返回 BM25 结果，不编造


def test_snapshot_freeze_is_content_addressed_and_stable() -> None:
    v = {"index": "1", "embedding": "e1", "bm25": "b1", "rerank": "r1"}
    a = freeze_snapshot(["a", "b"], v)
    b = freeze_snapshot(["a", "b"], v)
    assert a == b
    assert freeze_snapshot(["a", "c"], v) != a
    assert len(a) == 64  # sha256 hex
