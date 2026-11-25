"""M10 检索端口 M20 真实实现（EmbeddingPort/RerankPort/NerPort）行为测试。

HTTP 打桩只 monkeypatch 本包 ``_post_json`` 出口（零外呼 I11）。
"""
from __future__ import annotations

import pytest

import packages.agent_core.model.providers.embedding as emb_mod
from packages.agent_core.model.providers.embedding import (
    HttpCorpusEmbedder,
    HttpNer,
    HttpReranker,
    cosine_similarity,
)
from packages.agent_core.types import Candidate


class _Provider:
    """最小 EmbeddingProvider 形状（字段对齐契约）。"""

    name = "emb_a"
    base_url = "https://emb.example.com/v1"
    api_key_ref = "env:EMB_A_API_KEY"
    model_id = "emb-a-v3"
    dim = 3
    cost_per_1m_tokens = 0.01
    rerank_model_id = ""
    ner_model_id = ""


@pytest.fixture()
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMB_A_API_KEY", "k-test")


def test_cosine_similarity_dims_mismatch_returns_zero() -> None:
    """维度不可比返回 0.0（调用方按级联降级，不冒充相似）。"""
    assert cosine_similarity((1.0, 0.0), (1.0, 0.0, 0.0)) == 0.0


def test_corpus_embedder_contract(monkeypatch: pytest.MonkeyPatch, _key: None) -> None:
    """EmbeddingPort 契约：embed → tuple[float,...]；similarity 余弦。"""
    monkeypatch.setattr(
        emb_mod,
        "_post_json",
        lambda b, k, p, body: {"data": [{"embedding": [1.0, 0.0, 0.0]}]},
    )
    embedder = HttpCorpusEmbedder(_Provider())  # type: ignore[arg-type]
    vec = embedder.embed("月视图日历")
    assert vec == (1.0, 0.0, 0.0)
    assert embedder.similarity(vec, (1.0, 0.0, 0.0)) == pytest.approx(1.0)


def test_reranker_orders_by_relevance(monkeypatch: pytest.MonkeyPatch, _key: None) -> None:
    """RerankPort 契约：乱序 results 也按 relevance_score 降序重排（复审 M4）。"""
    monkeypatch.setattr(
        emb_mod,
        "_post_json",
        lambda b, k, p, body: {"results": [
            {"index": 0, "relevance_score": 0.4},
            {"index": 1, "relevance_score": 0.1},
            {"index": 2, "relevance_score": 0.9},
        ]},
    )
    reranker = HttpReranker(_Provider())  # type: ignore[arg-type]
    candidates = [
        Candidate(doc_id="d0", text="a", score=0.1),
        Candidate(doc_id="d1", text="b", score=0.2),
        Candidate(doc_id="d2", text="c", score=0.3),
    ]
    out = reranker.rerank("q", candidates)
    assert [c.doc_id for c in out] == ["d2", "d0", "d1"]  # 乱序 results 仍按分数降序
    assert out[0].score == pytest.approx(0.9)


def test_reranker_coverage_mismatch_raises(monkeypatch: pytest.MonkeyPatch, _key: None) -> None:
    """复审 M4：results 覆盖不全 → CONTRACT_MISMATCH（不静默丢候选）。"""
    monkeypatch.setattr(
        emb_mod,
        "_post_json",
        lambda b, k, p, body: {"results": [{"index": 0, "relevance_score": 0.9}]},
    )
    reranker = HttpReranker(_Provider())  # type: ignore[arg-type]
    candidates = [
        Candidate(doc_id="d0", text="a", score=0.1),
        Candidate(doc_id="d1", text="b", score=0.2),
    ]
    with pytest.raises(Exception) as exc:
        reranker.rerank("q", candidates)
    assert getattr(exc.value, "code", "") == "CONTRACT_MISMATCH"


def test_embedder_dim_mismatch_raises(monkeypatch: pytest.MonkeyPatch, _key: None) -> None:
    """复审 Minor：返回维度 ≠ 配置 dim → CONTRACT_MISMATCH（fail-closed）。"""
    monkeypatch.setattr(
        emb_mod,
        "_post_json",
        lambda b, k, p, body: {"data": [{"embedding": [1.0, 0.0]}]},  # 2 维 ≠ dim 3
    )
    embedder = HttpCorpusEmbedder(_Provider())  # type: ignore[arg-type]
    with pytest.raises(Exception) as exc:
        embedder.embed("月视图日历")
    assert getattr(exc.value, "code", "") == "CONTRACT_MISMATCH"


def test_reranker_bad_index_raises(monkeypatch: pytest.MonkeyPatch, _key: None) -> None:
    """畸形响应（index 越界）→ CONTRACT_MISMATCH，不静默吞。"""
    monkeypatch.setattr(
        emb_mod,
        "_post_json",
        lambda b, k, p, body: {"results": [{"index": 9, "relevance_score": 0.9}]},
    )
    reranker = HttpReranker(_Provider())  # type: ignore[arg-type]
    with pytest.raises(Exception) as exc:
        reranker.rerank("q", [Candidate(doc_id="d0", text="a", score=0.1)])
    assert getattr(exc.value, "code", "") == "CONTRACT_MISMATCH"


def test_ner_detect_contract(monkeypatch: pytest.MonkeyPatch, _key: None) -> None:
    """NerPort 契约：POST /ner → [{label, start, end, text}]（追加层，不削规则门禁）。"""
    monkeypatch.setattr(
        emb_mod,
        "_post_json",
        lambda b, k, p, body: {"entities": [
            {"label": "PERSON", "start": 0, "end": 3, "text": "张三"},
        ]},
    )
    ner = HttpNer(_Provider())  # type: ignore[arg-type]
    out = ner.detect("张三住在朝阳")
    assert out[0]["label"] == "PERSON"
    assert ner.version == "emb-a-v3"
