"""M10 真 PG 集成测试（语料入库幂等 / 撤回即时失效 / 硬过滤 / 损坏链拒）。

验证 §8.2 A7/A8/A9/A10：入库幂等、撤回立即不可检索、硬过滤先于召回。
PG 不可达则 skip（不冒充通过）。前置：podman 起 PG + alembic upgrade head（0020）。
"""
from __future__ import annotations

import pytest

from services.retriever.domain import RetrievalQuery
from services.retriever.pg_store import PgCorpusStore
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_m10m11"


@pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪（需 podman + alembic upgrade head）")
class TestPgCorpusStore:
    """真 PG 语料存储。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE corpus_item, audit_event")

    def _seed(self, conn: object, bundle: str, spec_hash: str, grid: str = "4x4") -> None:
        """插一条 ACTIVE 语料（真 SQL）。"""
        pg_execute(
            conn,  # type: ignore[arg-type]
            "INSERT INTO corpus_item (corpus_id, bundle_id, owner_user_id, spec_hash, code_hash, dedup_key, "
            "grid, widget_type, recipe_version, quality_score, state, layer, spec_ref, source_ref, "
            "summary_ref, retrieval_snapshot, hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (f"c-{bundle}-{spec_hash}", bundle, "u-1", spec_hash, "ch", f"dedup-{bundle}-{spec_hash}",
             grid, "calendar", "v3", 0.9,
             "ACTIVE", "sample", "corpus/s", "corpus/c", "corpus/m", "snap-1", "h" * 64),
        )

    def test_hard_filter_excludes_revoked(self) -> None:
        """撤回后硬过滤立即排除（I3 / A8）。"""
        with pg_connection(PG_DSN) as conn:
            self._seed(conn, "b-1", "s-1")
        store = PgCorpusStore(PG_DSN)
        q = RetrievalQuery("4x4", "calendar", (), "s-1", "v3", "日历", 1000)
        assert any(c.doc_id == "c-b-1-s-1" for c in store.candidates(q))
        assert store.revoke(["c-b-1-s-1"]) == 1
        assert all(c.doc_id != "c-b-1-s-1" for c in store.candidates(q))
        assert store.revoke(["c-b-1-s-1"]) == 0  # 幂等

    def test_revoke_by_bundle_for_m09_deletion(self) -> None:
        """M09 删除事件接 M10 revoke（D-1 删除即失效）。"""
        with pg_connection(PG_DSN) as conn:
            self._seed(conn, "b-del", "s-del")
            self._seed(conn, "b-del", "s-del-2")  # 同 bundle 两条
        store = PgCorpusStore(PG_DSN)
        assert store.revoke_by_bundle("b-del") == 2
        q = RetrievalQuery("4x4", "calendar", (), "s-del", "v3", "日历", 1000)
        assert store.candidates(q) == []

    def test_candidates_respect_grid_and_widget_type(self) -> None:
        """硬过滤维度生效（I6 / A10）。"""
        with pg_connection(PG_DSN) as conn:
            self._seed(conn, "b-ok", "s-ok", grid="4x4")
            self._seed(conn, "b-no", "s-no", grid="2x2")
        store = PgCorpusStore(PG_DSN)
        q = RetrievalQuery("4x4", "calendar", (), "", "v3", "", 1000)
        ids = [c.doc_id for c in store.candidates(q)]
        assert "c-b-ok-s-ok" in ids and "c-b-no-s-no" not in ids

    def test_four_tuple_dedup_blocks_same_content_new_bundle(self) -> None:
        """B3：换 bundle_id 的同四元组内容被唯一约束拦（D-1 去重门真实生效）。"""
        from dataclasses import replace

        from services.retriever.domain import CorpusDraft, IngestionDecision

        store = PgCorpusStore(PG_DSN)
        draft = CorpusDraft(
            bundle_id="b-dup-1", spec_hash="s-dup", code_hash="c-dup",
            grid="4x4", widget_type="calendar", capability=("date",),
            spec_ref="corpus/s", source_ref="corpus/c", summary_ref="corpus/m",
            redacted_summary="日历控件", pii_count=0, attachment_original_present=False, retrieval_snapshot="snap",
        )
        store.upsert(draft, IngestionDecision("ALLOW", None, None, "ev"))
        # 同样四元组但换 bundle_id —— 必须幂等不产生第二条
        second = replace(draft, bundle_id="b-dup-2")
        store.upsert(second, IngestionDecision("ALLOW", None, None, "ev"))
        with pg_connection(PG_DSN) as conn:
            from tests.support.pg import pg_scalar
            count = pg_scalar(conn, "SELECT count(*) FROM corpus_item WHERE spec_hash = %s", ("s-dup",))
        assert count == 1


@pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")
class TestRetrieveFullCorpus:
    """B1 回归：M07 槽3 只传 query/top_k，retrieve 必须能取到任意 grid 的语料。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE corpus_item")

    def test_retrieve_with_empty_dimensions_finds_any_grid(self) -> None:
        from services.retriever.object_store import CorpusObjectPort
        from services.retriever.service import RetrievalService
        from tests.support.control_plane import AuditLedger as InMemoryAuditLedger

        # 用真 PG 种两条不同 grid 的 ACTIVE 语料（引用指向对象存储）
        with pg_connection(PG_DSN) as conn:
            for grid in ("4x4", "2x2"):
                pg_execute(
                    conn,
                    "INSERT INTO corpus_item (corpus_id, bundle_id, owner_user_id, spec_hash, code_hash, "
                    "dedup_key, grid, widget_type, recipe_version, quality_score, state, layer, "
                    "spec_ref, source_ref, summary_ref, retrieval_snapshot, hash) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (f"c-{grid}", f"b-{grid}", "u", f"s-{grid}", "ch", f"d-{grid}", grid,
                     "calendar", "v3", 0.9, "ACTIVE", "sample", "corpus/s", "corpus/c",
                     "corpus/m", "snap", "h" * 64),
                )

        class _Objects(CorpusObjectPort):
            def put_summary(self, bundle_id: str, text: str) -> str:
                return ""

            def get_summary(self, ref: str) -> str:
                return "真实摘要文本"  # 非对象 key，retrieve 视为已解析文本

        svc = RetrievalService(PgCorpusStore(PG_DSN), InMemoryAuditLedger(), _Objects())  # type: ignore[arg-type]
        hits = svc.retrieve("日历", top_k=5)
        assert len(hits) == 2  # 空维度不过滤，两条都命中（B1 修复验证）

    def test_grid_filter_still_applies_when_specified(self) -> None:
        store = PgCorpusStore(PG_DSN)
        from services.retriever.domain import RetrievalQuery

        with pg_connection(PG_DSN) as conn:
            pg_execute(
                conn,
                "INSERT INTO corpus_item (corpus_id, bundle_id, owner_user_id, spec_hash, code_hash, "
                "dedup_key, grid, widget_type, recipe_version, quality_score, state, layer, "
                "spec_ref, source_ref, summary_ref, retrieval_snapshot, hash) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                ("c-g", "b-g", "u", "s-g", "ch", "d-g", "4x4", "calendar", "v3", 0.9,
                 "ACTIVE", "sample", "corpus/s", "corpus/c", "corpus/m", "snap", "h" * 64),
            )
        assert len(store.candidates(RetrievalQuery("4x4", "", (), "", "", "", 100))) == 1
        assert len(store.candidates(RetrievalQuery("2x2", "", (), "", "", "", 100))) == 0


class TestUpsertReturnsRealRowId:
    """M6 回归：upsert 被去重键拦下时必须返回 DB 中真实存在的 corpus_id。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE corpus_item")

    def test_upsert_returns_existing_row_id_on_dedup_conflict(self) -> None:
        from dataclasses import replace

        from services.retriever.domain import CorpusDraft, IngestionDecision

        store = PgCorpusStore(PG_DSN)
        draft = CorpusDraft(
            bundle_id="b-A", spec_hash="s", code_hash="c", grid="4x4",
            widget_type="calendar", capability=("date",),
            spec_ref="s", source_ref="c", summary_ref="m", redacted_summary="日历",
            pii_count=0, attachment_original_present=False, retrieval_snapshot="snap",
        )
        first = store.upsert(draft, IngestionDecision("ALLOW", None, None, "ev"))
        second = store.upsert(replace(draft, bundle_id="b-B"), IngestionDecision("ALLOW", None, None, "ev"))
        assert second == first  # 不能返回按 b-B 算出的幽灵 id
        with pg_connection(PG_DSN) as conn:
            from tests.support.pg import pg_scalar
            exists = pg_scalar(conn, "SELECT count(*) FROM corpus_item WHERE corpus_id = %s", (second,))
        assert exists == 1  # 返回的 id 必须真实存在


@pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")
class TestAtomicRevokeWithAudit:
    """M5 回归：撤回 + 审计在同一事务，不留半截态。"""

    @pytest.fixture(autouse=True)
    def clean(self) -> None:
        with pg_connection(PG_DSN) as conn:
            pg_execute(conn, "TRUNCATE corpus_item, audit_event")

    def test_revoke_with_audit_writes_both(self) -> None:
        from services.control_plane.audit.pg_ledger import PgAuditLedger

        with pg_connection(PG_DSN) as conn:
            pg_execute(
                conn,
                "INSERT INTO corpus_item (corpus_id, bundle_id, owner_user_id, spec_hash, code_hash, "
                "dedup_key, grid, widget_type, recipe_version, quality_score, state, layer, "
                "spec_ref, source_ref, summary_ref, retrieval_snapshot, hash) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                ("c-at", "b-at", "u", "s-at", "ch", "d-at", "4x4", "calendar", "v3", 0.9,
                 "ACTIVE", "sample", "corpus/s", "corpus/c", "corpus/m", "snap", "h" * 64),
            )
        store = PgCorpusStore(PG_DSN)
        audit = PgAuditLedger(PG_DSN)
        count = store.revoke_by_bundle_with_audit("b-at", "curator-x", "gdpr", audit)
        assert count == 1
        from tests.support.pg import pg_scalar
        with pg_connection(PG_DSN) as conn:
            revoked = pg_scalar(conn, "SELECT count(*) FROM corpus_item WHERE bundle_id=%s AND revoked_at IS NOT NULL", ("b-at",))
            audited = pg_scalar(conn, "SELECT count(*) FROM audit_event WHERE action='CORPUS_REVOKE' AND actor=%s", ("curator-x",))
        assert revoked == 1 and audited == 1
        # 链完整（新 helper 复用 M04 hash 链算法）
        assert audit.chain_valid()
