"""M10 快照/负例/评测运行真 PG 持久化测试（B7 / I12 / A19）。

PG 不可达则 skip。前置：迁移 0020。
"""
from __future__ import annotations

import pytest

from services.retriever.persistence import PgM10Persistence
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_m10m11"


@pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")
class TestPgM10Persistence:
    """真 PG 读写与幂等。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE retrieval_snapshot, negative_example, eval_run")

    def test_snapshot_save_is_idempotent_and_readable(self) -> None:
        p = PgM10Persistence(PG_DSN)
        p.save_snapshot("snap-1", {"index": "v1"}, "index/snap-1/manifest.json")
        p.save_snapshot("snap-1", {"index": "v1"}, "index/snap-1/manifest.json")
        with pg_connection(PG_DSN) as conn:
            from tests.support.pg import pg_scalar
            count = pg_scalar(conn, "SELECT count(*) FROM retrieval_snapshot WHERE id = %s", ("snap-1",))
        assert count == 1

    def test_negative_reflux_and_readback(self) -> None:
        p = PgM10Persistence(PG_DSN)
        neg_id = p.add_negative("s-1", "INFINITE_LOOP", "RETRY_EXHAUSTED", "eval/negative/n1.json")
        assert neg_id
        assert p.list_negatives("s-1") == [neg_id]  # I12：失败数 = 负例数

    def test_eval_run_queued_to_scored(self) -> None:
        p = PgM10Persistence(PG_DSN)
        run_id = p.create_eval_run("offline_replay", "RECIPE", times=5)
        p.finish_eval_run(run_id, "GATE_OK", "eval/runs/r1/report.json")
        with pg_connection(PG_DSN) as conn:
            from tests.support.pg import pg_fetchone
            row = pg_fetchone(conn, "SELECT state, gate_verdict FROM eval_run WHERE eval_run_id = %s", (run_id,))
        assert row == ("SCORED", "GATE_OK")
