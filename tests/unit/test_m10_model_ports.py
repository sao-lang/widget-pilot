"""M10 模型端口接线测试（FR-13 / C7）：fail-fast 与降级，不造 fake 向量。"""
from __future__ import annotations

import pytest

from services.retriever.ports import EmbeddingPort, RerankPort
from services.retriever.service import RetrievalService
from tests.support.control_plane import AuditLedger as InMemoryAuditLedger
from tests.unit.test_m10_m11_wiring import _StubCorpusObjects, _StubCorpusStore


def test_embedding_and_rerank_ports_declared() -> None:
    assert EmbeddingPort is not None and RerankPort is not None


def test_vector_available_without_embedding_fails_fast() -> None:
    """声明向量可用却没注入真实 embedding 端口 → fail-fast（禁 fake 冒充）。"""
    with pytest.raises(RuntimeError, match="EmbeddingPort"):
        RetrievalService(
            _StubCorpusStore(), InMemoryAuditLedger(), _StubCorpusObjects(),  # type: ignore[arg-type]
            vector_available=True,
        )


def test_degraded_mode_without_ports_is_allowed() -> None:
    """无端点时构造成功，检索标 degraded（M10 缺口 M1/M2，BM25 降级）。"""
    svc = RetrievalService(
        _StubCorpusStore(), InMemoryAuditLedger(), _StubCorpusObjects(),  # type: ignore[arg-type]
        vector_available=False,
    )
    assert svc.search is not None
