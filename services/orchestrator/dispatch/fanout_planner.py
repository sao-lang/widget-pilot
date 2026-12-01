"""五件套之四：FanoutPlanner + Aggregator——多控件规划扇出与终态聚合（§4.2-A）。

自 dispatcher._plan_with_cost/_plan_and_fanout/_fan_in_if_complete 原地拆出
（ADR-006/007）：规划→V2→落 task→入队子任务；全部子任务终态后幂等裁决会话终态。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from packages.agent_core.injection import Deps
from packages.contracts.enums import ReasonCode
from services.control_plane.sessions.service import SessionService
from services.orchestrator.dispatch.channel_router import OccurrenceSink
from services.orchestrator.dispatch.fields import (
    _FIELD_ATTACHMENTS,
    _FIELD_DESC,
    _FIELD_GRID,
    _FIELD_PARENT_RUN,
    _FIELD_RUN,
    _FIELD_SESSION,
    _FIELD_TASK_ID,
    _FIELD_TASK_INDEX,
    _FIELD_TASK_TOTAL,
    _FIELD_TRACE,
    _FIELD_USER,
    Task,
    task_str,
)
from services.orchestrator.dispatch.queue_client import RedisTaskQueue
from services.orchestrator.tasks.ports import PlanLLM, TaskStorePort
from services.orchestrator.tasks.states import TaskState

if TYPE_CHECKING:
    from packages.agent_core.injection import SeqAllocator
    from services.orchestrator.tasks.coordinator import TaskResult
    from services.orchestrator.tasks.fanout import FanoutResult
    from services.orchestrator.tasks.ports import PlanningFacts

logger = logging.getLogger(__name__)


class FanoutPlanner:
    """多控件规划：V1 门禁后调规划器，N>1 扇出子任务（每子任务独立 run_id）。"""

    def __init__(
        self,
        deps: Deps,
        sessions: SessionService,
        queue: RedisTaskQueue,
        task_store: TaskStorePort | None,
        plan_llm: PlanLLM | None,
        occurrence_sink: OccurrenceSink | None,
    ) -> None:
        self._deps = deps
        self._sessions = sessions
        self._queue = queue
        self._task_store = task_store
        self._plan_llm = plan_llm
        self._occurrence_sink = occurrence_sink

    def plan_with_cost(
        self, session_id: str, user_id: str, run_id: str,
        facts: PlanningFacts, plan_llm: PlanLLM,
    ) -> FanoutResult | None:
        """P1：调规划器并落规划调用的成本账行；失败告警留证后返回 None（如实回落）。

        - 成功：cost_ledger 追加 generation_path="plan" 一行（run_id={parent}-plan，
          与 N=1 回落时 run() 的父 run_id 账行不撞唯一约束），token 取真实用量
          （GatewayPlanLLM.plan_tokens_used；mock 端口无该属性时按 0 如实落账）。
        - 异常：logger.warning + occurrence 留证（branch=plan-failed），返回 None
          由调用方回落单任务直路——回落是设计允许的 N=1 兜底，但必须留证。
        """
        from services.orchestrator.cost.ports import CostEntry
        from services.orchestrator.memory.repro import (
            ReproInputs,
            compute_repro_fingerprint,
        )
        from services.orchestrator.tasks.fanout import run_fanout_planning

        try:
            result = run_fanout_planning(facts, plan_llm)
        except Exception as exc:  # noqa: BLE001 - 规划失败如实回落 N=1（不静默、不假绿）
            logger.warning(
                "plan llm failed; honest fallback to single-task run(): "
                "session=%s run=%s err=%s", session_id, run_id, exc,
            )
            if self._occurrence_sink is not None:
                try:
                    self._occurrence_sink(session_id, run_id, "llm-only", "plan-failed")
                except Exception as sink_exc:  # noqa: BLE001 - 留证失败不影响回落主链
                    logger.warning("plan-failed occurrence sink error: %s", sink_exc)
            return None
        ledger = self._deps.cost_ledger
        if ledger is not None:
            from packages.contracts.enums import ModelTier

            ledger.append(CostEntry(
                run_id=f"{run_id}-plan",
                session_id=session_id,
                user_id=user_id,
                model_tier=ModelTier.STANDARD.value,
                tokens=int(getattr(plan_llm, "plan_tokens_used", 0) or 0),
                iterations=0,
                tool_calls=0,
                sandbox_minutes=0.0,
                repro_fingerprint=compute_repro_fingerprint(ReproInputs()),
                generation_path="plan",
                created_at=self._deps.clock.now(),
            ))
        return result

    def plan_and_fanout(
        self, session_id: str, run_id: str, user_id: str, task: Task,
        intent_ir: object | None = None,
    ) -> bool:
        """ADR-006 V1→规划→V2→fan-out；返回 True 表示已处理（调用方跳过 run()）。

        触发门 = ``planning_gate(intent_ir)``（ADR-033：解析前移，消费 IntentIR；
        旧 needs_planning 关键词词表退役）——单实例/解析失败返回 False 走 run()
        直路；N>1 → 落 generation_task + 入队子任务；歧义/校验失败 → AWAITING_INPUT；
        规划调用失败 → logger.warning 留证后如实回落 N=1（返回 False，不静默）。
        生产无 plan_llm/task_store 时多任务请求 fail-fast（不静默降级规则规划）。
        """
        from services.orchestrator.tasks.fanout import planning_gate
        from services.orchestrator.tasks.planner import extract_facts

        description = task_str(task.get(_FIELD_DESC))
        if not planning_gate(intent_ir):
            return False  # 单实例/解析失败：走现有 run() 直路（§6.7 零回归）

        if self._plan_llm is None or self._task_store is None:
            raise RuntimeError(
                "multi-widget planning requires PlanLLM + GenerationTaskStore ports "
                "(production must inject real ports; no rule-based fallback)"
            )
        facts = extract_facts(
            session_id,
            run_id,
            description,
            attachments=(),  # 附件事实由 worker 的 enrichment/port 注入后可扩展
            confirmed_grid=None,
            budget_remaining=0.0,
            max_tasks=3,
            trace_id=run_id,
        )
        from packages.contracts.enums import GridSpec

        grid_raw = task_str(task.get(_FIELD_GRID))
        if grid_raw:
            try:
                facts = extract_facts(
                    session_id, run_id, description,
                    confirmed_grid=GridSpec(grid_raw), trace_id=run_id,
                )
            except ValueError:
                pass
        result = self.plan_with_cost(session_id, user_id, run_id, facts, self._plan_llm)
        if result is None:
            # P1：规划调用失败不静默——logger.warning 留痕 + occurrence 留证后
            # 如实回落 N=1 直路（ADR-006 设计允许的兜底），绝不吞任务也不假绿。
            return False
        if result.errors or result.ambiguous_reason:
            reason = result.reason_code or ReasonCode.CLARIFICATION_REQUIRED.value
            # S5（review）：V2 硬拒绝码（幻觉附件 id / 注入 / 契约不符）与 V1 同口径
            # 走 fail（整份拒绝、不落 generation_task）；仅歧义/规格缺失挂起。
            hard_reject = {
                ReasonCode.CONTRACT_MISMATCH.value,
                ReasonCode.GUARD_INPUT_HIT.value,
                ReasonCode.BUDGET_EXHAUSTED.value,
            }
            if reason in hard_reject:
                self._sessions.fail(
                    session_id, reason, f"plan-v2/{session_id}/{run_id}"
                )
            else:
                self._sessions.mark_awaiting_input(session_id, user_id, reason, "")
            return True
        if len(result.tasks) == 1:
            return False  # N=1：沿用现有单任务链路，不启用角色层

        from uuid import uuid4

        from services.orchestrator.tasks.pg_stores import GenerationTaskData

        # B2（review）：每个子任务分配独立 run_id —— generation_task.run_id UNIQUE，
        # 共用父 run_id 会让第 2 个子任务撞约束；同时租约/checkpoint/cost_ledger
        # 都按 run_id 隔离，必须一任务一 run。
        child_runs: tuple[str, ...] = tuple(str(uuid4()) for _ in result.tasks)
        rows: tuple[GenerationTaskData, ...] = tuple(
            GenerationTaskData(
                id=t.task_id,
                session_id=session_id,
                parent_run_id=run_id,
                run_id=child_runs[i],
                original_description=description,
                description=t.description,
                task_index=t.task_index,
                task_total=t.task_total,
                state=TaskState.QUEUED.value,
                grid=t.grid.value if t.grid else None,
                attachment_ids=t.attachment_ids,
                plan_trace_ref=result.plan_trace_ref,
            )
            for i, t in enumerate(result.tasks)
        )
        self._task_store.create_many(rows)
        for t, child_run in zip(result.tasks, child_runs):
            self._queue.enqueue(
                {
                    _FIELD_SESSION: session_id,
                    _FIELD_USER: user_id,
                    _FIELD_RUN: child_run,
                    # 子任务继承父任务 trace_id：扇出链路全部 span/事件聚合到
                    # 同一条 trace（Coordinator fan-in 归因依赖此同源）。
                    _FIELD_TRACE: task_str(task.get(_FIELD_TRACE)),
                    _FIELD_TASK_ID: t.task_id,
                    _FIELD_PARENT_RUN: run_id,
                    _FIELD_TASK_INDEX: str(t.task_index),
                    _FIELD_TASK_TOTAL: str(t.task_total),
                    _FIELD_DESC: t.description,
                    _FIELD_GRID: t.grid.value if t.grid else "",
                    _FIELD_ATTACHMENTS: list(t.attachment_ids),
                }
            )
        return True


class Aggregator:
    """Coordinator fan-in：全部子任务终态时幂等裁决会话终态（唯一 done + notice）。"""

    def __init__(
        self,
        deps: Deps,
        sessions: SessionService,
        task_store: TaskStorePort | None,
        seq_allocator: SeqAllocator | None,
    ) -> None:
        self._deps = deps
        self._sessions = sessions
        self._task_store = task_store
        self._seq_allocator = seq_allocator

    def fan_in_if_complete(
        self, session_id: str, user_id: str, parent_run_id: str
    ) -> bool:
        """ADR-006/007 Coordinator fan-in：全部子任务终态时幂等裁决会话终态。

        子任务不各自写会话终态（否则第 2 个 complete 撞 only-RUNNING 冲突）。
        这里查 generation_task 全量：
        - 全终态 → 确定性 fan_in，单条会话级 done/error + 部分失败 notice，
          并回写一次会话状态；
        - 非终态但**未终态子任务全部处于澄清挂起**（S39/dino 族）→ 会话级
          AWAITING_INPUT 透传（此前静默留 RUNNING——前端拿不到挂起态，
          多控件场景确定性悬置，实测 dino/summary E2E 方差的根因之一）；
        - 其余（仍有子任务在跑/排队）→ False 等后续聚合。
        """
        store = self._task_store
        if store is None:
            return False
        rows = store.list_by_session(session_id)
        children = [r for r in rows if getattr(r, "parent_run_id", "") == parent_run_id]
        if not children:
            return False
        from packages.contracts.enums import SessionState
        from services.orchestrator.tasks.coordinator import (
            TaskResult,
            emit_fan_in,
            fan_in,
        )
        from services.orchestrator.tasks.events import TypedEventEmitter
        from services.orchestrator.tasks.states import TaskState, is_terminal

        results = tuple(
            TaskResult(
                task_id=str(getattr(r, "id", "")),
                state=TaskState(str(getattr(r, "state", "PENDING"))),
                result_ref=str(r.result_ref or ""),
                reason_code=str(r.reason_code or ""),
                task_index=int(getattr(r, "task_index", 0) or 0),
            )
            for r in children
        )
        verdict = fan_in(results, expected_total=len(children))
        if not verdict.terminal:
            # §A 部分挂起透传：未终态子任务全是 AWAITING_INPUT → 会话级挂起
            # （幂等：会话已 AWAITING 则跳过）。会话仍 RUNNING 时才写。
            awaiting = [
                r for r in results
                if r.state is TaskState.AWAITING_INPUT
            ]
            if awaiting and all(
                is_terminal(r.state) or r.state is TaskState.AWAITING_INPUT
                for r in results
            ):
                row_now = self._sessions.get(session_id)
                if row_now.state is SessionState.RUNNING:
                    first = awaiting[0]
                    self._sessions.mark_awaiting_input(
                        session_id, user_id,
                        ReasonCode.CLARIFICATION_REQUIRED.value,
                        f"fanout/{session_id}/{parent_run_id}/{first.task_id}",
                    )
                    logger.info(
                        "fan-in partial awaiting surfaced to session: "
                        "session=%s parent=%s awaiting_tasks=%s",
                        session_id, parent_run_id,
                        [r.task_id for r in awaiting],
                    )
                    return True
            return False
        # 幂等：只有 RUNNING 会话可写终态；重复 fan-in（重投）时 complete 抛
        # ConflictError，这里先读状态跳过，保证"唯一会话级 done"。
        row = self._sessions.get(session_id)
        if row.state not in (SessionState.RUNNING, SessionState.AWAITING_INPUT):
            return True
        if self._seq_allocator is None:
            raise RuntimeError(
                "Coordinator fan-in requires Redis seq allocator "
                "(queue must expose redis URL; no in-memory fallback)"
            )
        emitter = TypedEventEmitter(
            self._deps.event_bus,
            self._seq_allocator,
            session_id,
            parent_run_id,
        )
        emit_fan_in(emitter, verdict, session_id)
        if verdict.state == "COMPLETED":
            # 2026-11-27 场景矩阵 S11/S33 修复：子任务完成时 bundle_id 写在
            # current_bundle_ref（update_state），result_ref 列仅分支路径写——
            # 聚合读错列导致会话 bundle_ref 空串（违反 ADR-019 D4「DONE 必带
            # 真实产物」）。两列都取，非空优先；全空则不假绿，显式 FAILED。
            bundles = [
                b
                for b in (
                    str(
                        getattr(r, "current_bundle_ref", "")
                        or r.result_ref
                        or ""
                    )
                    for r in results
                    if r.state is TaskState.DONE
                )
                if b
            ]
            # sessions.complete 仅接受 RUNNING（§5.2）；AWAITING 会话（如子任务
            # 澄清挂起后用户尚未回答）不强行改写——子任务已全部终态，澄清重入
            # 的 write_back 负责收口，此处只留证避免重投时重复发事件。
            if row.state is SessionState.RUNNING:
                if bundles:
                    self._sessions.complete(session_id, bundles[0])
                    # §4.2-C partial_notice（结构化）：会话 bundle_ref 只能指主
                    # 产物，其余成功产物与失败清单经 notice 事件给控件墙分开展示
                    # ——用户不再只拿到第一个成功产物（bundle_ref 语义不变）。
                    if len(bundles) > 1 or any(
                        r.state is not TaskState.DONE for r in results
                    ):
                        self._emit_partial_notice(
                            emitter, session_id, parent_run_id, bundles, results
                        )
                else:
                    logger.warning(
                        "fan-in all DONE but no verified bundle; fail not fake-green: "
                        "session=%s parent=%s",
                        session_id, parent_run_id,
                    )
                    self._sessions.fail(
                        session_id,
                        "NO_VERIFIED_BUNDLE",
                        f"coordinator/{session_id}/{parent_run_id}",
                    )
            else:
                logger.warning(
                    "fan-in all children terminal but session awaiting; "
                    "leave terminal write to clarification flow: session=%s parent=%s",
                    session_id, parent_run_id,
                )
        else:
            self._sessions.fail(
                session_id,
                verdict.reason_code or ReasonCode.RETRY_EXHAUSTED.value,
                f"coordinator/{session_id}/{parent_run_id}",
            )
        return True

    def _emit_partial_notice(
        self,
        emitter: object,
        session_id: str,
        parent_run_id: str,
        bundles: list[str],
        results: tuple[TaskResult, ...],
    ) -> None:
        """§4.2-C partial_notice：成功产物全清单 + 失败任务清单（notice 事件）。"""
        from services.orchestrator.tasks.states import TaskState

        try:
            payload = {
                "code": "PARTIAL_SUCCESS" if any(
                    r.state is not TaskState.DONE for r in results
                ) else "MULTI_BUNDLE",
                "bundle_refs": bundles,
                "failed_tasks": [
                    {"taskId": r.task_id, "reason_code": r.reason_code}
                    for r in results
                    if r.state is not TaskState.DONE
                ],
            }
            emitter.emit("notice", payload)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - notice 失败不影响会话终态
            logger.warning("partial notice emit failed: session=%s err=%s",
                           session_id, exc)
