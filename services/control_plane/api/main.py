"""control-plane API 入口（M01 §4.1 full 组 :8000）。

M04 落地后：挂载 M04 REST 路由（§4.1），生产用真实 PG 存储（users/sessions），
保留 /healthz /readyz 探针（M01）。DATABASE_URL 与 JWT_SECRET 从环境注入
（12-factor，M01 §4.3）；缺任一则拒绝启动（安全/数据门禁）。
"""

from __future__ import annotations

import os
from typing import cast

from fastapi import FastAPI

from services._health import create_health_app
from services.control_plane.accounts.constants import SSE_WINDOW_N
from services.control_plane.accounts.pg_stores import PgUserStore
from services.control_plane.api.server import create_app as create_m04_app
from services.control_plane.attachments.events import RedisEventSink
from services.control_plane.attachments.pg_stores import PgAttachmentStore
from services.control_plane.attachments.processor_adapter import RealProcessor
from services.control_plane.attachments.s3_store import S3ObjectStore
from services.control_plane.attachments.service import AttachmentService
from services.control_plane.attachments.tenant_guard import SessionTenantGuard
from services.control_plane.audit.pg_ledger import PgAuditLedger
from services.control_plane.bundles.adoption import M07ArtifactAdoption
from services.control_plane.bundles.corpus_link import make_m10_corpus_link
from services.control_plane.bundles.m04_events import M04ArtifactSink
from services.control_plane.bundles.pg_store import PgBundleStore
from services.control_plane.bundles.service import BundleService
from services.control_plane.sessions.pg_history import PgEventHistoryStore
from services.control_plane.sessions.pg_stores import PgSessionStore
from services.control_plane.sessions.sse import (
    RedisEventSource,
    RedisEventTail,
    StreamReader,
)
from services.control_plane.traces.span_sink import PgSpanTracer
from services.control_plane.turns.branch import BranchService
from services.control_plane.turns.pg_branch import PgBranchAudit, PgBranchStore
from services.orchestrator.adapters import RedisEventBus, make_event_decoder
from services.orchestrator.dispatcher import TASK_QUEUE_KEY, RedisTaskQueue
from services.orchestrator.memory.pg_stores import PgPreferenceStore, PgProcedureStore
from services.orchestrator.tasks.events import HistorySeqWatermark, RedisSeqAllocator
from services.orchestrator.tasks.pg_stores import PgGenerationTaskStore, PgTaskTurnStore

# 环境变量名（结构性字面量集中一处）
_ENV_JWT_SECRET = "JWT_SECRET"
_ENV_DATABASE_URL = "DATABASE_URL"
_ENV_REDIS_URL = "REDIS_URL"
def create_prod_app() -> FastAPI:
    """构造生产 app：健康探针 + M04 路由 + 真实 PG 存储。

    Raises:
        RuntimeError: JWT_SECRET 或 DATABASE_URL 未配置（安全/数据门禁，
            无密钥或不明确数据库不启动）。
    """
    secret = os.getenv(_ENV_JWT_SECRET)
    database_url = os.getenv(_ENV_DATABASE_URL)
    if not secret:
        raise RuntimeError(f"{_ENV_JWT_SECRET} must be set")
    if not database_url:
        raise RuntimeError(f"{_ENV_DATABASE_URL} must be set")

    dsn = database_url  # 各存储统一经 services.control_plane.db.sync_dsn 归一化
    redis_url = os.getenv(_ENV_REDIS_URL, "redis://redis:6379/0")
    # SSE 生产事件源：Redis Streams → SSEEvent（§4.1 events 端点真实扇出）
    # ADR-008 §7A.3：历史事件双写 PG（fail-closed）+ 实时 XREAD BLOCK tail
    import redis as _redis

    event_history = PgEventHistoryStore(dsn)
    bus = RedisEventBus(
        redis_url, SSE_WINDOW_N, make_event_decoder(), history=event_history
    )
    # ADR-031：Stream key TTL 过期/显式清理后窗口为空时，从 PG 历史续传 SSE。
    event_source = RedisEventSource(bus.window, SSE_WINDOW_N, history=event_history)
    event_tail = RedisEventTail(cast(StreamReader, _redis.from_url(redis_url)))
    user_store = PgUserStore(dsn)
    session_store = PgSessionStore(dsn)
    # M05 生产附件服务：真实 S3 对象存储 + PG 索引 + 真实处理器 + 会话归属守卫
    attachments = AttachmentService(
        objects=S3ObjectStore(),
        attachments=PgAttachmentStore(dsn),
        tenant=SessionTenantGuard(session_store),
        processor=RealProcessor(),
        event_sink=RedisEventSink(bus, redis_url, dsn=dsn),  # A8：事件跨 worker 可达 SSE
    )
    task_queue = RedisTaskQueue(redis_url, TASK_QUEUE_KEY)
    audit = PgAuditLedger(dsn)  # A18：审计落 PG，跨实例可重放（B2 生产接线）
    pref_store = PgPreferenceStore(dsn)  # M07 B6：偏好 REST 生产真实 PG
    # M09 产物域生产装配：PG 索引 + Redis 事件扇出 + PG 审计 + M07 精确撤销。
    # M10 语料撤回执行体已落地：删除事件真撤回 PG 语料（D-1 删除即失效，C3 接线）。
    from services.control_plane.governance.api import GovernanceStores
    from services.control_plane.governance.pg_stores import (
        PgAlertStore,
        PgKillSwitchStore,
    )
    from services.retriever.object_store import S3CorpusObjectStore
    from services.retriever.pg_store import PgCorpusStore
    from services.retriever.service import RetrievalService

    retrieval_service = RetrievalService(
        PgCorpusStore(dsn), audit, S3CorpusObjectStore(), vector_available=False
    )
    governance = GovernanceStores(PgKillSwitchStore(dsn), PgAlertStore(dsn), audit)
    bundle_service = BundleService(
        store=PgBundleStore(dsn),
        audit=audit,
        events=M04ArtifactSink(
            bus,
            RedisSeqAllocator(redis_url, watermark=HistorySeqWatermark(event_history)),
        ),
        corpus=make_m10_corpus_link(retrieval_service, audit),
        preference_revocation=pref_store,
        adoption=M07ArtifactAdoption(pref_store, PgProcedureStore(dsn)),
        confirm_secret=secret,  # 删除二次确认 HMAC 密钥（与 JWT 同源，缺则 fail-fast）
    )
    # ADR-012 生产装配：分支存储 + 审计 + edit 端点护栏同步校验。
    # edit_validator 复用 worker 的真实 ValidatorFn（ADR-004/005 级联，零模型依赖），
    # 绑定最小 TaskFields 后收敛为 (description) -> bool；无模型端点时照常工作。
    from packages.contracts.types import TaskFields
    from services.orchestrator.guardrail_adapter import build_validator
    from services.orchestrator.memory.adapters import high_confidence_grids

    attachment_store = PgAttachmentStore(dsn)

    def _preferred_grids(user_id: str) -> list[str]:
        return high_confidence_grids(pref_store.get(user_id))

    real_validator = build_validator(
        attachment_store.get, redis_url, dsn=dsn, preferred_grids_get=_preferred_grids,
        history=event_history,  # guard/routing 事件双写历史（trace 全链路）
    )

    def edit_validator(description: str, session_id: str, user_id: str) -> bool:
        # review S13：真实 session/user 进 TaskFields，护栏留证/偏好读租户不错位
        fields: TaskFields = {
            "session_id": session_id, "run_id": "", "description": description,
            "grid": None, "attachment_ids": [], "clarified_grid": None,
            "clarification_reply": "", "user_id": user_id,
            # TaskFields 必填键；空串 = 普通任务（消费方 .get("child_task", "") 等价，运行语义不变）
            "child_task": "",
        }
        return bool(real_validator(description, fields).ok)

    branch_service = BranchService(
        PgBranchStore(dsn), PgBranchAudit(audit),
        task_enqueuer=task_queue.enqueue,  # ADR-012 §6：分叉后真入队新一轮
    )
    from typing import cast as _cast

    from services.orchestrator.cancel import CancelStore, mark_cancelled

    _cancel_client = _redis.from_url(redis_url)

    def _cancel_sink(run_id: str) -> None:
        mark_cancelled(_cast(CancelStore, _cancel_client), run_id)

    app = create_m04_app(
        user_store,
        session_store,
        secret,
        event_source=event_source,
        attachment_service=attachments,
        audit=audit,
        task_enqueuer=task_queue.enqueue,  # B1b：提交描述真实入队，驱动编排
        preference_store=pref_store,
        # ADR-006/009：任务摘要 + 多任务消歧 + 版本历史（生产真实 PG）。
        task_store=PgGenerationTaskStore(dsn),
        task_turn_store=PgTaskTurnStore(dsn),
        bundle_service=bundle_service,  # M09 bundles REST 挂载
        event_tail=event_tail,  # ADR-008 §6：SSE XREAD BLOCK 实时 tail
        event_history=event_history,  # ADR-008 §7A.4：历史分页端点
        branch_service=branch_service,  # ADR-012 §5：3 个分支端点真接线
        edit_validator=edit_validator,  # ADR-012 §8：edit 同步护栏校验
        governance_stores=governance,  # M11 治理 REST 挂载
        trace_dsn=dsn,  # M18 trace 只读路由（/api/traces/*，dsn 供聚合查询）
        eval_dsn=dsn,  # M19 评测体系路由（/api/evals/*：数据集/实验卡）,
        cancel_sink=_cancel_sink,
        # ADR-028 目标11：HTTP_ENTRY 根 span（trace 树根）+ 与 worker 事件同域
        # 的 seq 分配器；缺依赖时 server 内部诚实降级不落 span。
        trace_sink=PgSpanTracer(dsn),
        entry_seq_allocator=RedisSeqAllocator(
            redis_url, watermark=HistorySeqWatermark(event_history)
        ),
    )
    health = create_health_app("control-plane", 8000)

    # 挂载健康探针路由（M01 §5.4：/healthz 200=健康；/readyz 依赖就绪）
    for route in health.routes:
        if getattr(route, "path", "") in ("/healthz", "/readyz"):
            app.router.routes.append(route)
    return app


app = create_prod_app()
