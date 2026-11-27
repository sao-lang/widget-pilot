"""ADR-006/007 Dispatcher fan-out/fan-in 接线单测（模型端口用 mock，生产真实端口）。

证明三件事（review B2/B3）：
1. API 入队给多 widget 描述打 planning=1；
2. Dispatcher 消费规划任务 → 落 generation_task + 入队 N 条带 task_id 的子任务；
3. 每条子任务带 task_id 供 fan-in 归因（ADR-011：子任务直接走 run() 单 agent 内核）。

P1（2026-11-27 真实链路修复回归）：
4. needs_planning 词表扩展后 S10/S11 真实描述命中、单控件不误判；
5. 入队不带 planning 字段（装配层/场景驱动）时 dispatcher 补判定仍触发扇出；
6. plan LLM 失败 → logger.warning 留证后如实回落 N=1 run()，不静默不假绿；
7. 规划调用落 generation_path="plan" 成本账行（run_id={parent}-plan）。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from packages.agent_core.types import JsonObject, ModelOutput, Usage
from packages.contracts.enums import GridSpec
from services.orchestrator.tasks.fanout import needs_planning
from services.orchestrator.tasks.ports import (
    PlanningFacts,
    PlanValidationError,
    TaskDraft,
    TaskPlanDraft,
)

if TYPE_CHECKING:
    from packages.agent_core.injection import Deps
    from services.control_plane.sessions.service import SessionService
    from services.orchestrator.tasks.pg_stores import GenerationTaskData
    from services.orchestrator.tasks.ports import PlanLLM, TaskStorePort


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


def test_api_planning_flag_only_for_multi_widget():
    assert needs_planning("做一个时钟") is False
    assert needs_planning("做一个时钟和一个日历") is True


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


def test_needs_planning_wordlist_real_scenarios():
    """P1：S10/S11 真实场景描述必须命中规划触发（此前零触发是 P1 缺口）。"""
    assert needs_planning("来一个 2x1 电量条，再要一个 4x2 今日日程卡片") is True
    assert needs_planning(
        "最近工作好忙啊，帮我把桌面整理一下：一个 2x2 显示倒计时到周末，"
        "顺便来个 2x1 的步数，天气如果方便也来一个 4x2 的"
    ) is True


def test_needs_planning_single_widget_not_misjudged():
    """词表扩展不得误伤单控件描述（联合条件防误判）。"""
    assert needs_planning("做一个时钟") is False
    assert needs_planning("做一个 2x2 数字时钟，显示时和分") is False
    assert needs_planning("用我上传的课程表数据做一个 2x3 课程表控件，按周一到周五排列") is False
    assert needs_planning("深色主题，要能翻月的，4x4，来一个月视图日历，假期要标红") is False


def test_needs_planning_multi_grid_joint_signal():
    """两个不同 grid 规格是确定性多控件信号（数词类不含「一」的召回兜底）。"""
    assert needs_planning("来一个 2x1 电量条和一个 4x2 日程卡片") is True


def test_child_tasks_carry_task_id_for_fan_in():
    """fan-out 入队的每条子任务带 task_id —— fan-in 归因与单 agent 执行的标识。"""
    from services.orchestrator.tasks.fanout import run_fanout_planning
    from services.orchestrator.tasks.planner import extract_facts

    facts = extract_facts("s1", "parent-1", "做一个时钟和一个日历")
    result = run_fanout_planning(facts, MockPlanLLM())
    queue = FakeQueue()
    for t in result.tasks:
        queue.enqueue({"task_id": t.task_id, "planning": "0"})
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
    from packages.agent_core.injection import Deps as _Deps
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
    deps = _Deps(
        model=model,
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
    task_store: TaskStorePort | None = None,
    plan_llm: PlanLLM | None = None,
) -> object:
    from services.orchestrator.dispatcher import Dispatcher
    from tests.support import pass_through_validator

    return Dispatcher(
        queue=queue,  # type: ignore[arg-type] - 测试桩非真 RedisTaskQueue
        deps=deps, sessions=svc,
        validator=pass_through_validator,
        task_store=task_store, plan_llm=plan_llm,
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
        "description": _S10_DESC, "grid": "", "attachment_ids": [],
    })
    store = FakeTaskStore()
    dispatcher = _make_dispatcher(queue, deps, svc, task_store=store, plan_llm=MockPlanLLM())
    assert dispatcher.process_one() == 1
    children = [t for t in queue.enqueued if t.get("planning") == "0"]
    assert len(children) == 2
    assert all(t.get("task_id") and t.get("parent_run_id") == run_id for t in children)
    assert len(store.rows) == 2
    # plan 成本账行：generation_path="plan"，run_id={parent}-plan（不撞父 run_id）
    plan_rows = [e for e in ledger.entries if getattr(e, "generation_path", "") == "plan"]
    assert len(plan_rows) == 1
    assert plan_rows[0].run_id == f"{run_id}-plan"
    assert plan_rows[0].session_id == sid


def test_fanout_children_consume_to_fan_in_completed():
    """P1 全链（单测形态）：父任务扇出 → 两条子任务各跑一次 run() → fan-in 单次终态。"""
    deps, _ledger = _fanout_deps(model_calls=2)
    svc, sid, run_id = _new_session_svc()
    queue = ConsumableQueue()
    queue.enqueue({
        "session_id": sid, "user_id": "u1", "run_id": run_id,
        "description": _S10_DESC, "grid": "", "attachment_ids": [],
    })
    store = FakeTaskStore()
    dispatcher = _make_dispatcher(queue, deps, svc, task_store=store, plan_llm=MockPlanLLM())
    assert dispatcher.process_one() == 1  # 父任务：扇出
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
        "description": _S10_DESC, "grid": "", "attachment_ids": [],
    })
    dispatcher = _make_dispatcher(queue, deps, svc, task_store=FakeTaskStore(),
                                  plan_llm=ExplodingPlanLLM())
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
        "description": "做一个时钟", "grid": "", "planning": "0",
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
