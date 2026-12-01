"""M04 编排回路 dispatcher——组合根 + 五步编排（§4.2-A 五件套拆分）。

五件套（services/orchestrator/dispatch/）：
- QueueClient（RedisTaskQueue）：Redis Streams 队列（消费/ACK/PEL 重投/死信）；
- GateKeeper：校验链 + 拒绝/挂起分流 + question 事件化；
- ChannelRouter：意图识别信息准备通道分流（ADR-024 v2）；
- FanoutPlanner + Aggregator：多控件规划扇出 / Coordinator fan-in 聚合；
- WriteBack：终态回写 + FactSummary + task_turn。

Dispatcher.process_one 退化为五步编排：消费 → GateKeeper → FanoutPlanner →
ChannelRouter+run() → WriteBack/Aggregator。**ACK 收口唯一出口**：任务处理体
（_handle）内的任何提前返回都落入 process_one 的 else 分支统一 ACK——旧实现
"try 内 return 须手动 ACK"的控制流坑（两处注释自认）随结构消失。

关键不变量（review 修复沿用）：
- 任务携带 user_id，挂起回写用真实 owner；
- 仅 _handle 正常返回才 ACK；异常留 PEL 由 XAUTOCLAIM 重投，超限写死信；
- 恢复任务由 worker 从 sessions 表按 run_id 反查完整 session_id/user_id 后入队；
- DONE 无可信产物转 FAILED（不假绿）。

类型契约：Task 走 JsonObject（Redis JSON 边界，取值先经 task_str 收窄）；
interp_context 同为 JsonObject，其嵌套 instances/target 先 isinstance 判型再取字段；
brief_store 以 TaskBriefStorePort 精确注解（append-only 端口，鸭子实现零改动）。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Final

from packages.agent_core.injection import Deps
from packages.agent_core.loop.run import run, run_trace_context
from packages.agent_core.tools.registry import level0
from packages.agent_core.types import (
    Input,
    JsonObject,
    State,
    TerminalKind,
)
from packages.contracts.enums import SessionState
from services.control_plane.sessions.service import SessionService
from services.guardrails.types import ValidationResult
from services.orchestrator.dispatch.channel_router import (
    ChannelRouter,
    DeterministicRunnerFn,
    OccurrenceSink,
)
from services.orchestrator.dispatch.fact_reader import read_fact_summary_with_index
from services.orchestrator.dispatch.fanout_planner import Aggregator, FanoutPlanner

# 公开符号重导出（worker.py / server.py / 场景驱动的既有 import 面）：
# 五件套拆分后各符号的真身在 dispatch/ 包，此处组合根保持原 import 路径稳定。
from services.orchestrator.dispatch.fields import (
    _FIELD_BRANCH,
    _FIELD_DESC,
    _FIELD_FACT_REF,
    _FIELD_GRID,
    _FIELD_PARENT_RUN,
    _FIELD_RETRIES,
    _FIELD_RUN,
    _FIELD_SESSION,
    _FIELD_TARGET_TASK,
    _FIELD_TASK_ID,
    _FIELD_TASK_INDEX,
    _FIELD_TRACE,
    _FIELD_USER,
    _MAX_RETRY,
    TASK_QUEUE_KEY,
    Task,
    ValidatorFn,
    needs_clarification_answer,
    task_attachments,
    task_str,
)
from services.orchestrator.dispatch.fields import (
    normalize_reason as _normalize_reason,
)

__all__ = [
    "TASK_QUEUE_KEY",
    "Dispatcher",
    "RedisTaskQueue",
    "Task",
    "ValidatorFn",
    "_normalize_reason",
    "needs_clarification_answer",
]
from services.orchestrator.dispatch.gate_keeper import GateKeeper
from services.orchestrator.dispatch.queue_client import RedisTaskQueue
from services.orchestrator.dispatch.write_back import WriteBack
from services.orchestrator.llm_artifact import LlmArtifactSinkFn
from services.orchestrator.memory.ports import FactSummaryStorePort
from services.orchestrator.reasoning import ReasoningStage
from services.orchestrator.reasoning_events import ReasoningSink
from services.orchestrator.tasks.brief_store import TaskBriefStorePort
from services.orchestrator.tasks.ports import PlanLLM, TaskStorePort, TaskTurnStorePort
from services.orchestrator.tasks.states import TaskState

logger = logging.getLogger(__name__)

_MAX_GATE_RETRY: Final[int] = 1
"""门禁失败重掷上限（方差兜底）：1 次重掷已把双连败概率压到方差平方级，且控成本。"""

_GATE_RETRY_FEEDBACK: Final[str] = (
    "上一版 TSX 未通过沙箱/契约门禁（尺寸断言/运行时报错/契约违规之一）。"
    "请修正问题后重新输出完整 DONE 信封（完整 TSX + grid），不要重复上一版的错误。"
)

_TERMINAL_SESSION_STATES: frozenset[SessionState] = frozenset(
    {SessionState.COMPLETED, SessionState.FAILED, SessionState.CANCELLED}
)
"""终态会话集合（与 sessions.service._TERMINAL_STATES 同口径；消费侧防御校验用）。"""


def _l0_catalog() -> tuple[JsonObject, ...]:
    """从启动期冻结的 registry 取 L0 目录（ADR-003 / B1）。"""
    return tuple(level0())


class Dispatcher:
    """消费任务并驱动 agent loop，终态回写会话状态（五件套组合根）。"""

    def __init__(
        self,
        queue: RedisTaskQueue,
        deps: Deps,
        sessions: SessionService,
        validator: ValidatorFn,
        input_enricher: Callable[[Input], Input] | None = None,
        cost_sink: Callable[[State], None] | None = None,
        fact_summary_store: FactSummaryStorePort | None = None,
        *,
        task_store: TaskStorePort | None = None,
        plan_llm: PlanLLM | None = None,
        task_turn_store: TaskTurnStorePort | None = None,
        deterministic_runner: DeterministicRunnerFn | None = None,
        brief_store: TaskBriefStorePort | None = None,
        terminal_event_emitter: Callable[[State], None] | None = None,
        artifact_verifier: Callable[[str, str], bool] | None = None,
        occurrence_sink: OccurrenceSink | None = None,
        reasoning_sink_factory: Callable[[str, str], ReasoningSink] | None = None,
        llm_artifact_sink: LlmArtifactSinkFn | None = None,
    ) -> None:
        """注入任务队列、执行依赖、会话服务与校验链，装配五件套。

        Args:
            queue: 任务队列（消费 + ACK + 死信）。
            deps: M03 run() 的全部依赖（生产真实 / 测试 fake）。
            sessions: 会话状态机服务（终态回写）。
            validator: M06 校验链入口（A1）；生产注入真实装配，测试注入放行桩。
            input_enricher: v1.6 上下文端口注入回调（生产由 worker 绑定真实
                Preference/Procedure 端口）；None 时 Input 不带数据端口。
            cost_sink: B7 终态成本落账回调（生产由 worker 绑定真实 PG）。
            fact_summary_store: ADR-009 会话事实摘要存储；None 时不注入/不生成事实。
            task_store: ADR-006 generation_task 存储；None 时多任务路径不可用。
            plan_llm: ADR-006 约束式规划器真实端口；None 时多任务规划 fail-fast。
            task_turn_store: ADR-009 task_turn 存储（生产 PgTaskTurnStore）。
            deterministic_runner: P1 确定性通道钩子；None 或开关 off 时零注入。
            terminal_event_emitter: #42 确定性命中分支的终态事件发射器。
            artifact_verifier: ADR-019 D4/D5：校验 (bundle_id, user_id) 真实产物。
            occurrence_sink: ADR-019 D3 分流决策留证回调。
            reasoning_sink_factory: ADR-008 L2 确定性解释写入端口工厂。
            llm_artifact_sink: ADR-021 LLM 产物物化工厂（模型 DONE 信封 tsx →
                三门禁 → 真成包）。None 且 tsx 非空 → 维持 FAILED（不静默）。
        """
        self._queue = queue
        self._deps = deps
        self._sessions = sessions
        self._validator = validator
        self._input_enricher = input_enricher
        self._cost_sink = cost_sink
        self._fact_summary_store = fact_summary_store
        self._task_store = task_store
        self._plan_llm = plan_llm
        self._task_turn_store = task_turn_store
        self._deterministic_runner = deterministic_runner
        self._brief_store = brief_store
        self._terminal_event_emitter = terminal_event_emitter
        self._artifact_verifier = artifact_verifier
        self._occurrence_sink = occurrence_sink
        self._reasoning_sink_factory = reasoning_sink_factory
        self._llm_artifact_sink = llm_artifact_sink
        # question 事件化补漏（ADR-024 N1）：validate_chain 语义挂起与扇出子任务
        # 澄清此前只回写状态不发事件帧；缺省从 deps 装配（有 event_bus 即可直发）。
        from services.orchestrator.dispatcher_events import (
            make_ask_user_event_emitter,
            make_notice_event_emitter,
        )

        self._ask_user_emitter = make_ask_user_event_emitter(deps)
        self._notice_emitter = make_notice_event_emitter(deps)
        # Coordinator fan-in 事件的原子 seq 分配器：统一 seq 域（2026-11-27）——
        # 优先复用 deps 注入的实例（与 run 内核/护栏同计数器）；deps 未注入时
        # 按队列 Redis URL 构造（同 key 同域），两者皆无则 fan-in fail-fast。
        from services.orchestrator.tasks.events import RedisSeqAllocator

        redis_url = getattr(queue, "_redis_url", "")
        # ADR-031：生产路径 deps 必注入带 PG 水位的分配器（worker 已 fail-fast）；
        # 这里仅测试装配兜底，且不再用弱水位猜——计数器 key 缺失而未注入水位
        # 端口时 RedisSeqAllocator 直接 fail-fast，杜绝 seq 静默回退撞号。
        self._seq_allocator = (
            deps.seq_allocator
            if deps.seq_allocator is not None
            else (RedisSeqAllocator(str(redis_url)) if redis_url else None)
        )
        # —— 五件套装配（§4.2-A）——
        self.gatekeeper = GateKeeper(sessions, validator, self._ask_user_emitter)
        self.router = ChannelRouter(deterministic_runner, occurrence_sink)
        self.planner = FanoutPlanner(
            deps, sessions, queue, task_store, plan_llm, occurrence_sink,
        )
        self.aggregator = Aggregator(deps, sessions, task_store, self._seq_allocator)
        self.writeback = WriteBack(
            deps, sessions, fact_summary_store, task_store, task_turn_store,
            llm_artifact_sink, artifact_verifier,
        )

    def _harness_reason(
        self, session_id: str, run_id: str, text: str, stage: ReasoningStage,
        *, task_id: str | None = None, branch_id: str | None = None,
    ) -> None:
        """ADR-008 L2：状态迁移的确定性解释（零 LLM）；无 sink 端口时省略。"""
        if self._reasoning_sink_factory is None:
            return
        sink = self._reasoning_sink_factory(session_id, run_id)
        sink.emit_harness(
            text, stage, task_id=task_id, branch_id=branch_id,
            session_id=session_id, run_id=run_id,
        )

    def process_one(self) -> int:
        """消费并处理一条任务；无任务返回 0。

        Returns:
            本次处理的任务数（0 或 1）。
        """
        tasks = self._queue.consume(batch=1)
        if not tasks:
            return 0
        task = tasks[0]
        session_id = task_str(task.get(_FIELD_SESSION))
        run_id = task_str(task.get(_FIELD_RUN))
        user_id = task_str(task.get(_FIELD_USER))
        # P2 #36：per-request 上下文（user/session）set + finally reset。
        # run_forever 同线程复用、worker 线程池复用，裸 set 会跨任务串号。
        from services.orchestrator.request_context import (
            DEFAULT_GENERATION_PATH,
            clarification_payload_var,
            generation_path_var,
            session_id_var,
            user_id_var,
        )

        _tok_user = user_id_var.set(user_id)
        _tok_session = session_id_var.set(session_id)
        _tok_path = generation_path_var.set(DEFAULT_GENERATION_PATH)
        _tok_payload = clarification_payload_var.set("")
        # M17-M20 拷问修复（2026-11-26）：任务级全链路 trace——意图/护栏校验
        # （guard/routing 事件）与 run() 内 CALL_MODEL/TERMINAL span 共用同一
        # trace_id（run() 复用已设上下文），trace 平台才能聚合到意图阶段。
        # 2026-11-29 透传收口：trace_id 由 HTTP/扇出/恢复生产者随任务下传，
        # 此处直接读取——缺失即 KeyError fail-fast，不再本地补生成（不兼容旧载荷）。
        _tok_trace = run_trace_context.set(
            (session_id, run_id, task_str(task[_FIELD_TRACE]))
        )
        try:
            # §4.2-A：任务处理体独立成方法——其内部任何提前返回都落入下方
            # else 分支统一 ACK，"try 内 return 须手动 ACK"坑随结构消失。
            self._handle(task, session_id, run_id, user_id)
        except Exception:
            # review B2：失败不 ACK，留 PEL 由 xautoclaim 重投；超限写死信
            retries = int(task_str(task.get(_FIELD_RETRIES, "0")) or "0")
            if retries >= _MAX_RETRY:
                self._queue.dead_letter(task)
            raise
        else:
            self._queue.ack(task)  # ACK 唯一出口：处理体正常返回（含全部早退路径）
        finally:
            # P2 #36 / P1 D2：四个 ContextVar 全部复位，防跨任务串号。
            clarification_payload_var.reset(_tok_payload)
            generation_path_var.reset(_tok_path)
            session_id_var.reset(_tok_session)
            run_trace_context.reset(_tok_trace)
            user_id_var.reset(_tok_user)
        return 1

    def _handle(
        self, task: Task, session_id: str, run_id: str, user_id: str
    ) -> None:
        """单任务处理体（五步编排）；早退即处理完成（由 process_one 统一 ACK）。

        步骤：①消费侧防御（终态/挂起丢弃）→ ②GateKeeper 校验链 →
        ③FanoutPlanner 规划扇出 → ④ChannelRouter 分流 + run() 驱动 →
        ⑤WriteBack/Aggregator 回写聚合。
        """
        # ① 消费侧防御性校验（2026-11-27 S 矩阵 ERROR 根治）：残留/重投任务
        # 不得改写已终态或挂起中的会话——终态会话的任务（含子任务，fan-in
        # 已聚合）、AWAITING_INPUT 会话的非澄清重入普通任务一律丢弃
        # （不 ACK 会被 XAUTOCLAIM 无限重投；此处返回即由唯一出口 ACK）。
        # 澄清重入（clarification_reply=1）、恢复（resume=1）与扇出子任务
        # （带 task_index，ADR-006：子任务按自身语义执行）放行。
        session_row = self._sessions.get(session_id)
        is_child_task = task_str(task.get(_FIELD_TASK_INDEX)) != ""
        if session_row.state in _TERMINAL_SESSION_STATES or (
            session_row.state is SessionState.AWAITING_INPUT
            and not is_child_task
            and not needs_clarification_answer(task)
        ):
            logger.warning(
                "stale task dropped: session=%s state=%s run=%s desc=%.40s",
                session_id, session_row.state.value, run_id,
                task_str(task.get(_FIELD_DESC)),
            )
            return
        # ② GateKeeper：校验链先过（ADR-006 V1 安全门禁：规划任务也先过）。
        validation = self.gatekeeper.check(session_id, run_id, user_id, task)
        task_id_now = task_str(task.get(_FIELD_TASK_ID)) or None
        branch_now = task_str(task.get(_FIELD_BRANCH)) or None
        if validation is not None and not validation.ok:
            # ADR-008 L2：护栏拒绝/规格挂起的确定性解释（零 LLM）
            self._harness_reason(
                session_id, run_id, "意图校验未通过，已按门禁处置",
                ReasoningStage.INTENT, task_id=task_id_now, branch_id=branch_now,
            )
            return  # 硬拒绝/挂起已回写，不进规划也不进模型
        self._harness_reason(
            session_id, run_id, "意图校验通过，开始执行",
            ReasoningStage.INTENT, task_id=task_id_now, branch_id=branch_now,
        )
        # ③④ ChannelRouter 分流 + run() 驱动（validation None=恢复任务直跑）。
        # ADR-033：扇出门移入 _drive_run（解析之后消费 IntentIR，时序对调）。
        # ADR-028 目标11：DISPATCH 为 worker 子树根（HTTP_ENTRY 在控制面），
        # INTERPRET/CALL_MODEL/WRITE_BACK 经 current_span_id 嵌套其下；
        # trace 上下文覆盖整个 _drive_run（同线程 run() 内 span 同树）。
        if validation is None or validation.ok:
            from packages.agent_core.loop.run import run_trace_context

            trace_id = task_str(task.get(_FIELD_TRACE)) or f"trace-{run_id}"
            _ctx_token = run_trace_context.set((session_id, run_id, trace_id))
            try:
                with self._trace_span(session_id, run_id, "DISPATCH"):
                    self._drive_run(task, session_id, run_id, user_id, validation)
            finally:
                run_trace_context.reset(_ctx_token)

    def _trace_span(self, session_id: str, run_id: str, node: str, **attrs: object):
        """ADR-028 目标11：worker 侧 span 工厂（seq 与事件同域；缺依赖降级 no-op）。"""
        import contextlib

        tracer = getattr(self._deps, "tracer", None)
        if tracer is None or self._seq_allocator is None:
            return contextlib.nullcontext()
        try:
            seq = self._seq_allocator.next(session_id)
        except Exception:  # noqa: BLE001 - seq 分配失败不阻断业务
            return contextlib.nullcontext()
        return tracer.span(node, seq=seq, session_id=session_id, run_id=run_id, **attrs)

    def _ensure_task_row(
        self, task: Task, session_id: str, run_id: str,
        interp_context: JsonObject,
    ) -> None:
        """ADR-028 目标1：直路任务补 generation_task 行 + initial 任务书落库。

        任务创建时机前移到信息准备后（有 interp_context 即有任务书）；fanout
        子任务已有行，只补任务书。append-only：同任务重投按 brief_id 幂等。
        """
        task_id = task_str(task.get(_FIELD_TASK_ID))
        if not task_id and self._task_store is not None:
            from services.orchestrator.tasks.pg_stores import GenerationTaskData
            from services.orchestrator.tasks.states import TaskState

            desc = task_str(task.get(_FIELD_DESC)) or ""
            task_id = f"tsk-{run_id}"
            self._task_store.create_many([
                GenerationTaskData(
                    id=task_id,
                    session_id=session_id,
                    parent_run_id=run_id,
                    run_id=run_id,
                    original_description=desc,
                    description=desc,
                    task_index=0,
                    task_total=1,
                    state=TaskState.RUNNING.value,
                )
            ])
            task[_FIELD_TASK_ID] = task_id
        if (
            self._brief_store is not None
            and task_id
            and not self._brief_store.has_for_task(task_id)
        ):
            from services.orchestrator.tasks.brief_store import (
                TaskBriefData,
                brief_id_for_task,
            )

            # B3 收口（2026-12-01 审计）：channel 产出 task_type ∈ {generate,
            # modify, continue}，契约 enum（BriefTaskType）用 "create"——写入端
            # 归一化映射，任务书落库恒满足 schema（审计确认此前违反 enum）。
            raw_type = str(interp_context.get("task_type") or "create")
            ctx_type = {"generate": "create"}.get(raw_type, raw_type)
            desc = task_str(task.get(_FIELD_DESC)) or ""
            parent_brief_id: str | None = None
            payload: JsonObject = interp_context
            kind = "initial"
            # ADR-028 目标4：续做/任务书修改——「目标任务书+本轮新描述+新附件」
            # 确定性合并后落库（kind=continuation，parent 指向目标任务书）；
            # 基于最新任务书全量合并，append-only 绝不 UPDATE 旧行。
            target = interp_context.get("target")
            if (
                ctx_type in ("continue", "modify")
                and isinstance(target, dict)
                and isinstance(raw_brief := target.get("brief"), dict)
            ):
                from services.orchestrator.tasks.brief_merge import merge_brief_payload

                # 复用判型时的局部变量，避免二次索引丢失窄化（取值与运行路径不变）
                target_brief = raw_brief
                new_slots: JsonObject = {}
                instances = interp_context.get("instances")
                if isinstance(instances, list):
                    for inst in instances:
                        if isinstance(inst, dict) and isinstance(slots := inst.get("slots"), dict):
                            # 复用判型时的局部变量；原二次索引取值相同，仅静态窄化生效
                            new_slots.update(slots)
                parent_brief_id = str(target_brief.get("brief_id") or "")
                payload = merge_brief_payload(
                    target_brief,
                    desc,
                    new_slots,
                    tuple(task_attachments(task)),
                )
                kind = "continuation" if ctx_type == "continue" else "merged"
            self._brief_store.append(TaskBriefData(
                brief_id=brief_id_for_task(task_id),
                task_id=task_id,
                session_id=session_id,
                kind=kind,
                task_type=ctx_type,
                parent_brief_id=parent_brief_id or None,
                source_description=desc,
                payload=payload,
            ))

    def _emit_continue_failure_notice(
        self, task: Task, session_id: str, run_id: str,
        interp_context: JsonObject,
    ) -> None:
        """ADR-028 目标3：续做命中失败任务 → 失败摘要 notice 进会话流。"""
        if self._notice_emitter is None:
            return
        if str(interp_context.get("task_type")) != "continue":
            return
        target = interp_context.get("target")
        if not isinstance(target, dict):
            return
        failure_text = str(target.get("failure_text") or "")
        if not failure_text:
            return
        self._notice_emitter(session_id, run_id, {
            "notice": failure_text,
            "task_id": str(target.get("task_id") or ""),
            "reason_code": str(target.get("failure_summary") or ""),
        })

    def _drive_run(
        self, task: Task, session_id: str, run_id: str, user_id: str,
        validation: ValidationResult | None,
    ) -> None:
        """④⑤ 组合：构造 run_input → 通道分流 → run() → 回写/聚合。"""
        # B2（v1.6）：把 M06 放行结论全字段传进 run()，不重复校验、不丢档位建议。
        # B3：从 SessionRow 读用户澄清回答，回注 State.clarification_answer
        # （M04 answer_clarification 已写 SessionRow，但 dispatcher 恢复时未传给 run）。
        clarification_answer: str | None = None
        # 复审修复（M04:383）：澄清重入只带 clarification_reply=1、不带 resume=1，
        # 原判定致 SessionRow.clarification_answer 读不到、纯文本澄清答案进不了 prompt。
        # 注意：绝不在 server payload 加 resume=1——那会跳过校验链放开门禁。
        if needs_clarification_answer(task):
            session_row = self._sessions.get(session_id)
            clarification_answer = session_row.clarification_answer
        # ADR-009/ADR-012：事实读取容错为空串（省略该段，不阻断任务）。
        # fork 任务带 fact_summary_ref → 读分叉点快照；否则读最新行。
        fact_index, fact_text = 0, ""
        fact_ref_raw = task_str(task.get(_FIELD_FACT_REF))
        if fact_ref_raw:
            from services.orchestrator.memory.fact_summary_store import (
                decode_fact_ref,
            )

            decoded = decode_fact_ref(fact_ref_raw)
            if decoded is not None and self._fact_summary_store is not None:
                try:
                    fact_text = self._fact_summary_store.read_at(*decoded)
                    fact_index = decoded[1]
                except Exception as exc:  # noqa: BLE001 - 事实读取失败只省略
                    logger.warning("fact snapshot read failed; omit segment: %s", exc)
        if not fact_text:
            fact_index, fact_text = read_fact_summary_with_index(
                self._fact_summary_store, session_id
            )
        run_input = Input(
            text=task_str(task.get(_FIELD_DESC)),
            grid=task_str(task.get(_FIELD_GRID)) or None,
            capability_catalog=_l0_catalog(),  # ADR-003 / B1：L0 目录进上下文
            model_tier=validation.model_tier if validation else None,
            evidence_ref=validation.evidence_ref if validation else None,
            widget_type=(
                validation.widget_type.value if validation and validation.widget_type else None
            ),
            intent_normalized=(
                validation.intent_normalized.value
                if validation and validation.intent_normalized else None
            ),
            attachments=list(
                validation.attachment_refs
                if validation and validation.attachment_refs
                else task_attachments(task)
            ),
            clarification_answer=clarification_answer,
            context_user_id=user_id,  # v1.6：记忆端口读取的租户键
            fact_summary=fact_text,
            # ADR-009/ADR-012 M6：fork 任务带分叉点快照引用 → 读历史行，
            # 不读会话最新（从历史分支续跑的上下文回灌语义才成立）。
        )
        # v1.6：生产由 worker 注入真实记忆检索端口（B1/B6/B8），测试不注入则省略数据槽。
        if self._input_enricher is not None:
            run_input = self._input_enricher(run_input)
        # ADR-006：子任务带 task_id → 更新 generation_task 为 RUNNING。
        task_id = task_str(task.get(_FIELD_TASK_ID))
        if task_id and self._task_store is not None:
            self._task_store.update_state(
                task_id, TaskState.RUNNING.value, run_id=run_id
            )
        # ④ ChannelRouter：意图识别信息准备通道优先（validation.ok 后一次分流，
        # 安全校验不重复）。命中 rejected/clarification → State 走同一后置义务链；
        # prepared → interp_context 拼进 prompt 交主 LLM；纯 fallback / 开关 off /
        # 通道异常 → (None, None) → 原 run() 链路。
        with self._trace_span(session_id, run_id, "INTERPRET"):
            state, interp_context = self.router.route(session_id, run_id, run_input)
        # ADR-033：扇出门（解析之后消费 IntentIR，时序对调）——MULTI 族或
        # instances>1 才调规划器；澄清/拒绝（state 非 None）、解析失败
        # （fallback/CLARIFY）、子任务（task_index 在场，防递归）与恢复任务
        # （validation=None）不进门，走单任务直路。N/描述/附件分配仍全由
        # PlanLLM 裁定（门只决定"调不调"）。
        if (
            validation is not None
            and state is None
            and interp_context is not None
            and task_str(task.get(_FIELD_TASK_INDEX)) == ""
            and self.planner is not None
            and self.planner.plan_and_fanout(
                session_id, run_id, user_id, task,
                intent_ir=interp_context.get("intent_ir"),
            )
        ):
            return  # N>1 已扇出 / 歧义已挂起（父任务 ACK）
        # ADR-028 目标1/2：任务与任务书创建期落库——直路补 generation_task 行
        # （任务级档案、续做定位锚点），有 interp_context 即写 initial 任务书
        # （append-only，重投幂等）。
        if interp_context is not None:
            try:
                self._ensure_task_row(task, session_id, run_id, interp_context)
            except Exception as exc:  # noqa: BLE001 - 档案写失败不阻断生成主链
                logger.warning("task/brief archive write failed; continue: %s", exc)
            self._emit_continue_failure_notice(task, session_id, run_id, interp_context)
        deterministic_hit = state is not None
        if state is None:
            if interp_context is not None:
                from services.deterministic.channel import render_interp_context

                run_input = replace(
                    run_input,
                    interp_context=render_interp_context(interp_context),
                )
            # ADR-011：子任务直接走 run() 单 agent 内核（角色层已移除）。
            state = run(
                session_id, run_id, run_input, self._deps,
                cost_sink=self._cost_sink,
            )
        elif self._cost_sink is not None and state.terminal is not None:
            # #37：命中确定性分支跳过 run()，但终态仍须落成本账（与
            # run.py:419-420 一致：仅终态落账，clarification 挂起不落）。
            # 只在命中分支调；llm_fallback 由 run() 内部落账，避免重复。
            self._cost_sink(state)
        # ADR-025 方差兜底：物化收口单链路 + 门禁失败有界重掷。
        # 此前物化分叉在 WriteBack（父任务）/ _finish（子任务）两处——同一
        # 功能点双链路；且 DONE 无可信产物直接终态 FAILED，模型方差下用户
        # 只能整体重试。现统一在 run() 返回后立即物化；失败 → 门禁反馈进
        # prompt（结论槽）有界重掷（同 run_id，_persist 续 rev 链；会话尚
        # RUNNING，回写发生在之后）。
        gate_retries = 0
        while (
            self._llm_artifact_sink is not None
            and state.terminal is not None
            and state.terminal.kind is TerminalKind.DONE
            and not state.terminal.bundle_ref
            and state.spec.tsx
            and gate_retries <= _MAX_GATE_RETRY
        ):
            materialized = self._llm_artifact_sink(
                session_id, state.run_id, user_id,
                task_str(task.get(_FIELD_DESC)) or state.spec.intent,
                state.spec.grid, state.spec.tsx, interp_context,
            )
            if materialized:
                bundle_ref, elapsed_ms = materialized
                state = state.bump(
                    terminal=replace(state.terminal, bundle_ref=bundle_ref)
                )
                # ADR-013 §3.4：沙箱真耗时回灌（账本列级 UPDATE）。
                if elapsed_ms > 0 and self._deps.cost_ledger is not None:
                    self._deps.cost_ledger.update_sandbox_minutes(
                        state.run_id, elapsed_ms / 60_000.0
                    )
                break
            gate_retries += 1
            if gate_retries > _MAX_GATE_RETRY:
                logger.warning(
                    "gate retry exhausted (run=%s): DONE without verified "
                    "bundle after %s attempt(s)", run_id, gate_retries,
                )
                break
            # 派生 run_id 重掷（run_id-gN）：同 run_id 重调 run() 会从 checkpoint
            # 恢复到已终态（模型不再被调，等于重物化同款 tsx 必再失败）——
            # 新链才真正重掷。成本/证据归因随派生 id（账本行独立、可观测）。
            retry_run_id = f"{run_id}-g{gate_retries}"
            logger.warning(
                "gate retry %s: DONE without verified bundle; re-drive as %s "
                "with gate feedback", gate_retries, retry_run_id,
            )
            run_input = replace(run_input, gate_feedback=_GATE_RETRY_FEEDBACK)
            state = run(
                session_id, retry_run_id, run_input, self._deps,
                cost_sink=self._cost_sink,
            )
        # 重掷后的终态/产物/账目归因随派生 run_id（task_turn cost_ref 指向真实执行）。
        run_id = state.run_id
        # ADR-008 L2：终态确定性解释（成功/失败结论，不含推理正文；
        # 确定性命中分支同样补发，保证前端推理通道可见）。
        terminal = state.terminal
        done_now = terminal is not None and terminal.kind is TerminalKind.DONE
        self._harness_reason(
            session_id, run_id,
            "本轮生成完成" if done_now else "本轮未通过校验，进入修正",
            ReasoningStage.CODE if done_now else ReasoningStage.REPAIR,
            task_id=task_id or None,
            branch_id=task_str(task.get(_FIELD_BRANCH)) or None,
        )
        # ⑤ WriteBack / Aggregator。
        self._finish(task, session_id, run_id, user_id, state, validation,
                     interp_context, fact_index, deterministic_hit)

    def _finish(
        self, task: Task, session_id: str, run_id: str, user_id: str,
        state: State, validation: ValidationResult | None,
        interp_context: JsonObject | None, fact_index: int,
        deterministic_hit: bool,
    ) -> None:
        """⑤ 回写收口：子任务走 task_turn + fan-in 聚合；父任务走 write_back。"""
        # ADR-028 目标11：WRITE_BACK span（trace 上下文由 DISPATCH 已设）。
        with self._trace_span(session_id, run_id, "WRITE_BACK"):
            self._finish_inner(task, session_id, run_id, user_id, state, validation,
                               interp_context, fact_index, deterministic_hit)

    def _finish_inner(
        self, task: Task, session_id: str, run_id: str, user_id: str,
        state: State, validation: ValidationResult | None,
        interp_context: JsonObject | None, fact_index: int,
        deterministic_hit: bool,
    ) -> None:
        terminal = state.terminal
        task_id = task_str(task.get(_FIELD_TASK_ID))
        # ADR-009：迭代任务写 task_turn（每轮独立 run_id，旧版本不删）。
        target_task_id = task_str(task.get(_FIELD_TARGET_TASK))
        if target_task_id and self._task_turn_store is not None:
            self.writeback.write_task_turn(
                target_task_id, session_id, run_id, task, state,
                fact_index=fact_index,
            )
        if task_id and self._task_store is not None:
            done = terminal is not None and terminal.kind is TerminalKind.DONE
            # #35：子任务澄清挂起（terminal=None + AWAITING_INPUT）必须落
            # AWAITING_INPUT，不可落 FAILED——否则 fan_in 把挂起当终态，
            # 误判整会话失败（is_terminal 不含 AWAITING_INPUT，fan_in 会
            # 返回 terminal=False，等用户回答后重投）。
            awaiting = (
                terminal is None
                and state.phase is SessionState.AWAITING_INPUT
            )
            if awaiting:
                final = TaskState.AWAITING_INPUT.value
            else:
                final = TaskState.DONE.value if done else TaskState.FAILED.value
            # ADR-021×ADR-006（S11/S33）+ ADR-025 物化收口：子任务与父任务
            # 同走 _drive_run 的单链路物化（含门禁重掷）——此处只读终态结果。
            # DONE 无 bundle（无 sink/重掷仍失败）→ 该子任务落 FAILED
            # （ADR-019 D4：不假绿）。
            child_bundle = (
                terminal.bundle_ref if terminal is not None and done else None
            )
            child_no_bundle = bool(done and not child_bundle)
            if child_no_bundle:
                final = TaskState.FAILED.value
            self._task_store.update_state(
                task_id,
                final,
                result_ref=child_bundle or None,
                reason_code=(
                    "NO_VERIFIED_BUNDLE"
                    if child_no_bundle
                    else (
                        terminal.reason_code
                        if terminal is not None and not done
                        else None
                    )
                ),
            )
        parent = task_str(task.get(_FIELD_PARENT_RUN))
        if task_id and parent:
            # B3（review）：子任务不各自写会话终态，交 Coordinator fan-in
            # 在所有子任务终态后幂等裁决（唯一 done + 部分失败 notice）。
            if terminal is None and state.phase is SessionState.AWAITING_INPUT:
                # question 事件化（ADR-024 N1）：子任务澄清挂起此前不发
                # 事件帧（S39 根源之一——前端看不到挂起中的反问）。
                from services.orchestrator.request_context import (
                    clarification_payload_var,
                )

                payload = clarification_payload_var.get() or json.dumps({
                    "reason": state.spec.reason or "SPEC_MISSING",
                    "question": state.spec.question,
                    "choices": [],
                    "missing_slots": [],
                }, ensure_ascii=False)
                self._ask_user_emitter(session_id, state.run_id, json.loads(payload))
            self.aggregator.fan_in_if_complete(session_id, user_id, parent)
        else:
            self.writeback.write_back(
                session_id, user_id, state,
                last_intent=task_str(task.get(_FIELD_DESC)),
                widget_type=(
                    validation.widget_type.value
                    if validation and validation.widget_type else "custom"
                ),
                interp_context=interp_context,
                task_id=task_id or target_task_id,
            )
            # #42：确定性命中跳过 run()（内部发 checkpoint/cost/done），
            # 须补发终态/澄清事件，否则前端 SSE 收不到完成通知。仅非子任务
            # 路径发（子任务由 fan_in 统一发会话级事件，避免重复）。
            if deterministic_hit and self._terminal_event_emitter is not None:
                self._terminal_event_emitter(state)

    def run_forever(self, poll_s: float = 1.0) -> None:
        """worker 主循环：持续消费任务（阻塞读 + 短暂 sleep 让出）。

        Args:
            poll_s: 空轮询间隔秒（consume 自带 block，此处仅兜底）。
        """
        import time

        while True:
            try:
                processed = self.process_one()
            except Exception as exc:  # noqa: BLE001 - 单任务容错，主循环存活（复审 Major）
                print(f"[dispatcher] task failed (left in PEL): {exc}", flush=True)
                processed = 0
            if processed == 0:
                time.sleep(poll_s)
