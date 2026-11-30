"""orchestrator worker 主进程（B1b：真实编排回路 + 进程健康探针）。

用生产 Deps（真实 PG checkpoint/lease、Redis 幂等/事件/任务队列、真实模型网关）
构造 Dispatcher，持续消费任务驱动 agent loop；同时每 10s 刷新心跳文件供
Docker HEALTHCHECK 探测（M01 §3.3 无端口 worker 探针）。

模型网关从 env 读取，缺失时 fail-fast 退出——禁止静默降级 fake。
恢复扫描：周期把过期租约的 run 重新入队（worker 被杀后另一实例接管）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final
from uuid import uuid4

from sqlalchemy import select

from packages.agent_core.context.ports import (
    PreferencePort as PreferencePortForInject,
)
from packages.agent_core.context.ports import (
    ProcedurePort as ProcedurePortForInject,
)
from packages.agent_core.context.ports import (
    RetrievalPort as RetrievalPortForInject,
)
from packages.agent_core.types import Input, State
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import Checkpoint
from services.control_plane.sessions.pg_stores import PgSessionStore
from services.orchestrator.deps import build_deps
from services.orchestrator.dispatcher import (
    TASK_QUEUE_KEY,
    Dispatcher,
    RedisTaskQueue,
    Task,
)

if TYPE_CHECKING:
    from packages.agent_core.model.providers.config import EmbeddingProvider
    from services.guardrails.ports import Embedder
    from services.retriever.ports import RerankPort

HEARTBEAT_INTERVAL_S = 10
SCAN_INTERVAL_S = 30
_ENV_REDIS_URL = "REDIS_URL"
_ENV_DATABASE_URL = "DATABASE_URL"
_ENV_OWNER = "WORKER_OWNER"
_DEFAULT_OWNER = "orchestrator-1"


def _load_embedding_config() -> EmbeddingProvider | None:
    """读 model_providers.yaml 的激活 embedding 条目（M20 装配助手）。

    未配置 yaml / 未配 embedding_active → None（保持 BM25 确定性降级）；
    配置了但密钥缺失 → 告警并返回 None（M06 §2.3 级联纪律：真实端口缺失走
    默认兜底 + 告警，不静默、不造假、不 fail-fast 打断编排主链）。
    """
    path = os.getenv("WIDGETPILOT_MODEL_PROVIDERS", "")
    if not path:
        return None
    from packages.agent_core.model.providers.config import (
        active_embedding,
        load_config,
        resolve_api_key,
    )

    try:
        cfg = load_config(path)
    except Exception:  # noqa: BLE001 - 配置非法在 build_deps 已 fail-fast，这里兜住告警
        print("[orchestrator] providers config invalid for embedding; skip", flush=True)
        return None
    provider = active_embedding(cfg)
    if provider is None:
        return None
    try:
        resolve_api_key(provider.api_key_ref)
    except Exception as exc:  # noqa: BLE001 - 缺密钥走默认兜底 + 告警（不造假）
        print(
            f"[orchestrator] embedding key missing ({exc}); keep deterministic fallback",
            flush=True,
        )
        return None
    return provider


def _build_route_embedder(provider: EmbeddingProvider) -> Embedder:
    """构造 M06 L2 语义路由 Embedder（真实端点；签名见 guardrails.ports.Embedder）。"""
    from services.guardrails.gateway_ports import GatewayEmbedder

    return GatewayEmbedder(provider)


def enrich_input_ports(
    run_input: Input,
    preference_port: PreferencePortForInject,
    procedure_port: ProcedurePortForInject,
    retrieval_port: RetrievalPortForInject,
) -> Input:
    """把真实记忆 + 检索端口注入 run 入参（M07 v1.6 + M10 C3）。

    纯函数（装配层调用），便于接线测试直接断言；任一关键端口缺失 fail-fast。
    """
    if preference_port is None or procedure_port is None or retrieval_port is None:
        raise RuntimeError("生产装配缺少关键端口（Preference/Procedure/Retrieval）")
    return replace(
        run_input,
        preference_port=preference_port,
        procedure_port=procedure_port,
        retrieval_port=retrieval_port,
    )


_SUSPEND_TTL_HOURS: Final[float] = 48.0
"""AWAITING_INPUT 悬置 TTL（§2.2-3）：超时升级为 FAILED(CLARIFICATION_LIMIT)
（ADR-009 v0.3 下 FAILED 可重试——用户不回应的会话不再无限占用状态机）。"""


def _is_stale_suspension(row: object, cutoff: datetime) -> bool:
    """§2.2-3 TTL 纯判定：AWAITING_INPUT 且 updated_at 早于 cutoff（其余不命中）。"""
    from packages.contracts.enums import SessionState

    return (
        getattr(row, "state", None) is SessionState.AWAITING_INPUT
        and getattr(row, "updated_at", None) is not None
        and row.updated_at < cutoff  # type: ignore[operator]
    )


def expire_suspended_sessions(dsn: str, *, ttl_hours: float = _SUSPEND_TTL_HOURS) -> list[str]:
    """§2.2-3 挂起 TTL 升级：AWAITING_INPUT 超 48h → FAILED(CLARIFICATION_LIMIT)。

    与恢复扫描共用同一 30s 循环（文档口径）；复用 fail 的租户/状态机校验。
    Returns: 被升级的 session_id 列表（notice 事件消费方）。
    """
    cutoff = datetime.now(UTC) - timedelta(hours=ttl_hours)
    from services.control_plane.models import Session as SessionOrm
    from services.control_plane.sessions.service import SessionService

    with session_scope(make_session_factory(dsn)) as session:
        orm_rows = session.scalars(
            select(SessionOrm).where(SessionOrm.state == "AWAITING_INPUT")
        ).all()
    # ORM 行收窄为 SessionRow dataclass（SessionOrm.to_row 口径，同 pg_stores）
    rows = [r.to_row() for r in orm_rows]
    stale_ids = [r.id for r in rows if _is_stale_suspension(r, cutoff)]
    from services.control_plane.audit.pg_ledger import PgAuditLedger

    sessions = SessionService(PgSessionStore(dsn), audit=PgAuditLedger(dsn))
    expired: list[str] = []
    for sid in stale_ids:
        try:
            sessions.fail(str(sid), "CLARIFICATION_LIMIT",
                          f"suspended-ttl/{sid}/{ttl_hours}h")
            expired.append(str(sid))
        except Exception as exc:  # noqa: BLE001 - 单会话升级失败不阻断扫描
            print(f"[orchestrator] suspend-ttl fail {sid}: {exc}", flush=True)
    return expired


def scan_expired_tasks(dsn: str) -> list[Task]:
    """扫过期租约的 run，反查会话构造完整恢复任务（review B3）。

    只带回真实 session_id/user_id，避免恢复任务因空 session_id 回写失败。

    Args:
        dsn: PG 连接串。

    Returns:
        恢复任务列表（含 session_id/user_id/run_id），无匹配会话的 run 跳过。
    """
    with session_scope(make_session_factory(dsn)) as session:
        run_ids = session.scalars(
            select(Checkpoint.run_id)
            .where(Checkpoint.lease_until < datetime.now(UTC))
            .where(Checkpoint.lease_owner.is_not(None))
            .distinct()
        ).all()
    sessions = PgSessionStore(dsn)
    tasks: list[Task] = []
    for raw_run_id in run_ids:
        run_id = str(raw_run_id)
        row = sessions.find_by_run_id(run_id)
        if row is None:
            continue  # 会话已删/无匹配：跳过，避免构造空 session 任务
        tasks.append(
            {
                "session_id": row.id,
                "user_id": row.user_id,
                "run_id": run_id,
                "trace_id": f"trace-{uuid4().hex[:12]}",
                "description": "",
                # M5（v1.8）：恢复任务标记 resume=1——首次提交已过校验链，
                # 恢复是续跑而非新请求；dispatcher 据此跳过校验避免空描述被误挂起。
                "resume": "1",
            }
        )
    return tasks


async def main() -> None:
    """启动编排主循环 + 心跳 + 恢复扫描。

    Raises:
        RuntimeError: 模型网关 env 未配齐（build_deps fail-fast，不降级 fake）。
    """
    hb_path = Path(os.getenv("HEARTBEAT_FILE", "/tmp/orchestrator.heartbeat"))
    try:
        redis_url = os.environ[_ENV_REDIS_URL]
        dsn = os.environ[_ENV_DATABASE_URL]
    except KeyError as exc:
        raise RuntimeError(f"worker requires {exc.args[0]} env var") from exc
    owner = os.getenv(_ENV_OWNER, _DEFAULT_OWNER)

    # 延迟导入：避免与 control_plane 健康壳的循环依赖
    from services.control_plane.attachments.pg_stores import PgAttachmentStore
    from services.control_plane.audit.pg_ledger import PgAuditLedger
    from services.control_plane.governance.runtime import M11Runtime
    from services.control_plane.sessions.pg_stores import PgSessionStore
    from services.control_plane.sessions.service import SessionService
    from services.orchestrator.cost.meter_adapter import accrue
    from services.orchestrator.cost.pg_ledger import PgCostLedger
    from services.orchestrator.cost.ports import CostEntryMeta
    from services.orchestrator.guardrail_adapter import build_validator
    from services.orchestrator.memory.adapters import (
        PreferenceInjectionAdapter,
        ProcedureHintAdapter,
        high_confidence_grids,
    )
    from services.orchestrator.memory.fact_summary_store import PgFactSummaryStore
    from services.orchestrator.memory.pg_stores import (
        PgPreferenceStore,
        PgProcedureStore,
    )
    from services.orchestrator.memory.repro import ReproInputs
    from services.retriever.object_store import S3CorpusObjectStore
    from services.retriever.pg_store import PgCorpusStore
    from services.retriever.service import RetrievalService

    queue = RedisTaskQueue(redis_url, TASK_QUEUE_KEY, consumer=owner)
    sessions = SessionService(PgSessionStore(dsn), audit=PgAuditLedger(dsn))
    # A1（v1.8）：把 M06 校验链接进生产编排入口（run() 前过护栏）。
    # M06/M20（2026-11-26）：L2/L3/L4 真实模型端口接线——L3/L4 经 ModelGateway
    # 注入（模型已配即注入）；L2 仅在 yaml 配置 embedding 端点时注入。
    attachment_store = PgAttachmentStore(dsn)
    # B1/B6（v1.6）：注入 M07 偏好/程序记忆 Store（真实 PG），
    # 使 D-12「记忆读了就用」与 D-14 采纳软提示在生产生效。
    preference_store = PgPreferenceStore(dsn)
    procedure_store = PgProcedureStore(dsn)
    preference_port = PreferenceInjectionAdapter(preference_store)
    procedure_port = ProcedureHintAdapter(procedure_store)
    # U-8：附件洞察槽真实端口（M05 已产出的 insight JSON，零视觉模型）。
    from services.control_plane.attachments.s3_store import S3ObjectStore
    from services.orchestrator.memory.attachment_adapter import StoreInsightPort

    attachment_insight_port = StoreInsightPort(
        attachment_store, S3ObjectStore()
    )
    # M10（FR-17/18）：槽3 检索端口（设计拷问 C3 / M10 §9.0b #1）。
    # M20（2026-11-26）：EmbeddingPort/RerankPort 的 HTTP 实现（packages.providers.embedding）
    # 按 yaml 配置注入 **端口对象**；但 hybrid_search 的向量消费点（vector_search）
    # 尚未接线（复审 B2 诚实降级）——在消费点落地前保持 `vector_available=False`
    # （degraded=true，BM25+硬过滤），快照版本不动（避免 I10 绑定污染：快照不得
    # 声称端点版本而实际产出 bigram）。消费点接线登记 M20 缺口文档 O8。
    embedding_cfg = _load_embedding_config()
    retrieval_reranker: RerankPort | None = None
    if embedding_cfg is not None:
        from packages.agent_core.model.providers.embedding import HttpReranker

        retrieval_reranker = HttpReranker(embedding_cfg)
    # A1（contract f76a7264-breakpoint-fixes）：HttpCorpusEmbedder 不构造——
    # EmbeddingPort 生产零消费（向量召回需语料级向量存储 = M20 缺口 O8），
    # "无消费点不构造"；此前装配即闲置且 vector_available=cfg is not None
    # 声称向量可用但实际无向量路（degraded=false 说谎）。reranker 已被
    # 检索核心消费（lexical-v2 端口路径），保留注入；O8 落地时随消费点
    # 一并恢复 embedding 构造与 vector_available 判定。
    retrieval_service = RetrievalService(
        PgCorpusStore(dsn), PgAuditLedger(dsn), S3CorpusObjectStore(),
        rerank=retrieval_reranker,
        vector_available=False,
    )
    # M11（B10）：治理运行面真装配（不依赖模型的部分：kill switch/成本分账/告警/审计/终态 span）。
    # span 全链路源（M03 Tracer/OTel）仍缺，只写真实终态一段，不伪造 8 段（缺口 G1）。
    m11 = M11Runtime(dsn)

    def _preferred_grids_get(user_id: str) -> list[str]:
        """按 user_id 读高置信 preferred_grids（B1，偏好是建议非门禁）。"""
        return high_confidence_grids(preference_store.get(user_id))

    def _enrich_input(run_input: Input) -> Input:
        """把真实记忆 + 检索端口注入 run 入参（v1.6 + M10 槽3 接线 C3）。

        M11 B10：生成前过 kill switch 门禁（PG 真状态，命中则拒生成、不动既存卡片）。
        Raises:
            RuntimeError: 关键端口缺失，或 kill switch 暂停该用户/档位/能力的生成。
        """
        tier = run_input.model_tier.value if run_input.model_tier is not None else ""
        cap = run_input.widget_type or ""
        if m11.check_paused(run_input.context_user_id, tier, cap):
            raise RuntimeError("M11 kill switch 暂停本次生成（只停新生成，既存卡片可用）")
        enriched = enrich_input_ports(
            run_input, preference_port, procedure_port, retrieval_service
        )
        # U-8：附件洞察槽（M05 insight JSON）在检索端口之外单独注入。
        return replace(enriched, attachment_port=attachment_insight_port)

    # B7：真实 PG 成本账本 + 终态落账回调（repro 指纹含真实 preference_version）。
    # 账本只从 deps.cost_ledger 取（单一事实源，不留闭包旁路端口）。
    pg_cost_ledger = PgCostLedger(dsn)  # M11 B10：保留具体类型供账目查询
    deps = build_deps(
        dsn, redis_url, owner=owner, cost_ledger=pg_cost_ledger
    )  # 缺模型配置 → fail-fast
    if deps.cost_ledger is None:
        raise RuntimeError("cost_ledger 注入失败：build_deps 未挂载成本账本")
    cost_ledger = deps.cost_ledger  # 闭包内局部收窄（Python 闭包不保留外部 guard 收窄）

    from typing import cast as _cast

    from services.orchestrator.model_cache import CachedModelGateway, CacheStore

    _cache_store = _cast(CacheStore, __import__("redis").from_url(redis_url))

    def _cached_model():
        """规划调用的缓存视图（WIDGETPILOT_PLAN_CACHE=off 关闭，排查用）。"""
        import os as _os

        if _os.getenv("WIDGETPILOT_PLAN_CACHE", "on").strip().lower() == "off":
            return deps.model
        return CachedModelGateway(deps.model, _cache_store)

    def _cost_sink(state: State) -> None:
        """终态落成本账（B7 + M10 C3/B4）：user_id 与 preference_version 从真实会话/
        偏好读，检索快照回灌复现指纹（M10 §9.0b #4）。

        ADR-019 D2：generation_path 从请求级 contextvar 读（由 Dispatcher 分流时
        设置），不改 run() 的 cost_sink 签名；默认 llm-only 兼容未埋点路径。
        """
        from services.orchestrator.request_context import generation_path_var

        row = sessions.get(state.session_id)
        pref_version = preference_store.get(row.user_id).version
        # M10 检索快照回灌复现指纹（§9.0b #4）：有检索时取本次快照，无检索留默认 none。
        snapshot = retrieval_service.last_snapshot or "none"
        accrue(
            state,
            deps,
            cost_ledger,
            CostEntryMeta(
                user_id=row.user_id,
                repro_inputs=ReproInputs(
                    preference_version=pref_version,
                    retrieval_snapshot=snapshot,
                ),
                generation_path=generation_path_var.get(),
            ),
        )
        # M11 B10：终态治理（成本分账/熔断告警/终态 span/审计），读回 M07 真账目复用。
        # 观测失败不得打断「已提交的成本账 + 已完成的 run」：异常只打印，任务不误标失败。
        try:
            m11.on_terminal(
                entries=pg_cost_ledger.entries_for_session(state.session_id),
                incomplete=False,  # 计量流由 M08 沙箱回灌后转 true（当前未串 run()，缺口 G2）
                trace_id=f"{state.session_id}:{state.run_id}",
                session_id=state.session_id,
                run_id=state.run_id,
                phase=str(getattr(state, "phase", "")),
            )
        except Exception as exc:  # noqa: BLE001 - 治理观测失败隔离，不动业务终态
            print(f"[orchestrator] M11 terminal observability failed: {exc}", flush=True)

    # A3（v1.8）：传 dsn 注入 PG 留证（guard_hit + IntentRouteLog；能力审计走 loop 内适配器）；
    # guard_hit PG 不可用时保守拒绝放行。表由迁移 0005/0007 建立（0009 删技能预取表）。
    # M20（2026-11-26）：L3/L4 经 ModelGateway 注入（模型已配即注入，M06 §2.3 级联纪律）；
    # L2 embedder 仅在 yaml 配置了 embedding 端点时注入，否则 DefaultEmbedder
    # 确定性兜底（设计允许的生产兜底，非测试桩）。
    # role 纠偏端口（2026-11-27 S01-S09 根因修复）：消息描述重解析命中后
    # 回写 role 并重跑处理器补产 insight（M05 A8/A9 纠偏链路）。
    from services.control_plane.attachments.events import RedisEventSink
    from services.control_plane.attachments.processor_adapter import RealProcessor
    from services.control_plane.attachments.service import AttachmentService
    from services.control_plane.attachments.tenant_guard import SessionTenantGuard
    from services.control_plane.sessions.pg_history import PgEventHistoryStore
    from services.guardrails.gateway_ports import (
        GatewayIntentClassifier,
        GatewayIntentGateway,
    )

    attachment_service = AttachmentService(
        objects=S3ObjectStore(),
        attachments=attachment_store,
        tenant=SessionTenantGuard(PgSessionStore(dsn)),
        processor=RealProcessor(),
        event_sink=RedisEventSink(deps.event_bus, redis_url),
    )

    validator = build_validator(
        attachment_store.get, redis_url, dsn=dsn,
        history=PgEventHistoryStore(dsn),  # guard/routing 事件双写历史（trace 全链路）
        preferred_grids_get=_preferred_grids_get,
        embedder=(
            _build_route_embedder(embedding_cfg) if embedding_cfg is not None else None
        ),
        classifier=GatewayIntentClassifier(_cached_model()),
        gateway=GatewayIntentGateway(_cached_model()),
        role_patch_port=attachment_service.patch_roles,
    )
    # ADR-006/009/010：多任务/多轮真实 PG 存储端口（生产必注入，无内存桩）。
    # ADR-011：角色层已移除，子任务直接走 run() 单 agent 内核。
    from services.orchestrator.tasks.model_ports import GatewayPlanLLM
    from services.orchestrator.tasks.pg_stores import (
        PgGenerationTaskStore,
        PgTaskTurnStore,
    )

    task_store = PgGenerationTaskStore(dsn)
    task_turn_store = PgTaskTurnStore(dsn)

    # P1：意图识别信息准备通道钩子（零云端 LLM）。缺依赖（PG）时 build 返回 None
    # → Dispatcher 未注入 → 走纯 run() 链路，fail-open 不阻断生产。
    from services.orchestrator.deterministic_runner import build_deterministic_runner

    # ADR-028 目标9：gateway 注入即启用云端 FC 兜底第三层（cheap tier）。
    deterministic_runner = build_deterministic_runner(
        dsn=dsn, gateway=getattr(deps, "model_gateway", None),
    )

    # ADR-021：主 LLM 产物物化 sink（模型 DONE 信封 spec.tsx → 占位符替换 →
    # 三门禁 → 真成包/修改版本链）。依赖不齐（JWT/S3）时 build 返回 None →
    # Dispatcher 未注入 → DONE 无真实产物维持 FAILED，fail-open 同纪律。
    from services.orchestrator.llm_artifact import build_llm_artifact_sink

    llm_artifact_sink = build_llm_artifact_sink(
        dsn=dsn, redis_url=redis_url,
        jwt_secret=os.getenv("JWT_SECRET"),
    )

    # #42：确定性命中分支跳过 run()（内部发 checkpoint/cost/done），补发终态
    # 事件供前端 SSE 消费（工厂逻辑可单测，见 dispatcher_events.py）。
    # ADR-019 D4/D5/#38：DONE 的 bundle_ref 必须是真实产物。M09 成包以三门禁
    # 全过为前提，故"bundle 存在且属主"即"已过门禁"。用只读 PgBundleStore 直查，
    # 不依赖确定性通道是否启用（S3/JWT 缺失时 LLM 路径产物同样受校验）。
    from services.control_plane.bundles.pg_store import PgBundleStore
    from services.orchestrator.dispatcher_events import make_terminal_event_emitter

    _bundle_store = PgBundleStore(dsn)

    def _verify_bundle(bundle_id: str, user_id: str) -> bool:
        return _bundle_store.get(bundle_id, user_id) is not None

    # ADR-019 D3：全分支漏斗留证（含 clarification/off/异常这些不落账分支）。
    from services.orchestrator.cost.occurrence import PgGenerationOccurrenceStore

    _occurrence_store = PgGenerationOccurrenceStore(dsn)

    # ADR-008 L2 确定性解释生产接线（零 LLM）：按 (session_id, run_id) 绑定 emitter
    from services.orchestrator.reasoning_events import ReasoningEmitter
    from services.orchestrator.tasks.events import TypedEventEmitter

    # 统一 seq 域（2026-11-27）：复用 deps 注入的同一 RedisSeqAllocator 实例，
    # 不再每 sink 各建（同 Redis key 本就同域，复用省连接池）。
    if deps.seq_allocator is None:
        raise RuntimeError("统一 seq 域缺失：build_deps 未注入 seq_allocator")
    seq_allocator = deps.seq_allocator

    def _reasoning_sink_factory(session_id: str, run_id: str) -> ReasoningEmitter:
        return ReasoningEmitter(
            TypedEventEmitter(deps.event_bus, seq_allocator, session_id, run_id)
        )

    dispatcher = Dispatcher(
        queue=queue, deps=deps, sessions=sessions, validator=validator,
        input_enricher=_enrich_input, cost_sink=_cost_sink,
        fact_summary_store=PgFactSummaryStore(dsn),  # ADR-009：多轮事实真实 PG 存储
        task_store=task_store,
        # §5.2-2 响应缓存只包规划端口（单一正确切面）：规划是幂等单调用、
        # PEL 重放高频；生成循环绝不缓存——同 prompt 重放会冻结 REPAIR 回边
        # 语义（实测 E2E：全量包缓存致扇出/摘要 E2E 非终态）。
        plan_llm=GatewayPlanLLM(_cached_model()),
        task_turn_store=task_turn_store,
        # ADR-028 目标1：任务书落库端口（缺 PG 表时 store 方法失败只影响续做
        # 读档，任务主链路不阻断——append 内部 fail-closed 由调用方 try 承接）。
        brief_store=_brief_store_or_none(dsn),
        deterministic_runner=deterministic_runner,  # type: ignore[arg-type]
        terminal_event_emitter=make_terminal_event_emitter(deps),
        artifact_verifier=_verify_bundle,
        occurrence_sink=_occurrence_store.append,
        reasoning_sink_factory=_reasoning_sink_factory,
        llm_artifact_sink=llm_artifact_sink,
    )

    # §11.2-1 熔断控制件：消费前置检查——OPEN 时任务留队列不消费，
    # 冷却到点放 HALF_OPEN 探测，探测连续成功自动恢复（见 circuit_breaker）。
    from services.control_plane.governance.circuit_breaker import CircuitBreaker

    breaker = CircuitBreaker()
    last_notice_ts = 0.0

    def _emit_breaker_notice(state: str) -> None:
        """熔断状态变化发 notice 事件（节流：同一 OPEN 期间只发一次）。"""
        import time as _t

        nonlocal last_notice_ts
        if _t.monotonic() - last_notice_ts < 60:
            return
        last_notice_ts = _t.monotonic()
        try:
            from packages.agent_core.types import AgentEvent
            from packages.contracts.enums import AgentEventKind, SessionState

            seq = (
                deps.seq_allocator.next(f"breaker-{owner}")
                if deps.seq_allocator is not None
                else 1
            )
            deps.event_bus.emit(
                AgentEvent(
                    seq=seq, session_id=f"breaker-{owner}", run_id="",
                    ts=deps.clock.now().isoformat(),
                    kind=AgentEventKind.NOTICE.value,
                    phase=SessionState.RUNNING.value,
                    payload={"notice": "CIRCUIT_OPEN", "state": state,
                             "reason": breaker.trip_reason},
                    trace_id=f"trace-breaker-{owner}",
                )
            )
        except Exception as exc:  # noqa: BLE001 - notice 失败不影响闸门决策
            print(f"[orchestrator] breaker notice emit failed: {exc}", flush=True)

    print(
        f"[orchestrator] worker started owner={owner} (real orchestration loop)",
        flush=True,
    )
    loop = asyncio.get_running_loop()
    last_hb = time.monotonic()
    last_scan = time.monotonic()
    while True:
        # §11.2-1 消费前置熔断闸门：OPEN 时任务留队列不消费（不 ACK 不丢，
        # 恢复扫描/PEL 语义不变），冷却到点自动放探测。
        if not breaker.allow_request():
            _emit_breaker_notice(breaker.state)
            await asyncio.sleep(1.0)
            continue
        # consume 是同步阻塞（Redis XREADGROUP 短 block）；放线程池避免卡住事件循环
        # 复审 Major：单任务失败（run() 抛错）只记日志继续——任务留 PEL 由重投/死信
        # 处理，不能击穿主循环导致进程崩溃-重启循环。
        try:
            processed = await loop.run_in_executor(None, dispatcher.process_one)
        except Exception as exc:  # noqa: BLE001 - 单任务容错，主循环必须存活
            print(f"[orchestrator] task failed (left in PEL): {exc}", flush=True)
            breaker.record_failure()  # §11.2-1：失败入滑动窗口，超阈自动 OPEN
            processed = 0
        else:
            if processed:
                breaker.record_success()  # HALF_OPEN 探测连续成功自动恢复 CLOSED
        now = time.monotonic()
        if now - last_hb >= HEARTBEAT_INTERVAL_S:
            hb_path.parent.mkdir(parents=True, exist_ok=True)
            hb_path.write_text(
                json.dumps(
                    {"ts": time.time(), "service": "orchestrator", "owner": owner}
                )
            )
            last_hb = now
        if now - last_scan >= SCAN_INTERVAL_S:
            # 恢复扫描失败只记日志，不崩主循环（租约最终会过期重试）
            try:
                queue.replay_expired(scan_expired_tasks(dsn))
            except Exception as exc:  # noqa: BLE001 - 后台扫描容错，主循环继续
                print(f"[orchestrator] scan_expired failed: {exc}", flush=True)
            try:
                # §2.2-3：挂起 TTL 升级（48h 无回应 → FAILED(CLARIFICATION_LIMIT)，可重试）
                expired = expire_suspended_sessions(dsn)
                for sid in expired:
                    print(f"[orchestrator] suspended session expired: {sid}", flush=True)
            except Exception as exc:  # noqa: BLE001 - 扫描容错，主循环继续
                print(f"[orchestrator] suspend-ttl scan failed: {exc}", flush=True)
            last_scan = now
        if processed == 0:
            await asyncio.sleep(0.2)  # 空转让出 CPU（consume 自带 1s block）


if __name__ == "__main__":
    asyncio.run(main())


def _brief_store_or_none(dsn: str):
    """ADR-028：任务书 store 装配（依赖缺失返回 None，fail-open 不造假）。"""
    try:
        from services.orchestrator.tasks.brief_store import PgTaskBriefStore

        return PgTaskBriefStore(dsn)
    except Exception as exc:  # noqa: BLE001 - 依赖缺失诚实降级
        logging.getLogger(__name__).warning("任务书 store 未启用：%s", exc)
        return None
