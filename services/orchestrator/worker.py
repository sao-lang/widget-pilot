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
import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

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

HEARTBEAT_INTERVAL_S = 10
SCAN_INTERVAL_S = 30
_ENV_REDIS_URL = "REDIS_URL"
_ENV_DATABASE_URL = "DATABASE_URL"
_ENV_OWNER = "WORKER_OWNER"
_DEFAULT_OWNER = "orchestrator-1"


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
    # L2/L3/L4 真实模型端口不注入（M20/M07 提供，属排除项），走默认结构化兜底。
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
    # M10（FR-17/18）：槽3 检索端口真实注入（设计拷问 C3 / M10 §9.0b #1）。
    # 复用 M04 审计账本；向量端点未接线时走 degraded 的 BM25+硬过滤，不造向量。
    retrieval_service = RetrievalService(
        PgCorpusStore(dsn), PgAuditLedger(dsn), S3CorpusObjectStore(),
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
    validator = build_validator(
        attachment_store.get, redis_url, dsn=dsn,
        preferred_grids_get=_preferred_grids_get,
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

    # P1：确定性通道钩子（零云端 LLM）。依赖不齐（S3/JWT_SECRET）时 build 返回 None
    # → Dispatcher 未注入 → 走原 run() 链路，fail-open 不阻断生产。
    from services.orchestrator.deterministic_runner import build_deterministic_runner

    deterministic_runner = build_deterministic_runner(
        dsn=dsn, redis_url=redis_url,
        jwt_secret=os.getenv("JWT_SECRET"),
        container_cli_path=os.getenv("WIDGETPILOT_CONTAINER_CLI_PATH", ""),
        model_gateway=deps.model,  # 返工③唯一真实模型接线点（env=on 时才构造端口）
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
    from services.orchestrator.tasks.events import RedisSeqAllocator, TypedEventEmitter

    def _reasoning_sink_factory(session_id: str, run_id: str) -> ReasoningEmitter:
        return ReasoningEmitter(
            TypedEventEmitter(deps.event_bus, RedisSeqAllocator(redis_url), session_id, run_id)
        )

    dispatcher = Dispatcher(
        queue=queue, deps=deps, sessions=sessions, validator=validator,
        input_enricher=_enrich_input, cost_sink=_cost_sink,
        fact_summary_store=PgFactSummaryStore(dsn),  # ADR-009：多轮事实真实 PG 存储
        task_store=task_store,
        plan_llm=GatewayPlanLLM(deps.model),
        task_turn_store=task_turn_store,
        deterministic_runner=deterministic_runner,  # type: ignore[arg-type]
        terminal_event_emitter=make_terminal_event_emitter(deps),
        artifact_verifier=_verify_bundle,
        occurrence_sink=_occurrence_store.append,
        reasoning_sink_factory=_reasoning_sink_factory,
    )

    print(
        f"[orchestrator] worker started owner={owner} (real orchestration loop)",
        flush=True,
    )
    loop = asyncio.get_running_loop()
    last_hb = time.monotonic()
    last_scan = time.monotonic()
    while True:
        # consume 是同步阻塞（Redis XREADGROUP 短 block）；放线程池避免卡住事件循环
        # 复审 Major：单任务失败（run() 抛错）只记日志继续——任务留 PEL 由重投/死信
        # 处理，不能击穿主循环导致进程崩溃-重启循环。
        try:
            processed = await loop.run_in_executor(None, dispatcher.process_one)
        except Exception as exc:  # noqa: BLE001 - 单任务容错，主循环必须存活
            print(f"[orchestrator] task failed (left in PEL): {exc}", flush=True)
            processed = 0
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
            last_scan = now
        if processed == 0:
            await asyncio.sleep(0.2)  # 空转让出 CPU（consume 自带 1s block）


if __name__ == "__main__":
    asyncio.run(main())
