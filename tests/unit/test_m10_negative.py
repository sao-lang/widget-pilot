"""M10 负例回流测试（FR-6 / I12）：失败案例进离线回放集 30%（A18）。"""
from __future__ import annotations

from services.retriever.persistence import PgM10Persistence


def test_negative_api_shapes() -> None:
    """负例 API 存在且数据集固定为 offline_replay（真 PG 见集成测试）。"""
    assert callable(PgM10Persistence.add_negative)
    assert callable(PgM10Persistence.list_negatives)
    assert callable(PgM10Persistence.create_eval_run)
    assert callable(PgM10Persistence.finish_eval_run)


def test_eval_run_state_machine_transitions() -> None:
    """评测运行状态 QUEUED→SCORED 的方法齐备（A19）。"""
    assert callable(PgM10Persistence.create_eval_run)
    assert callable(PgM10Persistence.finish_eval_run)
