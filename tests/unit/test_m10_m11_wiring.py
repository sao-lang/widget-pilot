"""M10/M11 跨模块接线测试（FR-11）：RetrievalPort 注入 + M09 删除接 M10 revoke。

生产装配用真实 PG/审计，本单测用 tests/support 显式注入的桩验证接线契约
（不写测试兼容代码进源码）。
"""
from __future__ import annotations

from packages.agent_core.types import Candidate, Input
from services.control_plane.bundles.corpus_link import make_m10_corpus_link
from services.orchestrator.worker import enrich_input_ports
from services.retriever.service import RetrievalService
from tests.support.control_plane import AuditLedger as InMemoryAuditLedger


class _StubCorpusStore:
    """tests-only 语料存储桩：记录撤回调用，返回固定候选。"""

    def __init__(self) -> None:
        self.revoked: list[str] = []

    def upsert(self, draft: object, decision: object) -> str:
        return "c-1"

    def revoke(self, corpus_ids: list[str]) -> int:
        self.revoked.extend(corpus_ids)
        return len(corpus_ids)

    def revoke_by_bundle(self, bundle_id: str) -> int:
        self.revoked.append(bundle_id)
        return 1

    def candidates(self, query: object) -> list[Candidate]:
        return [Candidate("c-1", "text", 0.9, "bm25")]


class _StubCorpusObjects:
    """tests-only 对象存储桩：记录写入的摘要文本，读回同一文本。"""

    def __init__(self) -> None:
        self.texts: dict[str, str] = {}

    def put_summary(self, bundle_id: str, text: str) -> str:
        ref = f"corpus/{bundle_id}/summary.json#sha256:test"
        self.texts[ref] = text
        return ref

    def get_summary(self, ref: str) -> str:
        return self.texts.get(ref, "")


def test_retrieval_service_satisfies_m07_port() -> None:
    """RetrievalService.retrieve 返回 Candidate（M07 槽3 鸭子兼容）。"""
    service = RetrievalService(_StubCorpusStore(), InMemoryAuditLedger(), _StubCorpusObjects())  # type: ignore[arg-type]
    candidates = service.retrieve("日历", top_k=3)
    assert candidates
    assert all(isinstance(c, Candidate) for c in candidates)
    assert len(candidates) <= 3


def test_retrieval_port_injects_into_input() -> None:
    """真调 worker.enrich_input_ports（非 tautology）：端口确实注入 Input。"""
    service = RetrievalService(_StubCorpusStore(), InMemoryAuditLedger(), _StubCorpusObjects())  # type: ignore[arg-type]
    inp = Input(text="日历")
    enriched = enrich_input_ports(inp, object(), object(), service)  # type: ignore[arg-type]
    assert enriched.retrieval_port is service
    import pytest
    with pytest.raises(RuntimeError, match="关键端口"):
        enrich_input_ports(inp, None, object(), service)  # type: ignore[arg-type]


def test_m09_deletion_wires_to_m10_revoke_and_audit() -> None:
    """M09 删除 → M10 撤回 + 审计（D-1 删除即失效，不再是空审计占位）。"""
    store = _StubCorpusStore()
    audit = InMemoryAuditLedger()
    service = RetrievalService(store, audit, _StubCorpusObjects())  # type: ignore[arg-type]
    link = make_m10_corpus_link(service, audit)  # type: ignore[arg-type]
    link.on_bundle_deleted("bundle-x")
    assert store.revoked == ["bundle-x"]
    assert any(row.action == "bundle_corpus_invalidate" for row in audit._rows)
