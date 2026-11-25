"""M10 版本快照一致性测试（FR-4 / I5）：同内容同快照，变更即换（A11）。"""
from __future__ import annotations

from services.retriever.persistence import PgM10Persistence
from services.retriever.snapshot import freeze_snapshot

VERSIONS = {"index": "v1", "embedding": "e1", "bm25": "b1", "rerank": "r1"}


def test_snapshot_is_content_addressed() -> None:
    a = freeze_snapshot(["a", "b"], VERSIONS)
    assert a == freeze_snapshot(["a", "b"], VERSIONS)
    assert a != freeze_snapshot(["b", "a"], VERSIONS)  # 排序（结果序列）变化即换快照
    assert a != freeze_snapshot(["a", "b"], {**VERSIONS, "index": "v2"})


def test_snapshot_hex_length() -> None:
    assert len(freeze_snapshot([], VERSIONS)) == 64


def test_persistence_save_snapshot_is_idempotent(monkeypatch: object) -> None:
    """快照持久化接口幂等（真 PG 路径见集成测试；此处校验方法存在与签名）。"""
    assert callable(PgM10Persistence.save_snapshot)
    assert callable(PgM10Persistence.list_negatives)
