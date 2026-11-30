"""M03 显式 agent loop（§11.3 run() 逐字语义，【推导·需评审】辅助函数已固化）。

模型只在 CALL_MODEL 分支出现；每个 super-step：decide → 动作 → checkpoint.save
→ events.emit → budget.check → lease.heartbeat；finally 释放租约。

类型改造后：模型输出的可信结论写入 :class:`SpecState` 显式字段（不再用
``spec["__xxx"]`` 动态键）；所有函数参数、闭包默认值均有明确类型。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextvars import ContextVar
from typing import cast
from uuid import uuid4

from packages.agent_core.budget import meter
from packages.agent_core.constants import LEASE_TTL_S, MAX_ITER
from packages.agent_core.context.budget import (
    MODEL_CONTEXT_WINDOW,
    ContextBudget,
)
from packages.agent_core.context.slots import assemble
from packages.agent_core.errors import CoreError
from packages.agent_core.events import seq as events_seq
from packages.agent_core.injection import Deps, Lease
from packages.agent_core.loop.decide import decide
from packages.agent_core.state.checkpoint import CheckpointStoreExtras, save_checkpoint
from packages.agent_core.tools.invoke import load as load_capability
from packages.agent_core.types import (
    CheckpointNode,
    Decision,
    DecisionKind,
    Input,
    JsonObject,
    JsonValue,
    Message,
    ModelOutput,
    SlotConfig,
    SpecState,
    State,
    TerminalKind,
    Usage,
)
from packages.contracts.enums import AgentEventKind, ModelTier, ReasonCode, SessionState

logger = logging.getLogger(__name__)
"""审计旁路日志：留证失败时告警，不打挂业务（M2 留证隔离纪律）。"""

run_trace_context: ContextVar[tuple[str, str, str] | None] = ContextVar(
    "run_trace_context", default=None
)
"""M18 span 采集上下文：(session_id, run_id, trace_id)。

run() 在生成 trace_id 后设置、finally 复位；services 侧 PgSpanTracer 读取它
给 span 行打归属（packages 不 import services，方向由 services 侧主动读）。
"""

# 模型 final JSON 中会被认定为「可信结论」并写入 SpecState 的字段白名单。
# 键为 JSON 字段名，值为 SpecState 上的目标属性名；白名单之外一律忽略。
# ADR-021：新增 tsx（模型自报 TSX 源码，未过三门禁前只是不可信文本）与
# grid（DONE 信封携带的网格规格，模型显式给出才回填，不推断）。
_TRUSTED_SIGNAL_KEYS: tuple[str, ...] = (
    "signal", "reason", "bundle_ref", "evidence", "question", "capability_id", "level", "args", "surface", "tier",
    "tsx", "grid",
)


def _persist(state: State, deps: Deps, node: CheckpointNode) -> State:
    """同步落盘（rev 单调 + prev_hash 链），返回 rev 已递增的新 State。

    rev 取 max(state.rev, latest_rev+1)：恢复时即使 checkpoint 的 rev 领先于
    loaded state 也不会撞车（主键 (run_id, rev) 唯一）。
    """
    store = deps.checkpoint_store
    rev = max(state.rev, store.latest_rev(state.run_id) + 1)
    to_save = state.bump(rev=rev)
    save_checkpoint(store, to_save, node)
    # states 是测试用便利属性，cast 到带 extras 的视图后写入（规则 6 边界收口）
    cast(CheckpointStoreExtras, store).states[state.run_id] = to_save
    return to_save.bump(rev=rev + 1)


def apply_model_output(state: State, out: ModelOutput) -> State:
    """把「唯一不可信变量」转成可断言的状态迁移。

    final JSON 严格解析；白名单内的字段写入 SpecState 的显式槽位作为可信结论；
    usage 计入本 super-step（由 run 在调用处 add）。
    半截 JSON 不在此触发副作用——本内核只解析 final（partial 归 structured）。

    2026-11-27 真实接入修复：供应商普遍输出 markdown 围栏（```json ... ```），
    直接全文解析必然失败——剥围栏后解析；仍失败抛 CoreError（由 run() 外层
    确定性 FAILED 兜底，不再裸 JSONDecodeError 击穿内核）。
    """
    cleaned = (out.content or "").strip()
    if cleaned.startswith("```"):
        # 剥 ```json / ``` 围栏：取首个围栏到末个闭合围栏之间的内容
        first = cleaned.find("\n")
        last = cleaned.rfind("```")
        if first != -1 and last > first:
            cleaned = cleaned[first + 1:last].strip()
    try:
        payload: JsonValue = json.loads(cleaned) if cleaned else {}
    except json.JSONDecodeError as exc:
        raise CoreError.business(
            "CONTRACT_MISMATCH",
            f"model output is not valid JSON: {exc} | head={out.content[:80]!r}",
        ) from exc
    trusted: JsonObject = {}
    if isinstance(payload, dict):
        # 只拷贝白名单字段，杜绝模型输出污染整个 spec（含 extras）的动态键注入
        for key in _TRUSTED_SIGNAL_KEYS:
            # 逐白名单键读取：命中才写入，避免用 None 覆盖已有可信槽位
            if key in payload:
                trusted[key] = payload[key]
    # 合并现有槽位与本次可信结论后整体校验（model_validate 会校验全部字段），
    # 模型输出的非法 tier / args 会在写入点被 Pydantic 拒绝（fail fast）。
    merged = {**state.spec.model_dump(), **trusted}
    spec = SpecState.model_validate(merged)
    return state.bump(spec=spec)


def apply_capability_result(
    state: State,
    result_ref: str | None,
    *,
    denied_reason: str | None = None,
    count: int | None = None,
    tokens: int | None = None,
) -> State:
    """能力结果引用回灌：写入 tool_result_ref 并把信号切回 CALL_MODEL。

    ADR-003 / B3：拒绝时带 reason 让下一轮 decide/模型自纠正（不抛异常卡死）。
    """
    update: dict[str, JsonValue] = {
        "tool_result_ref": result_ref,
        "signal": DecisionKind.CALL_MODEL.value,
    }
    if denied_reason is not None:
        update["reason"] = denied_reason
    if count is not None:
        update["capability_count"] = count
    if tokens is not None:
        update["capability_tokens"] = tokens
    spec = state.spec.model_copy(update=update)
    return state.bump(spec=spec)


_CAPABILITY_RESULT_PREFIX = "[工具结果·不可信数据] "
"""能力 L1/L2 输出回灌前缀（ADR-014）：恒标不可信数据，只当数据不当指令。"""


def _append_capability_feedback_message(
    state: State, capability_id: str, body: str
) -> State:
    """把能力结果/拒绝事实追加到 messages 末尾（ADR-014 结果回灌闭环）。

    ADR-003 B5 的 ref 仍写 tool_result_ref 供审计/回放；本函数补上"读取方"——
    把截断后的输出作为不可信 system 消息进下一轮 prompt，模型才真的看得到结果。

    只追加不改既有消息：前 6 槽（系统契约→…→用户记忆）字节不变，保住
    ADR-009 的 prompt caching 前缀不变量；结论槽保持在原位置。
    """
    msg = Message("system", f"{_CAPABILITY_RESULT_PREFIX}capability={capability_id}\n{body}")
    msgs = [*state.spec.messages, msg]
    return state.bump(spec=state.spec.model_copy(update={"messages": msgs}))


def _append_denial_message(state: State, capability_id: str, reason: str | None) -> State:
    """把能力拒绝事实注入 system 消息，让下一轮模型自纠正（B3）。"""
    return _append_capability_feedback_message(
        state, capability_id, f"能力加载被拒（{reason}）。请改用其它能力或修正参数后重试。"
    )


def _store_capability_result(deps: Deps, run_id: str, rev: int, output: str) -> str:
    """能力结果落对象存储，ref 只存纯 key（ADR-003 / B5：不内联内容进 checkpoint）。"""
    if deps.object_store is None:
        # 内核兜底：无对象存储时用纯 key 形态（内容由调用方另取，生产必注入 store）
        return f"capability-result/{run_id}/{rev}"
    return deps.object_store.put(f"capability-result/{run_id}/{rev}", output.encode("utf-8"))


def _record_capability_audit(    deps: Deps,
    session_id: str,
    run_id: str,
    trace_id: str,
    capability_id: str,
    level: int,
    surface: str,
    decision: str,
    started_ms: int,
) -> None:
    """记录一条能力请求审计（ADR-003 未完成项3）；无审计端口时跳过。"""
    if deps.capability_audit is None:
        return
    from time import monotonic

    try:
        latency_ms = int((monotonic() * 1000) - started_ms)
        deps.capability_audit.record(
            session_id, run_id, trace_id, capability_id, level, surface, decision, latency_ms
        )
    except Exception as exc:  # noqa: BLE001 - 审计是旁路留证，失败不得击穿校验链
        logger.warning("capability audit record failed (evidence dropped): %s", exc)


def _default_capability_guard(
    # purity-exempt: 五项均为接口约定参数，由生产 Deps 实现消费
    capability_id: str, level: int, surface: str, count: int, tokens: int
) -> tuple[bool, str | None]:
    """内核默认闸门（ADR-003 / B2）：白名单/surface/level 三项确定性判定。

    生产由 Deps.capability_guard 注入完整五项（含 count/token 上限）；此处为
    内核兜底，不 import 上层 services，避免分层反转。
    """
    from packages.agent_core.tools.registry import REGISTRY

    if capability_id not in REGISTRY:
        return False, "CAPABILITY_DENIED: unregistered"
    if surface != "generation":
        return False, "CAPABILITY_DENIED: surface"
    if level not in (1, 2):
        return False, "INPUT_INVALID: level"
    return True, None


def _acquire(deps: Deps, run_id: str) -> Lease | None:
    """抢对象式租约；未注入 LeaseProvider 时返回 None（单测/简化运行）。"""
    if deps.lease_provider is None:
        return None
    return deps.lease_provider.acquire(run_id, deps.owner, LEASE_TTL_S)


def run(session_id: str, run_id: str, user_input: Input | str, deps: Deps, cost_sink: Callable[[State], None] | None = None) -> State:
    """§11.3 原文签名（追加 deps 注入参数；user_input 可为 Input 或 str；cost_sink 为终态成本落账注入点）。"""
    # 入参归一化：结构化 Input 拆出 text/grid，裸字符串按纯文本、无网格处理
    catalog: tuple[JsonObject, ...] = ()
    suggested_tier: ModelTier | None = None
    evidence_ref: str | None = None
    clarification_answer: str | None = None
    context_ports: SlotConfig | None = None
    if isinstance(user_input, Input):
        text, grid = user_input.text, user_input.grid
        catalog = user_input.capability_catalog
        suggested_tier = user_input.model_tier
        evidence_ref = user_input.evidence_ref
        clarification_answer = user_input.clarification_answer
        # v1.6：从 Input 收真实数据端口；无端口时 SlotConfig 全 None → 装配省略对应槽。
        context_ports = SlotConfig(
            capability_catalog=catalog,
            preference_port=user_input.preference_port,
            procedure_port=user_input.procedure_port,
            retrieval_port=user_input.retrieval_port,
            attachment_port=user_input.attachment_port,
            user_id=user_input.context_user_id,
            widget_type=user_input.widget_type or "",
            attachment_refs=tuple(user_input.attachments),
            fact_summary=user_input.fact_summary,
            interp_context=user_input.interp_context,
            gate_feedback=user_input.gate_feedback,
            # §1.3-C 统一上下文预算：按模型窗口推导总预算，各槽配额在装配期
            # 确定性分配（同窗口同配额，prompt caching 前缀字节不受影响）。
            budget=ContextBudget.from_model_window(MODEL_CONTEXT_WINDOW),
        )
    else:
        text, grid = user_input, None

    # 1. 装载状态（checkpoint.load 优先）
    state = deps.checkpoint_store.load(run_id)
    if state is None:
        state = State.initial(session_id, run_id, text, grid)

    # B2/B3（v1.6）：把 M06 放行结论的建议档位、证据引用、澄清回答回注 State。
    # 只在首轮（iteration==0）回注档位建议，避免回边后覆盖重算档位；
    # 澄清回答任何轮次都回注（恢复续跑必须让答案生效，防"假续跑"）。
    if suggested_tier is not None and state.iteration == 0:
        state = state.bump(spec=state.spec.model_copy(update={"tier": suggested_tier}))
    if evidence_ref is not None and state.iteration == 0:
        state = state.bump(spec=state.spec.model_copy(update={"evidence": evidence_ref}))
    if clarification_answer is not None:
        state = state.bump(clarification_answer=clarification_answer)

    # ADR-003 / B1：把 L0 能力目录装配进上下文（系统契约后的固定槽位），
    # 让模型看得见能力并经 LOAD_CAPABILITY 自主选择。
    # v1.6：有任一真实数据端口也要装配（否则记忆/检索/附件永远进不了 prompt）。
    # 用 assemble 保证固定槽位+caching；无端口时对应槽省略，绝不塞占位串。
    has_data_ports = context_ports is not None and any(
        (
            context_ports.preference_port,
            context_ports.procedure_port,
            context_ports.retrieval_port,
            context_ports.attachment_port,
            bool(context_ports.interp_context),
        )
    )
    # gate_feedback 也须装配（ADR-025 方差兜底）：catalog 为空（测试形态/
    # 能力未注册）时裸文本回退会丢掉门禁反馈通道——重掷 prompt 必须可见。
    _gate_feedback = (
        user_input.gate_feedback if isinstance(user_input, Input) else ""
    )
    if catalog or has_data_ports or _gate_feedback:
        slot_config = context_ports if context_ports is not None else SlotConfig(capability_catalog=catalog)
        catalog_messages = assemble(state, slot_config)
        state = state.bump(spec=state.spec.model_copy(update={"messages": catalog_messages}))

    # 2. 抢租约
    lease = _acquire(deps, run_id)
    # M17-M20 拷问修复：dispatcher 预运行意图校验已设上下文时复用其 trace_id，
    # 保证意图/护栏事件与本次 run 的 span 同属一条 trace（全链路聚合）。
    _pre_ctx = run_trace_context.get()
    if _pre_ctx is not None and _pre_ctx[0] == session_id:
        trace_id = _pre_ctx[2]
    else:
        trace_id = f"trace-{uuid4().hex[:12]}"

    def send(
        seq: int | None,
        state: State,
        decision: Decision,
        kind: AgentEventKind | str,
        payload: JsonValue = None,
    ) -> int:
        """发一条事件并返回下一 seq（kind 取 AgentEventKind 契约值，显式传参避开闭包推断陷阱）。

        统一 seq 域（2026-11-27 根治 seq 双域冲突）：``seq is None`` 时从统一域
        分配——注入 SeqAllocator 则 INCR（与护栏/扇出/reasoning/跨进程重投同域），
        否则（未注入的测试形态）退回窗口计数。旧实现对 cost/done 用本地 ``+1``
        预占，与其它 emit 端的 INCR 撞号（真实 E2E 实测 cost=5 撞 guard=5、
        reasoning=18 撞 cost=18、guard=19 撞 done=19），且 PG 历史
        ON CONFLICT DO NOTHING 吞掉撞号事件致历史缺 kind。
        """
        if seq is None:
            if deps.seq_allocator is not None:
                seq = deps.seq_allocator.next(session_id)
            else:
                seq = events_seq.next_seq(deps.event_bus.all(), session_id)
        events_seq.emit(
            seq, state.phase, decision, bus=deps.event_bus,
            session_id=session_id, run_id=run_id, trace_id=trace_id,
            payload=payload, now=deps.clock.now(), kind=kind,
        )
        return seq + 1

    def emit_step_tail(state: State, seq_no: int, decision: Decision) -> int:
        """发一个 super-step 的 checkpoint + cost 事件（seq 域收口共用）。

        统一 seq 域下 seq_no 是本迭代首条事件（CHECKPOINT）的预占 seq；
        cost 由 send(None) 从统一域分配。LOAD_CAPABILITY 自纠正 continue
        路径与主路径共用，保证预占号不发空（否则该号永久断裂）。
        """
        send(seq_no, state, decision, AgentEventKind.CHECKPOINT,
             cast(JsonObject, {"rev": state.rev, "node": decision.kind}))
        return send(None, state, decision, AgentEventKind.COST,
                    cast(JsonObject, {"budget_used": dict(state.budget_used)}))

    # 装载后先做一次预算检查（恢复点也受硬上限约束）
    meter.check(state)

    # M18：span 采集上下文（events 与 trace_span 共用同一 trace_id，对齐键）。
    # 设在 meter.check 之后：预算异常路径不残留 stale 归属（拷问修复 m2）。
    trace_token = run_trace_context.set((session_id, run_id, trace_id))

    try:
        # 挂起态（AWAITING_INPUT）不占计算资源：退出循环，等待 resume
        while (not state.terminal
               and state.phase != SessionState.AWAITING_INPUT
               and state.iteration < MAX_ITER):
            # 4. 纯函数决策（前置于 decide 的取消检查：ADR-024 §4.2-B 生成中
            # 取消——每个 super-step 边界查取消标记，命中即确定性 FAILED
            # (USER_CANCELLED) 终态，已耗成本照常落账，不中断证据链）。
            if deps.cancel_check is not None and deps.cancel_check(run_id):
                state = state.bump(spec=state.spec.model_copy(
                    update={"evidence": f"cancel/{run_id}"}))
                decision = Decision(
                    DecisionKind.FAILED,
                    reason_code=ReasonCode.USER_CANCELLED.value,
                )
            else:
                decision = decide(state)
            # 统一 seq 域（2026-11-27）：分配本迭代首条事件（CHECKPOINT）的 seq，
            # 供 span 对齐与中间态快照；后续 cost/done 由 send(None) 逐条分配。
            # 旧实现只 INCR 一次而 send 本地 +1 预占 2~3 条，与其它 emit 端撞号。
            seq_no: int = (
                deps.seq_allocator.next(session_id)
                if deps.seq_allocator is not None
                else events_seq.next_seq(deps.event_bus.all(), session_id)
            )

            # 5. 分支动作：按 Decision.kind 分派，与 decide 的出口一一对应
            if decision.kind == DecisionKind.CALL_MODEL:
                # M18：模型调用 span（档位/迭代/token 进 trace，瀑布图核心行）
                with deps.tracer.span(
                    "CALL_MODEL", seq=seq_no, iteration=state.iteration,
                    tier=str(decision.tier), stream=True,
                ) as model_span:
                    out = deps.model.complete(decision.messages, tier=decision.tier, stream=True)
                    # 真实契约断言：网关必须返回 ModelOutput；非契约值 fail-fast。
                    # 禁止 str(out) 兜底——那会把上游违约伪装成模型输出吞掉。
                    if not isinstance(out, ModelOutput):
                        raise TypeError(
                            "ModelGateway.complete must return ModelOutput, "
                            f"got {type(out).__name__}"
                        )
                    state = apply_model_output(state, out)
                    state = meter.add(state, usage=out.usage, tier=out.tier)
                model_span.set_attribute(
                    "tokens", out.usage.input_tokens + out.usage.output_tokens
                )
                # 供应商/耗时进 span（2026-11-29 可观测收口）：瀑布图每行
                # CALL_MODEL 可见"哪家供应商、耗时多少"，不再只有 token 数。
                model_span.set_attribute("provider", out.provider)
                model_span.set_attribute("latency_ms", out.latency_ms)
            elif decision.kind == DecisionKind.LOAD_CAPABILITY:
                # ADR-003：① 过闸门（B2）② 执行/加载（FR-4）③ 失败转自纠正（B3）
                # ④ L1/L2 均计 token（B4）⑤ 结果落对象存储、ref 不内联（B5）
                # ⑥ 每个请求留审计证据（未完成项3）。
                from time import monotonic

                started_ms = int(monotonic() * 1000)
                guard_check = (
                    deps.capability_guard.check
                    if deps.capability_guard is not None
                    else _default_capability_guard
                )
                allowed, deny_reason = guard_check(
                    decision.capability_id or "",
                    decision.level,
                    decision.surface,
                    state.spec.capability_count,
                    state.spec.capability_tokens,
                )
                if not allowed:
                    state = apply_capability_result(
                        state,
                        f"capability-denied/{decision.capability_id}",
                        denied_reason=deny_reason,
                    )
                    # B3：把拒绝事实注入消息，让下一轮模型自纠正（而不是盲目重试）
                    state = _append_denial_message(state, decision.capability_id or "", deny_reason)
                    state = meter.add(state, tool_calls=1)
                    _record_capability_audit(
                        deps, session_id, run_id, trace_id, decision.capability_id or "",
                        decision.level, decision.surface, "DENIED", started_ms,
                    )
                    # 统一 seq 域（2026-11-27）：seq_no 已 INCR 预占，continue 前
                    # 必须落盘+发事件，否则该号永久空缺（E2E 实测断裂来源）。
                    state = state.bump(seq=seq_no, iteration=state.iteration + 1)
                    state = _persist(state, deps, CheckpointNode.from_decision(decision.kind))
                    emit_step_tail(state, seq_no, decision)
                    continue
                try:
                    # M18：能力执行 span（能力 id/级别进 trace）
                    with deps.tracer.span(
                        "LOAD_CAPABILITY", seq=seq_no, iteration=state.iteration,
                        capability=decision.capability_id or "", level=str(decision.level),
                    ):
                        result = load_capability(decision)
                except CoreError as exc:
                    # 业务失败（未注册/参数/授权）转自纠正；infra 上抛交重试策略
                    if exc.retryable is False:
                        state = apply_capability_result(
                            state, f"capability-denied/{decision.capability_id}", denied_reason=exc.code
                        )
                        state = _append_denial_message(state, decision.capability_id or "", exc.code)
                        state = meter.add(state, tool_calls=1)
                        _record_capability_audit(
                            deps, session_id, run_id, trace_id, decision.capability_id or "",
                            decision.level, decision.surface, exc.code, started_ms,
                        )
                        # 同上：预占 seq 不可空置，continue 前落盘+发事件。
                        state = state.bump(seq=seq_no, iteration=state.iteration + 1)
                        state = _persist(state, deps, CheckpointNode.from_decision(decision.kind))
                        emit_step_tail(state, seq_no, decision)
                        continue
                    raise
                ref = _store_capability_result(deps, run_id, state.rev, result.output)
                state = apply_capability_result(
                    state,
                    ref,
                    count=state.spec.capability_count + 1,
                    tokens=state.spec.capability_tokens + len(result.output),
                )
                # ADR-014：结果回灌——ref 之外，把截断后的输出作为不可信数据
                # 追加到 messages 末尾，下一轮 decide() 的 CALL_MODEL 才看得到。
                state = _append_capability_feedback_message(
                    state, decision.capability_id or "", result.output
                )
                state = meter.add(
                    state,
                    tool_calls=1,
                    usage=Usage(input_tokens=0, output_tokens=len(result.output)),
                )
                _record_capability_audit(
                    deps, session_id, run_id, trace_id, decision.capability_id or "",
                    decision.level, decision.surface, "LOADED", started_ms,
                )
            elif decision.kind == DecisionKind.REPAIR:
                # 回边，不新增 Run；计数与信号切换由 repair.feedback 统一负责
                from packages.agent_core.structured.repair import (
                    feedback as repair_feedback,
                )
                # M18：回边 span（自纠正次数/错误数进 trace，归因维度③）
                with deps.tracer.span(
                    "REPAIR", seq=seq_no, iteration=state.iteration,
                    error_count=len(decision.errors),
                ):
                    state = repair_feedback(state, decision.errors)
            elif decision.kind == DecisionKind.ASK_USER:
                # 记录本轮澄清次数后暂停，等待用户输入再经 decide 的 RESUME 分支续跑
                state = state.bump(clarify_count=state.clarify_count + 1).pause()
            elif decision.kind == DecisionKind.RESUME_FROM_CLARIFICATION:
                # 澄清已回填：恢复 phase 到运行态，下一轮 super-step 继续
                state = state.resume()
            elif decision.kind == DecisionKind.AWAIT_INPUT:
                # 业务挂起：pause 写入挂起原因，退出 while 等待外部恢复
                state = state.pause(reason=decision.reason_code)
            elif decision.kind in (DecisionKind.DONE, DecisionKind.HANDOFF, DecisionKind.FAILED):
                # 三种终态统一落终止快照；bundle_ref/evidence 取自可信槽位供回溯
                # M18：终态 span（终态类型/reason 进 trace，管线图终点着色依据）
                with deps.tracer.span(
                    f"TERMINAL/{decision.kind.value}", seq=seq_no,
                    iteration=state.iteration,
                    reason_code=decision.reason_code or "",
                ):
                    now = deps.clock.now()
                    state = state.terminate(
                        decision,
                        now=now,
                        bundle_ref=state.spec.bundle_ref,
                        evidence_ref=state.spec.evidence,
                    )

            # 6. 每 super-step 同步落盘（rev 单调 + prev_hash 链）
            state = state.bump(seq=seq_no, iteration=state.iteration + 1)
            state = _persist(state, deps, CheckpointNode.from_decision(decision.kind))

            # 7. 发事件（多种 kind：checkpoint / cost / 业务 kind / 终态）
            # 每个事件独立递增 seq（I8：连续、无重复、无倒序）；checkpoint 用
            # 预占 seq_no，cost/终态由 send(None) 从统一域逐条分配。
            # 捕获当前迭代快照传给 send：保住 load() 后的 None 收窄（闭包内会丢失）
            snap: State = state

            cur_seq = emit_step_tail(snap, seq_no, decision)
            if state.terminal is not None:
                # 终态确定即落成本账（依赖注入点：生产由 worker 注入真实落库回调，
                # 测试不注入则无副作用；非测试兼容桩）。
                if cost_sink is not None:
                    cost_sink(state)
                # 终态事件按 kind 区分 done/error：前端据此关闭或展示失败态
                cur_seq = send(None, snap, decision,
                               AgentEventKind.DONE if state.terminal.kind == TerminalKind.DONE
                               else AgentEventKind.ERROR,
                               cast(JsonObject, {"terminal": state.snapshot()["terminal"]}))
            elif decision.kind == DecisionKind.ASK_USER:
                # 澄清提问事件：把问题文本推给前端 HITL 交互
                cur_seq = send(None, snap, decision, AgentEventKind.ASK_USER,
                               cast(JsonObject, {"question": state.spec.question}))
            elif decision.kind == DecisionKind.AWAIT_INPUT:
                # 挂起事件：透出 reason_code 供前端展示中断原因
                cur_seq = send(None, snap, decision, AgentEventKind.INTERRUPTED,
                               cast(JsonObject, {"reason_code": decision.reason_code}))
            state = state.bump(seq=cur_seq - 1)

            # 8. 成本检查（四维硬上限，确定性中断）
            meter.check(state)

            # 9. 续租
            if lease is not None:
                # 两种注入形态都要续：lease 是本次抢到的对象，provider 是模块级入口
                lease.heartbeat()
                if deps.lease_provider is not None:
                    deps.lease_provider.heartbeat(run_id, deps.owner)

        # 10. 收尾：仅当循环因 MAX_ITER 退出且无终态时补写终态快照
        # （正常终态已在 super-step 落盘，不重复写）
        if state.iteration >= MAX_ITER and state.terminal is None:
            state = state.terminate(
                Decision(DecisionKind.FAILED, reason_code=ReasonCode.RETRY_EXHAUSTED),
                now=deps.clock.now(),
                evidence_ref=f"max-iter/{run_id}",
            )
            state = _persist(state, deps, CheckpointNode.FINAL)
            # MAX_ITER 兜底终态同样要落成本账（B7，与循环内终态一致）。
            if cost_sink is not None:
                cost_sink(state)
        return state
    except CoreError as exc:
        # 可重试基础设施故障原样上抛：dispatcher 不 ACK，任务留 PEL 走有界重投
        # （tests/integration/test_m04_dispatcher.py::test_dispatch_failure_does_not_ack
        # 契约，2026-11-27 回归修复——上轮修复#3 误吞了重试语义）。
        # 仅不可重试（业务/模型错误）转确定性 FAILED，杜绝悬空会话。
        if exc.retryable:
            raise
        state = state.terminate(
            Decision(
                DecisionKind.FAILED,
                reason_code=ReasonCode.MODEL_ERROR if exc.code == "MODEL_ERROR" else exc.code,
            ),
            now=deps.clock.now(),
            evidence_ref=f"core-error/{run_id}",
        )
        state = _persist(state, deps, CheckpointNode.FINAL)
        if cost_sink is not None:
            cost_sink(state)
        try:
            send(None, state, Decision(DecisionKind.FAILED), AgentEventKind.ERROR,
                 cast(JsonObject, {"terminal": state.snapshot()["terminal"]}))
        except Exception as exc:  # noqa: BLE001 - 事件为旁路，失败不影响确定性终态
            print(f"[run] error event emit failed: {exc}")
        return state
    finally:
        # 11. 释放租约（异常路径同样释放，防止租约泄漏）+ 复位 span 采集上下文
        run_trace_context.reset(trace_token)
        if lease is not None:
            lease.release()
            if deps.lease_provider is not None:
                deps.lease_provider.release(run_id, deps.owner)
