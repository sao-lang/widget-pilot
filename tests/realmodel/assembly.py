"""E2E 生产装配（worker.py 对齐版），供 pytest fixture 与独立探针共用。"""

from __future__ import annotations

import os
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import cast

_REPO = Path(__file__).resolve().parents[2]
_QUEUE_KEY = "orchestrator:tasks"  # 与 dispatcher.TASK_QUEUE_KEY 一致（测试隔离用）


def build_e2e() -> dict:
    """构造完整生产装配；返回 {"run", "sessions", "deps", "dispatcher", ...}。"""
    os.environ.setdefault("WIDGETPILOT_MODEL_PROVIDERS", str(_REPO / "infra" / "deploy" / "model_providers.yaml"))
    from packages.agent_core.types import Input
    from services.control_plane.accounts.pg_stores import PgUserStore
    from services.control_plane.attachments.pg_stores import PgAttachmentStore
    from services.control_plane.attachments.s3_store import S3ObjectStore
    from services.control_plane.audit.pg_ledger import PgAuditLedger
    from services.control_plane.bundles.pg_store import PgBundleStore
    from services.control_plane.governance.runtime import M11Runtime
    from services.control_plane.sessions.pg_history import PgEventHistoryStore
    from services.control_plane.sessions.pg_stores import PgSessionStore
    from services.control_plane.sessions.service import SessionService
    from services.guardrails.gateway_ports import (
        GatewayEmbedder,
        GatewayIntentClassifier,
        GatewayIntentGateway,
    )
    from services.orchestrator.cost.meter_adapter import accrue
    from services.orchestrator.cost.occurrence import PgGenerationOccurrenceStore
    from services.orchestrator.cost.pg_ledger import PgCostLedger
    from services.orchestrator.cost.ports import CostEntryMeta
    from services.orchestrator.deps import build_deps
    from services.orchestrator.dispatcher import (
        TASK_QUEUE_KEY,
        Dispatcher,
        RedisTaskQueue,
    )
    from services.orchestrator.dispatcher_events import make_terminal_event_emitter
    from services.orchestrator.guardrail_adapter import build_validator
    from services.orchestrator.memory.adapters import (
        PreferenceInjectionAdapter,
        ProcedureHintAdapter,
        high_confidence_grids,
    )
    from services.orchestrator.memory.attachment_adapter import StoreInsightPort
    from services.orchestrator.memory.fact_summary_store import PgFactSummaryStore
    from services.orchestrator.memory.pg_stores import (
        PgPreferenceStore,
        PgProcedureStore,
    )
    from services.orchestrator.memory.repro import ReproInputs
    from services.orchestrator.reasoning_events import ReasoningEmitter
    from services.orchestrator.tasks.events import TypedEventEmitter
    from services.orchestrator.tasks.model_ports import GatewayPlanLLM
    from services.orchestrator.tasks.pg_stores import (
        PgGenerationTaskStore,
        PgTaskTurnStore,
    )
    from services.retriever.object_store import S3CorpusObjectStore
    from services.retriever.pg_store import PgCorpusStore
    from services.retriever.service import RetrievalService

    queue = RedisTaskQueue(REDIS_URL, TASK_QUEUE_KEY)
    sessions = SessionService(PgSessionStore(PG_DSN), audit=PgAuditLedger(PG_DSN))
    attachment_store = PgAttachmentStore(PG_DSN)
    preference_store = PgPreferenceStore(PG_DSN)
    procedure_store = PgProcedureStore(PG_DSN)
    preference_port = PreferenceInjectionAdapter(preference_store)
    procedure_port = ProcedureHintAdapter(procedure_store)
    attachment_insight_port = StoreInsightPort(attachment_store, S3ObjectStore())
    embedding_cfg = None
    try:
        from packages.agent_core.model.providers.config import (
            active_embedding,
            load_config,
        )

        embedding_cfg = active_embedding(load_config(os.environ["WIDGETPILOT_MODEL_PROVIDERS"]))
    except Exception:  # noqa: BLE001 - embedding 未配置走 BM25 降级
        embedding_cfg = None
    retrieval_service = RetrievalService(
        PgCorpusStore(PG_DSN), PgAuditLedger(PG_DSN), S3CorpusObjectStore(),
        vector_available=False,  # O8：向量消费点未接线，诚实降级
    )
    m11 = M11Runtime(PG_DSN)

    def _build_attachment_service():
        """与 run_scenarios.make_att_svc 同构的 AttachmentService（role 纠偏用）。"""
        from services.control_plane.attachments.events import RedisEventSink
        from services.control_plane.attachments.processor_adapter import RealProcessor
        from services.control_plane.attachments.s3_store import S3ObjectStore
        from services.control_plane.attachments.service import AttachmentService
        from services.control_plane.attachments.tenant_guard import SessionTenantGuard

        return AttachmentService(
            objects=S3ObjectStore(),
            attachments=attachment_store,
            tenant=SessionTenantGuard(PgSessionStore(PG_DSN)),
            processor=RealProcessor(),
            event_sink=RedisEventSink(deps.event_bus, REDIS_URL),
        )

    def _preferred_grids_get(user_id: str) -> list[str]:
        return high_confidence_grids(preference_store.get(user_id))

    def _enrich_input(run_input: Input) -> Input:
        tier = run_input.model_tier.value if run_input.model_tier is not None else ""
        cap = run_input.widget_type or ""
        if m11.check_paused(run_input.context_user_id, tier, cap):
            raise RuntimeError("M11 kill switch 暂停本次生成")
        return _dc_replace(
            run_input,
            preference_port=preference_port,
            procedure_port=procedure_port,
            retrieval_port=retrieval_service,
            attachment_port=attachment_insight_port,
        )

    pg_cost_ledger = PgCostLedger(PG_DSN)
    deps = build_deps(PG_DSN, REDIS_URL, owner="realmodel-worker", cost_ledger=pg_cost_ledger)
    assert deps.cost_ledger is not None
    cost_ledger = deps.cost_ledger

    def _cost_sink(state) -> None:
        from services.orchestrator.request_context import generation_path_var

        row = sessions.get(state.session_id)
        pref_version = preference_store.get(row.user_id).version
        snapshot = retrieval_service.last_snapshot or "none"
        accrue(
            state, deps, cost_ledger,
            CostEntryMeta(
                user_id=row.user_id,
                repro_inputs=ReproInputs(preference_version=pref_version, retrieval_snapshot=snapshot),
                generation_path=generation_path_var.get(),
            ),
        )
        try:
            m11.on_terminal(
                entries=pg_cost_ledger.entries_for_session(state.session_id),
                incomplete=False,
                trace_id=f"{state.session_id}:{state.run_id}",
                session_id=state.session_id,
                run_id=state.run_id,
                phase=str(getattr(state, "phase", "")),
            )
        except Exception as exc:  # noqa: BLE001 - 治理观测失败隔离
            print(f"[e2e] M11 terminal observability failed: {exc}")

    validator = build_validator(
        attachment_store.get, REDIS_URL, dsn=PG_DSN,
        history=PgEventHistoryStore(PG_DSN),
        preferred_grids_get=_preferred_grids_get,
        embedder=GatewayEmbedder(embedding_cfg) if embedding_cfg is not None else None,
        classifier=GatewayIntentClassifier(deps.model),
        gateway=GatewayIntentGateway(deps.model),
        # role 纠偏端口（2026-11-27 S01-S09 根因修复）：消息描述重解析命中后
        # 回写 role 并补产 insight，与 worker.py 生产装配同口径。
        role_patch_port=_build_attachment_service().patch_roles,
    )
    bundle_store = PgBundleStore(PG_DSN)
    occurrence_store = PgGenerationOccurrenceStore(PG_DSN)

    def _verify_bundle(bundle_id: str, user_id: str) -> bool:
        return bundle_store.get(bundle_id, user_id) is not None

    # 统一 seq 域（2026-11-27）：复用 deps 注入的同一 RedisSeqAllocator 实例。
    if deps.seq_allocator is None:
        raise RuntimeError("统一 seq 域缺失：build_deps 未注入 seq_allocator")
    _seq_allocator = deps.seq_allocator

    def _reasoning_sink_factory(session_id: str, run_id: str) -> ReasoningEmitter:
        return ReasoningEmitter(
            TypedEventEmitter(deps.event_bus, _seq_allocator, session_id, run_id)
        )

    from services.orchestrator.deterministic_runner import build_deterministic_runner
    from services.orchestrator.dispatch import DeterministicRunnerFn

    def _brief_store_or_none(dsn: str):
        """ADR-028：任务书 store 装配（与 worker.py 同款，缺依赖诚实降级）。"""
        try:
            from services.orchestrator.tasks.brief_store import PgTaskBriefStore

            return PgTaskBriefStore(dsn)
        except Exception as exc:  # noqa: BLE001 - 依赖缺失诚实降级
            print(f"[assembly] 任务书 store 未启用: {exc}")
            return None

    # ADR-028 目标9：gateway 注入启用云端 FC 兜底第三层（与 worker 同款）。
    _prepared_runner = build_deterministic_runner(
        dsn=PG_DSN, gateway=getattr(deps, "model_gateway", None),
    )

    # ADR-021：与 worker.py 同款 LLM 兜底产物物化 sink——E2E 必须走生产闭环，
    # 缺 sink 则 DONE+tsx 恒 FAILED NO_VERIFIED_BUNDLE（2026-11-27 E2E 诊断修复）。
    from services.orchestrator.llm_artifact import build_llm_artifact_sink

    llm_artifact_sink = build_llm_artifact_sink(
        dsn=PG_DSN, redis_url=REDIS_URL,
        jwt_secret=os.getenv("JWT_SECRET"),
    )

    dispatcher = Dispatcher(
        queue=queue, deps=deps, sessions=sessions, validator=validator,
        input_enricher=_enrich_input, cost_sink=_cost_sink,
        fact_summary_store=PgFactSummaryStore(PG_DSN),
        task_store=PgGenerationTaskStore(PG_DSN),
        # ADR-028 目标1/2：任务书落库（与 worker 同款端口；续做定位/任务书档案）。
        brief_store=_brief_store_or_none(PG_DSN),
        plan_llm=GatewayPlanLLM(deps.model),  # 测试装配不包缓存（单测内 Redis 缺席）
        task_turn_store=PgTaskTurnStore(PG_DSN),
        # ADR-024 v2：信息准备通道对齐生产接线（解释/附件工具链/修改定位 →
        # interp_context 拼进 prompt 交主 LLM）——场景矩阵必须覆盖 llm-prepared
        # 路径，否则 v2 验收失真。缺依赖（PG）时工厂返回 None → 纯 LLM 链路。
        # cast 仅静态收口工厂的 object|None 返回；运行时 runner 与降级路径不变。
        deterministic_runner=cast(
            DeterministicRunnerFn | None, _prepared_runner,
        ),
        terminal_event_emitter=make_terminal_event_emitter(deps),
        artifact_verifier=_verify_bundle,
        occurrence_sink=occurrence_store.append,
        reasoning_sink_factory=_reasoning_sink_factory,
        llm_artifact_sink=llm_artifact_sink,
    )

    # 诊断日志：dispatcher 眼里的每次校验结论（AWAIT 误挂起排查）
    _orig_validator = dispatcher._validator
    def _log_validator(text, fields):
        r = _orig_validator(text, fields)
        print(f"[assembly-validator] ok={r.ok} reason={r.reason_code} text={text[:40]!r}")
        return r
    dispatcher._validator = _log_validator

    # 诊断日志：process_one 消费到的原始任务（resume 污染排查）
    _orig_consume = queue.consume
    def _log_consume(batch: int = 1):
        tasks = _orig_consume(batch)
        for t in tasks:
            print(f"[assembly-consume] keys={sorted(t.keys())} resume={t.get('resume')} desc={str(t.get('description'))[:30]!r}")
        return tasks
    queue.consume = _log_consume

    users = PgUserStore(PG_DSN)
    try:
        from services.control_plane.accounts.stores import UserRow

        users.insert(UserRow(id="u-real", email="real@x.com", password_hash="x"))
    except Exception as exc:  # noqa: BLE001 - 已存在则忽略（幂等注册）
        print(f"[e2e] user insert skipped: {exc}")

    return {
        "queue": queue, "results": {}, "sessions": sessions, "deps": deps, "dispatcher": dispatcher,
        "cost_ledger": pg_cost_ledger, "bundle_store": bundle_store,
        "preference_store": preference_store, "retrieval_service": retrieval_service,
    }


def run_case(env: dict, qid: str, text: str, grid: str | None) -> dict:
    """提交一个用例并消费任务，返回结果摘要（含事件 seq 连续性与成本账）。

    每例前置清理：失败任务的重试/恢复机制会把历史任务留在流里（部分带
    resume=1 跳过校验），模块级清理不足——按用例清空任务流与 checkpoint，
    保证 process_one 消费的正是本例刚入队的任务。
    """
    import json
    import time as _t

    import pg8000.native as _pg
    import redis as redis_mod

    _cl = redis_mod.from_url(REDIS_URL)
    _cl.delete(_QUEUE_KEY)
    _pg_con = _pg.Connection("widgetpilot", host="127.0.0.1", port=5432,
                             database="widgetpilot_test", password="widgetpilot_dev")
    _pg_con.run("DELETE FROM checkpoint")

    sessions = env["sessions"]
    sid = sessions.create("u-real", "真实E2E", grid).id
    row = sessions.submit_message(sid, "u-real", text, [])
    env["queue"].enqueue({
        "session_id": sid, "user_id": "u-real",
        "run_id": row.run_id or "",
        # trace_id 必带（dispatcher KeyError fail-fast 口径，与生产入队点对齐）
        "trace_id": f"trace-{__import__('uuid').uuid4().hex[:12]}",
        "description": text, "grid": grid or "",
        "attachment_ids": [],
    })
    t0 = _t.monotonic()
    # 多控件扇出（ADR-006）：父任务 fan-out 后子任务需继续消费直到会话终态。
    # 有界循环（防挂起死循环）：AWAITING_INPUT 也是合法终态即停。
    processed = 0
    for _ in range(12):
        got = env["dispatcher"].process_one()
        if got == 0:
            break
        processed += got
        if sessions.get(sid).state in ("COMPLETED", "FAILED", "AWAITING_INPUT", "CANCELLED"):
            break
    duration = round(_t.monotonic() - t0, 1)
    final = sessions.get(sid)
    client = redis_mod.from_url(REDIS_URL)
    rows = client.xrange(f"checkpoint:events:{sid}") or []
    seqs = []
    for _, fields in rows:
        if fields is None:
            continue
        raw = fields.get("data") or fields.get(b"data")
        if raw is None:
            continue
        data = raw if isinstance(raw, str) else raw.decode("utf-8")
        try:
            seqs.append(json.loads(data)["seq"])
        except Exception as exc:  # noqa: BLE001 - 非 JSON 帧跳过（调试留痕）
            print(f"[e2e] non-json frame: {exc}")
    # 契约口径（2026-11-27 统一 seq 域根治后修正）：seq 无撞号 + 无断裂即合格。
    # xadd 物理顺序允许非单调——checkpoint 的 seq 在迭代开头预占（供 span 对齐），
    # 护栏/重投等外部 emit 端在模型调用窗口内 INCR+xadd，物理上先于 checkpoint；
    # seq 是权威排序键（SSE 续传/前端按 seq 排序），物理顺序不是契约。旧断言把
    # "物理单调"当"无撞号"的近似，与旧实现的双域撞号一并淘汰。
    seq_ok = (
        len(seqs) == len(set(seqs))
        and (not seqs or sorted(seqs) == list(range(min(seqs), min(seqs) + len(seqs))))
    )
    ledger_rows = env["cost_ledger"].entries_for_session(sid)
    ledger = {}
    if ledger_rows:
        lr = ledger_rows[-1]
        for attr in ("tokens", "iterations", "tool_calls", "sandbox_minutes", "model_tier", "generation_path"):
            ledger[attr] = getattr(lr, attr, None)
    bundle = final.bundle_ref or ""
    res = {
        "quest": qid, "session_id": sid, "run_id": row.run_id or "",
        "processed": processed,
        "final_state": final.state.value if hasattr(final.state, "value") else str(final.state),
        "reason_code": str(final.reason_code) if final.reason_code else None,
        "duration_s": duration,
        "events": len(seqs), "seq_contiguous": seq_ok,
        "cost_ledger_rows": len(ledger_rows), "cost": ledger,
        "bundle_ref": bundle,
        "bundle_verified": bool(bundle) and env["bundle_store"].get(bundle, "u-real") is not None,
    }
    env.setdefault("results", {})[qid] = res
    return res


from tests.realmodel.conftest import PG_DSN, REDIS_URL
