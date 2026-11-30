"""M10 检索服务装配（§4.3 入口）：注入真实 PG 存储 + 对象存储 + 审计 + 模型端口。

生产缺关键端口（corpus_store/objects/audit）fail-fast；embedding/rerank 端口缺端点时
走 `degraded=true` 的 BM25+硬过滤路径（不编造、不 fake），缺口登记模型文档。
"""
from __future__ import annotations

from dataclasses import replace

from packages.agent_core.errors import CoreError
from packages.agent_core.types import Candidate
from services.control_plane.audit.ledger import AuditLedgerPort
from services.retriever.domain import (
    IngestInput,
    IngestionDecision,
    RetrievalQuery,
    RetrievalResult,
)
from services.retriever.hybrid_search import search_in_memory
from services.retriever.ingestion_gate import evaluate, redact
from services.retriever.ports import (
    CorpusObjectPort,
    CorpusStorePort,
    EmbeddingPort,
    RerankPort,
)


class RetrievalService:
    """M10 检索/入库服务（生产注入真实 PG + 对象存储 + 审计，无内存桩）。"""

    def __init__(
        self,
        corpus_store: CorpusStorePort,
        audit: AuditLedgerPort,
        objects: CorpusObjectPort,
        *,
        embedding: EmbeddingPort | None = None,
        rerank: RerankPort | None = None,
        vector_available: bool = False,
    ) -> None:
        """构造服务：corpus_store/objects/audit 必填，缺失 fail-fast。

        Args:
            corpus_store: 真实语料存储（PgCorpusStore）。
            audit: 只追加审计账本（复用 M04 PgAuditLedger）。
            objects: 脱敏摘要对象读写（S3CorpusObjectStore）。
            embedding: 真实 embedding 端口（M20）；None 且 vector_available=True 时 fail-fast。
            rerank: 真实 rerank 端口（M20）。
            vector_available: 声明向量端点可用；True 但未注入 embedding → RuntimeError。
        """
        if corpus_store is None or audit is None or objects is None:
            raise RuntimeError("M10 生产装配缺少关键端口（corpus_store/objects/audit）")
        if vector_available and embedding is None:
            raise RuntimeError("M10 声明向量可用但未注入 EmbeddingPort——禁止 fake 向量")
        self._store = corpus_store
        self._audit = audit
        self._objects = objects
        self._embedding = embedding
        self._rerank = rerank
        self._vector_available = vector_available
        self.last_snapshot: str = ""
        """最近一次检索的 retrieval_snapshot（供装配层回灌复现指纹，C3/B4）。"""

    def search(self, query: RetrievalQuery) -> RetrievalResult:
        """硬过滤（PG）→ 融合 → 重排 → 裁剪 → 快照 → 读回真实摘要文本。

        rerank 端口透传给检索核心（contract f76a7264：修复注入未消费的闲置接线）。
        C5（contract f76a7264-breakpoint-fixes）：检索是增强槽（ADR-003 渐进披露、
        A17 无结果不编造）——端点 infra 故障（embedding/rerank/对象存储网络类）
        降级为 degraded 空结果 + 审计留证，不上抛炸生成（否则一次 /rerank 抖动 =
        任务 PEL 重投死循环）；business 类（契约违例）仍上抛，该炸就炸。
        """
        try:
            candidates = self._store.candidates(query)
            result = search_in_memory(
                query, candidates,
                vector_available=self._vector_available,
                rerank_port=self._rerank,
            )
            self.last_snapshot = result.retrieval_snapshot
            # B6：把引用的摘要文本读回（真实片段），不把对象 key 当证据注入 prompt。
            chunks = tuple(
                type(c)(c.chunk_ref, self._summary_text(c.text), c.token_count)
                for c in result.chunks
            )
        except CoreError as exc:
            if not exc.retryable:
                raise
            self._audit.append(
                "", "", "RETRIEVAL_DEGRADED", "DEGRADED",
                {"code": exc.code, "reason": exc.message[:200]}, "",
            )
            return RetrievalResult(
                chunks=(), retrieval_snapshot="", citations=(),
                empty=True, degraded=True, cache_hit=False,
            )
        return RetrievalResult(
            chunks, result.retrieval_snapshot, result.citations,
            result.empty, result.degraded, result.cache_hit,
        )

    def _summary_text(self, candidate_text: str) -> str:
        """解析候选文本：对象引用读回真实摘要；已是文本则原样（不编造、不误读）。

        PG 存储的候选 text 是 `corpus/*#sha256:*` 引用；测试注入的候选可直接是文本。
        """
        if "#sha256:" not in candidate_text:
            return candidate_text
        # M7：hash 篡改（ValueError/CONTRACT_MISMATCH）必须上抛，禁止静默吞成空串
        # 让对象替换变成「不可观测的内容消失」。网络/IO 失败（OSError）同样上抛；
        # 调用方（worker 主循环）捕获并留日志/PEL，不在本层假装检索成功或假承诺 notice。
        return self._objects.get_summary(candidate_text)

    def retrieve(self, query: str, top_k: int) -> list[Candidate]:
        """M07 RetrievalPort 鸭子兼容：按查询串返回 top-k 候选。

        B1：装配层只传 (text, top_k)，无 grid/widget_type；此处用**全语料**查询
        （grid/widget_type 留空 = 不过滤这两维），避免硬编码 4x4/custom 导致
        绝大多数语料检索不到。真实维度过滤由有上下文的 `search(query)` 承担。
        """
        rq = RetrievalQuery(
            grid="", widget_type="", capability=(),
            spec_hash="", recipe_version="", intent=query, token_budget=top_k * 64,
        )
        result = self.search(rq)
        usable = [c for c in result.chunks if c.text]
        return [
            Candidate(c.chunk_ref, c.text, 1.0 / (i + 1), "m10")
            for i, c in enumerate(usable[:top_k])
        ]

    def ingest(self, value: IngestInput) -> IngestionDecision:
        """入库门禁 + 脱敏对象写入 + 审计留证（D-1 六门全过才 ACTIVE）。"""
        decision = evaluate(value)
        if decision.allowed:
            draft = redact(value)
            # B9：只写脱敏产物，原始 spec_text 禁止落盘（D-1 红线）。
            summary_ref = self._objects.put_summary(value.bundle_id, draft.redacted_summary)
            draft = replace(draft, summary_ref=summary_ref)
            corpus_id = self._store.upsert(draft, decision)
            self._audit.append(
                value.bundle_id, "", "CORPUS_INGEST", "ALLOW",
                {"bundle_id": value.bundle_id, "corpus_id": corpus_id}, "",
            )
            return IngestionDecision("ALLOW", corpus_id, None, decision.evidence_ref)
        self._audit.append(
            value.bundle_id, "", "CORPUS_INGEST", "REJECT",
            {"bundle_id": value.bundle_id, "reason": decision.reject_reason or ""}, "",
        )
        return decision

    def revoke_by_bundle(self, bundle_id: str, actor: str, reason: str) -> int:
        """M09 删除事件接线：撤回 + 审计（D-1 删除即失效）。

        M5：生产 PgCorpusStore 提供 `revoke_by_bundle_with_audit`，撤回与审计在
        同一事务提交；测试桩无此方法时退回两步（桩无崩溃窗口，不影响断言）。
        """
        composite = getattr(self._store, "revoke_by_bundle_with_audit", None)
        if composite is not None:
            from services.control_plane.audit.pg_ledger import PgAuditLedger

            if isinstance(self._audit, PgAuditLedger):
                return int(composite(bundle_id, actor, reason, self._audit))
        count = self._store.revoke_by_bundle(bundle_id)
        self._audit.append(
            actor, "", "CORPUS_REVOKE", "ALLOW",
            {"bundle_id": bundle_id, "affected": count, "reason": reason}, "",
        )
        return count
