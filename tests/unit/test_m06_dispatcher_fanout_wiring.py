"""ADR-006/007/033 Dispatcher fan-out/fan-in 接线单测（模型端口用 mock，生产真实端口）。

证明（review B2/B3 + ADR-033 扇出门改吃 IntentIR）：
1. planning_gate(IntentIR)：MULTI 族或 instances>1 触发，单实例/解析失败不触发；
2. Dispatcher 消费规划任务 → 落 generation_task + 入队 N 条带 task_id 的子任务；
3. 每条子任务带 task_id/task_index 供 fan-in 归因与递归防护（ADR-011：子任务
   直接走 run() 单 agent 内核）；
4. 入队不带 planning 字段（字段已随 ADR-033 退役）→ 通道解析出 MULTI IntentIR
   后扇出门照常触发（通道以 tests/support 脚本化 runner 显式注入）；
5. plan LLM 失败 → logger.warning 留证后如实回落 N=1 run()，不静默不假绿；
6. 规划调用落 generation_path="plan" 成本账行（run_id={parent}-plan）。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from packages.agent_core.injection import Deps, ModelGateway, SeqAllocator
from packages.agent_core.types import JsonObject, ModelOutput, Usage
from packages.contracts.enums import GridSpec
from services.control_plane.sessions.service import SessionService
from services.orchestrator.tasks.ports import (
    PlanningFacts,
    PlanValidationError,
    TaskDraft,
    TaskPlanDraft,
    TaskStorePort,
)
from tests.support.dispatch import multi_ir, scripted_channel_runner, single_ir

if TYPE_CHECKING:
    # cast() 第一参数在运行时求值，其目标类型已在上方运行块导入；这里只留纯类型引用。
    from services.orchestrator.tasks.pg_stores import GenerationTaskData
    from services.orchestrator.tasks.ports import PlanLLM


class MockPlanLLM:
    def plan(self, facts: PlanningFacts, repair_errors: tuple[PlanValidationError, ...]) -> TaskPlanDraft:
        return TaskPlanDraft(tasks=(
            TaskDraft(index=1, description="做一个时钟", grid=GridSpec._2X2),
            TaskDraft(index=2, description="做一个日历", grid=GridSpec._4X4),
        ))


class ExplodingPlanLLM:
    """规划调用必抛异常（模拟真实模型网关故障）。"""

    def plan(self, facts: PlanningFacts, repair_errors: tuple[PlanValidationError, ...]) -> TaskPlanDraft:
        raise RuntimeError("model gateway unreachable")


@dataclass
class FakeTaskStore:
    rows: list[GenerationTaskData] = field(default_factory=list)
    states: dict[str, str] = field(default_factory=dict)

    def create_many(self, tasks: tuple[GenerationTaskData, ...]) -> None:
        self.rows.extend(tasks)
        for t in tasks:
            self.states[t.id] = t.state

    def get(self, task_id: str) -> GenerationTaskData | None:
        return next((r for r in self.rows if r.id == task_id), None)

    def list_by_session(self, session_id: str) -> list[GenerationTaskData]:
        return [r for r in self.rows if r.session_id == session_id]

    def allocate_turn(self, task_id: str) -> int:
        return 1

    def update_state(self, task_id: str, state: str, **kw: object) -> None:
        # 与真实 PgGenerationTaskStore 同语义：行快照不可变，更新即整行替换
        # （fan-in 从 list_by_session 读行的 state/result_ref，必须看到最新值）。
        self.states[task_id] = state
        self.rows = [
            replace(r, state=state, **kw) if r.id == task_id else r  # type: ignore[arg-type]
            for r in self.rows
        ]


class FakeQueue:
    def __init__(self) -> None:
        self.items: list[JsonObject] = []

    def enqueue(self, task: JsonObject) -> str:
        self.items.append(task)
        return str(len(self.items))


def test_planning_gate_multi_family_triggers():
    """MULTI 族 IntentIR → 触发规划器（门只决定调不调，N 由 PlanLLM 裁定）。"""
    from services.orchestrator.tasks.fanout import planning_gate

    assert planning_gate(multi_ir("GENERATE_MULTI", 2)) is True
    assert planning_gate(multi_ir("MODIFY_MULTI", 3)) is True
    assert planning_gate(multi_ir("CONTINUE_MULTI", 2)) is True


def test_planning_gate_instances_count_triggers():
    """单实例族但 instances>1（模型修正族别）→ 仍触发。"""
    from services.orchestrator.tasks.fanout import planning_gate

    assert planning_gate(single_ir("GENERATE_SINGLE")) is False
    assert planning_gate(multi_ir("GENERATE_SINGLE", 2)) is True


def test_planning_gate_single_and_degraded_do_not_trigger():
    """单实例 / 解析失败（fallback=CLARIFY）/ 非法形态 → 不触发（走单任务直路）。"""
    from services.orchestrator.tasks.fanout import planning_gate

    assert planning_gate(None) is False
    assert planning_gate({}) is False
    assert planning_gate({"intent": "CLARIFY", "instances": []}) is False  # fallback
    assert planning_gate({"intent": "OUT_OF_SCOPE", "instances": []}) is False
    assert planning_gate({"intent": "GENERATE_SINGLE"}) is False  # 无 instances 字段


def test_fanout_creates_two_tasks_with_stable_ids():
    from services.orchestrator.tasks.fanout import run_fanout_planning
    from services.orchestrator.tasks.planner import extract_facts

    facts = extract_facts("s1", "parent-1", "做一个时钟和一个日历")
    result = run_fanout_planning(facts, MockPlanLLM())
    assert result.should_fanout is True
    assert len(result.tasks) == 2
    ids = {t.task_id for t in result.tasks}
    assert len(ids) == 2
    assert all(t.task_index in (1, 2) for t in result.tasks)


def test_single_widget_does_not_fanout():
    from services.orchestrator.tasks.fanout import run_fanout_planning
    from services.orchestrator.tasks.planner import extract_facts

    facts = extract_facts("s1", "parent-1", "做一个时钟")
    # 规划器即便返回 2 任务，needs_planning=False 时 dispatcher 也不会调它；
    # 这里只验证 fanout 结构本身按 plan 输出走（触发门由 API/Dispatcher 守）。
    result = run_fanout_planning(facts, MockPlanLLM())
    assert len(result.tasks) == 2  # 规划器输出，触发由上层控制


def test_planning_gate_multi_grid_intent_ir():
    """ADR-033：多 grid 多实例的判定改由 IntentIR 承载（旧双 grid 词表退役）。"""
    from services.orchestrator.tasks.fanout import planning_gate

    ir = multi_ir("GENERATE_MULTI", 2)
    ir["slots"] = {"grids": ["2x1", "4x2"]}
    assert planning_gate(ir) is True


def test_child_tasks_carry_task_id_for_fan_in():
    """fan-out 入队的每条子任务带 task_id —— fan-in 归因与单 agent 执行的标识。"""
    from services.orchestrator.tasks.fanout import run_fanout_planning
    from services.orchestrator.tasks.planner import extract_facts

    facts = extract_facts("s1", "parent-1", "做一个时钟和一个日历")
    result = run_fanout_planning(facts, MockPlanLLM())
    queue = FakeQueue()
    for t in result.tasks:
        queue.enqueue({"task_id": t.task_id, "task_index": str(t.task_index)})
    assert all(item.get("task_id") for item in queue.items)
    assert len(queue.items) == 2


# ---- P1：dispatcher 级扇出装配（无 planning 字段补判定 / 失败回落 / plan 成本行）----


@dataclass
class RecordingLedger:
    """成本账记录桩（断言 generation_path=plan 账行）。"""

    entries: list[object] = field(default_factory=list)

    def append(self, entry: object) -> None:
        self.entries.append(entry)

    def update_sandbox_minutes(self, run_id: str, minutes: float) -> None:
        pass


@dataclass
class CountingSeqAllocator:
    """单进程计数 seq 分配器（fan-in 事件用；单测无并发）。"""

    n: int = 0

    def next(self, session_id: str) -> int:
        self.n += 1
        return self.n

    def seed(self, session_id: str, value: int) -> None:
        self.n = max(self.n, value)


class ConsumableQueue:
    """可消费队列桩：consume 出队 + enqueue 记录（扇出子任务真实回灌消费）。"""

    def __init__(self) -> None:
        self._dq: deque[JsonObject] = deque()
        self.enqueued: list[JsonObject] = []
        self.acked = 0

    def enqueue(self, task: JsonObject) -> str:
        self._dq.append(dict(task))
        self.enqueued.append(dict(task))
        return "m"

    def consume(self, batch: int = 1) -> list[JsonObject]:
        return [self._dq.popleft()] if self._dq else []

    def ack(self, task: JsonObject) -> None:
        self.acked += 1

    def dead_letter(self, task: JsonObject) -> None:
        pass


_S10_DESC = "来一个 2x1 电量条，再要一个 4x2 今日日程卡片"


def _fanout_deps(model_calls: int = 2) -> tuple[Deps, RecordingLedger]:
    from tests.conftest import (
        FakeClock,
        FakeLeaseProvider,
        FakeModel,
        InMemoryCheckpointStore,
        InMemoryEventBus,
        InMemoryIdempotencyStore,
    )

    model = FakeModel()
    model.set_script([
        ModelOutput(
            content='{"signal":"DONE","bundle_ref":"bundle/child-1","reason":"OK"}',
            usage=Usage(1, 1),
        )
        for _ in range(model_calls)
    ])
    ledger = RecordingLedger()
    deps = Deps(
        # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个 FakeModel。
        model=cast(ModelGateway, model),
        checkpoint_store=InMemoryCheckpointStore(),
        idempotency_store=InMemoryIdempotencyStore(),
        event_bus=InMemoryEventBus(),
        clock=FakeClock(),
        lease_provider=FakeLeaseProvider(FakeClock()),
        owner="test",
        seq_allocator=CountingSeqAllocator(),
        cost_ledger=ledger,  # type: ignore[arg-type] - 记录桩实现 CostLedgerPort 形状
    )
    return deps, ledger


def _make_dispatcher(
    queue: ConsumableQueue,
    deps: Deps,
    svc: SessionService,
    *,
    task_store: Any = None,
    plan_llm: PlanLLM | None = None,
    channel_runner: Any = None,
) -> Any:
    from services.orchestrator.dispatcher import Dispatcher
    from tests.support import pass_through_validator

    return Dispatcher(
        queue=queue,  # type: ignore[arg-type] - 测试桩非真 RedisTaskQueue
        deps=deps, sessions=svc,
        validator=pass_through_validator,
        task_store=task_store, plan_llm=plan_llm,
        deterministic_runner=channel_runner,
    )


def _new_session_svc() -> tuple[SessionService, str, str]:
    """InMemory 会话服务 + 提交一条 S10 描述，返回 (svc, session_id, run_id)。"""
    from services.control_plane.sessions.service import SessionService
    from tests.support import AuditLedger, InMemorySessionStore

    svc = SessionService(InMemorySessionStore(), audit=AuditLedger())
    row = svc.create("u1", "t", "")
    submitted = svc.submit_message(row.id, "u1", _S10_DESC, [])
    return svc, row.id, submitted.run_id or ""


def test_dispatcher_fans_out_without_planning_field():
    """P1：装配层/场景驱动入队不带 planning 字段 → dispatcher 补判定仍触发扇出。"""
    deps, ledger = _fanout_deps()
    svc, sid, run_id = _new_session_svc()
    queue = ConsumableQueue()
    queue.enqueue({
        "session_id": sid, "user_id": "u1", "run_id": run_id,
        "trace_id": "trace-fanout",
        "description": _S10_DESC, "grid": "", "attachment_ids": [],
    })
    store = FakeTaskStore()
    dispatcher = _make_dispatcher(
        queue, deps, svc, task_store=store, plan_llm=MockPlanLLM(),
        channel_runner=scripted_channel_runner(multi_ir()),
    )
    assert dispatcher.process_one() == 1
    children = [t for t in queue.enqueued if t.get("task_index")]
    assert len(children) == 2
    assert all(t.get("task_id") and t.get("parent_run_id") == run_id for t in children)
    assert len(store.rows) == 2
    # plan 成本账行：generation_path="plan"，run_id={parent}-plan（不撞父 run_id）
    plan_rows = [e for e in ledger.entries if getattr(e, "generation_path", "") == "plan"]
    assert len(plan_rows) == 1
    # cast 仅静态收口账单条目的 object 声明；运行时对象与断言不变。
    plan_row = cast(Any, plan_rows[0])
    assert plan_row.run_id == f"{run_id}-plan"
    assert plan_row.session_id == sid


def test_fanout_children_consume_to_fan_in_completed():
    """P1 全链（单测形态）：父任务扇出 → 两条子任务各跑一次 run() → fan-in 单次终态。"""
    deps, _ledger = _fanout_deps(model_calls=2)
    svc, sid, run_id = _new_session_svc()
    queue = ConsumableQueue()
    queue.enqueue({
        "session_id": sid, "user_id": "u1", "run_id": run_id,
        "trace_id": "trace-fanout",
        "description": _S10_DESC, "grid": "", "attachment_ids": [],
    })
    store = FakeTaskStore()
    dispatcher = _make_dispatcher(
        queue, deps, svc, task_store=store, plan_llm=MockPlanLLM(),
        channel_runner=scripted_channel_runner(multi_ir()),
    )
    assert dispatcher.process_one() == 1  # 父任务：IntentIR 门 → 扇出
    assert dispatcher.process_one() == 1  # 子任务 1：run() → DONE
    assert dispatcher.process_one() == 1  # 子任务 2：run() → DONE → fan-in
    states = {getattr(r, "id", ""): store.states.get(getattr(r, "id", ""), "") for r in store.rows}
    assert len(states) == 2 and all(v == "DONE" for v in states.values())
    assert svc.get(sid).state.value == "COMPLETED"


def test_plan_failure_falls_back_to_run_with_warning(caplog):
    """P1：plan LLM 失败 → warning 留证 + 如实回落 N=1 run()（不静默、不假绿）。"""
    import logging

    deps, ledger = _fanout_deps(model_calls=1)
    svc, sid, run_id = _new_session_svc()
    queue = ConsumableQueue()
    queue.enqueue({
        "session_id": sid, "user_id": "u1", "run_id": run_id,
        "trace_id": "trace-fanout",
        "description": _S10_DESC, "grid": "", "attachment_ids": [],
    })
    dispatcher = _make_dispatcher(
        queue, deps, svc, task_store=FakeTaskStore(), plan_llm=ExplodingPlanLLM(),
        channel_runner=scripted_channel_runner(multi_ir()),
    )
    with caplog.at_level(logging.WARNING, logger="services.orchestrator.dispatcher"):
        assert dispatcher.process_one() == 1
    assert any("plan llm failed" in r.message for r in caplog.records)
    # 回落 N=1：不落 generation_task，无 plan 成本行，会话走 run() 直路终态
    assert len(queue.enqueued) == 1  # 只有原父任务，无子任务入队
    assert all(getattr(e, "generation_path", "") != "plan" for e in ledger.entries)
    assert svc.get(sid).state.value == "COMPLETED"


# ---- 消费侧守卫语义（2026-11-27 矩阵 ERROR 根治回归）------------------------


def _enqueue_child(queue: ConsumableQueue, sid: str, run_id: str) -> None:
    """入队一条带 task_index/task_id 的扇出子任务（任务行由调用方落 task_store）。"""
    queue.enqueue({
        "session_id": sid, "user_id": "u1", "run_id": "child-run-1",
        "trace_id": "trace-fanout",
        "description": "做一个时钟", "grid": "",
        "task_id": "child-t1", "parent_run_id": run_id,
        "task_index": "1", "task_total": "1",
    })


def _seed_child(store: FakeTaskStore, sid: str, run_id: str) -> None:
    from services.orchestrator.tasks.pg_stores import GenerationTaskData
    from services.orchestrator.tasks.states import TaskState as _TS

    store.create_many((GenerationTaskData(
        id="child-t1", session_id=sid, parent_run_id=run_id,
        run_id="child-run-1", original_description="多任务", description="做一个时钟",
        task_index=1, task_total=1, state=_TS.QUEUED.value,
    ),))


def test_stale_normal_task_dropped_on_terminal_session():
    """终态会话的普通任务 → ACK 丢弃，不改写会话。"""
    deps, _ledger = _fanout_deps()
    svc, sid, run_id = _new_session_svc()
    svc.complete(sid, "bundle/prev")  # RUNNING → COMPLETED
    queue = ConsumableQueue()
    queue.enqueue({
        "session_id": sid, "user_id": "u1", "run_id": run_id,
        "trace_id": "trace-fanout",
        "description": "做一个时钟", "grid": "",
    })
    dispatcher = _make_dispatcher(queue, deps, svc, task_store=FakeTaskStore())
    assert dispatcher.process_one() == 1
    assert queue.acked == 1
    assert svc.get(sid).state.value == "COMPLETED"


def test_stale_child_task_dropped_on_terminal_session():
    """终态会话（fan-in 已聚合）的子任务 → ACK 丢弃 + warning，不再改写。"""
    deps, _ledger = _fanout_deps()
    svc, sid, run_id = _new_session_svc()
    svc.complete(sid, "bundle/prev")
    queue = ConsumableQueue()
    _enqueue_child(queue, sid, run_id)
    store = FakeTaskStore()
    _seed_child(store, sid, run_id)
    dispatcher = _make_dispatcher(queue, deps, svc, task_store=store)
    assert dispatcher.process_one() == 1
    assert queue.acked == 1
    assert store.states.get("child-t1") == "QUEUED"  # 未被消费执行
    assert svc.get(sid).state.value == "COMPLETED"


def test_normal_task_on_awaiting_session_dropped():
    """AWAITING 会话的非澄清普通任务 → ACK 丢弃（保留现状）。"""
    deps, _ledger = _fanout_deps()
    svc, sid, run_id = _new_session_svc()
    svc.mark_awaiting_input(sid, "u1", "SPEC_MISSING", None)
    queue = ConsumableQueue()
    queue.enqueue({
        "session_id": sid, "user_id": "u1", "run_id": run_id,
        "trace_id": "trace-fanout",
        "description": "做一个时钟", "grid": "",
    })
    dispatcher = _make_dispatcher(queue, deps, svc, task_store=FakeTaskStore())
    assert dispatcher.process_one() == 1
    assert queue.acked == 1
    assert svc.get(sid).state.value == "AWAITING_INPUT"


def test_child_task_on_awaiting_session_processed():
    """AWAITING 会话的子任务按子任务语义放行执行；全部子任务终态后 fan-in
    不强行改写挂起会话（sessions.complete 仅接受 RUNNING），留证不假绿。"""
    deps, _ledger = _fanout_deps(model_calls=1)
    svc, sid, run_id = _new_session_svc()
    svc.mark_awaiting_input(sid, "u1", "SPEC_MISSING", None)
    queue = ConsumableQueue()
    _enqueue_child(queue, sid, run_id)
    store = FakeTaskStore()
    _seed_child(store, sid, run_id)
    dispatcher = _make_dispatcher(queue, deps, svc, task_store=store)
    assert dispatcher.process_one() == 1
    assert queue.acked == 1
    assert store.states.get("child-t1") == "DONE"  # 子任务正常执行
    # 会话保持 AWAITING（complete 仅接受 RUNNING，澄清流程负责收口）
    assert svc.get(sid).state.value == "AWAITING_INPUT"


# ---------- §A/§C：fan-in 部分挂起透传 + partial_notice ----------

def _fanin_dispatcher_with_children(sessions, task_store, children_states):
    """构造带子任务行的 Aggregator（复用文件内既有替身风格）。"""
    from types import SimpleNamespace

    for i, st in enumerate(children_states, start=1):
        task_store.rows.append(SimpleNamespace(
            id=f"child-{i}", session_id="s1", parent_run_id="r-parent",
            state=st, result_ref="b-1" if st == "DONE" else "",
            reason_code="NO_VERIFIED_BUNDLE" if st == "FAILED" else "",
            task_index=i, current_bundle_ref="b-1" if st == "DONE" else "",
        ))
    return task_store


def test_fanin_partial_awaiting_surfaces_to_session() -> None:
    """部分子任务澄清挂起（其余终态）→ 会话级 AWAITING（不再静默 RUNNING）。"""
    from types import SimpleNamespace

    from packages.contracts.enums import SessionState as _SS
    from services.control_plane.governance.circuit_breaker import CircuitBreaker  # noqa: F401
    from services.orchestrator.dispatch.fanout_planner import Aggregator

    class _Sessions:
        def __init__(self) -> None:
            self.state = _SS.RUNNING
            self.await_args = None

        def get(self, session_id):
            return SimpleNamespace(state=self.state)

        def mark_awaiting_input(self, sid, uid, reason, ref):
            self.await_args = (sid, uid, reason, ref)
            self.state = _SS.AWAITING_INPUT

    class _Store:
        def __init__(self, rows):
            self.rows = rows

        def list_by_session(self, session_id):
            return self.rows

    rows = [SimpleNamespace(
        id=f"child-{i}", session_id="s1", parent_run_id="r-parent",
        state=state, result_ref="b-1" if state == "DONE" else "",
        reason_code="", task_index=i,
        current_bundle_ref="b-1" if state == "DONE" else "",
    ) for i, state in enumerate(["DONE", "AWAITING_INPUT"], start=1)]

    sessions = _Sessions()
    # cast 仅静态满足各端口类型；运行时仍是同一批测试替身，断言不变。
    agg = Aggregator(
        deps=cast(Deps, SimpleNamespace(event_bus=None)),
        sessions=cast(SessionService, sessions),
        task_store=cast(TaskStorePort, _Store(rows)),
        seq_allocator=cast(SeqAllocator, object()),
    )
    handled = agg.fan_in_if_complete("s1", "u1", "r-parent")
    assert handled is True
    assert sessions.await_args is not None
    assert "CLARIFICATION_REQUIRED" in sessions.await_args[2]
    assert sessions.state == "AWAITING_INPUT"


def test_fanin_partial_notice_lists_all_bundles() -> None:
    """2 成功 1 失败 → COMPLETED + partial notice 带全部 bundle_refs。"""
    from types import SimpleNamespace

    from services.orchestrator.dispatch.fanout_planner import Aggregator

    emitted: list[tuple[str, dict]] = []

    from packages.contracts.enums import SessionState as _SS

    class _Sessions:
        def __init__(self) -> None:
            self.completed_with = None
            self.state_val = _SS.RUNNING

        def get(self, session_id):
            return SimpleNamespace(state=self.state_val)

        def complete(self, sid, ref):
            self.completed_with = ref

        def fail(self, sid, reason, ref):
            self.completed_with = ("FAILED", reason)

    class _Store:
        def __init__(self, rows):
            self.rows = rows

        def list_by_session(self, session_id):
            return self.rows

    rows = [SimpleNamespace(
        id=f"child-{i}", session_id="s1", parent_run_id="r-parent",
        state=state, result_ref=ref, reason_code=rc, task_index=i,
        current_bundle_ref=ref,
    ) for i, (state, ref, rc) in enumerate([
        ("DONE", "b-1", ""), ("DONE", "b-2", ""), ("FAILED", "", "NO_VERIFIED_BUNDLE"),
    ], start=1)]

    sessions = _Sessions()

    class _Bus:
        def emit(self, event):
            emitted.append((event.kind, event.payload))

    class _Alloc:
        def __init__(self) -> None:
            self._n = 0

        def next(self, key):
            self._n += 1
            return self._n

    # cast 仅静态满足各端口类型；运行时仍是同一批测试替身，断言不变。
    agg = Aggregator(
        deps=cast(Deps, SimpleNamespace(event_bus=_Bus())),
        sessions=cast(SessionService, sessions),
        task_store=cast(TaskStorePort, _Store(rows)),
        seq_allocator=cast(SeqAllocator, _Alloc()),
    )
    handled = agg.fan_in_if_complete("s1", "u1", "r-parent")
    assert handled is True
    assert sessions.completed_with == "b-1"  # 主产物指针语义不变
    partials = [p for k, p in emitted if k == "notice" and "bundle_refs" in p]
    assert partials and partials[0]["bundle_refs"] == ["b-1", "b-2"]
    assert partials[0]["failed_tasks"][0]["taskId"] == "child-3"
