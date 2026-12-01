"""ADR-006/007/033 父任务→解析→规划→N 子任务→fan-in 的 dispatcher 级真 PG 集成测试。

模型端口用 mock（无真实端点），PG/Redis 存储真实；证明 review B1/B2/B3 修复 +
ADR-033 扇出门改吃 IntentIR（解析前移）：通道经真实 deterministic_runner
（本地 SLM 注入 tests/support FakeSlmBackend 显式替身，不依赖 Ollama 在场）、
planning_gate 按 IntentIR 触发、子任务独立 run_id、Coordinator 单次会话终态。
"""
from __future__ import annotations

from typing import cast
from uuid import uuid4

import pytest

from packages.agent_core.types import ModelOutput, Usage
from packages.contracts.enums import GridSpec
from services.guardrails.interpreter.local_slm import LocalSlmInterpreter
from services.orchestrator.deps import build_checkpoint_store
from services.orchestrator.deterministic_runner import build_deterministic_runner
from services.orchestrator.tasks.events import HistorySeqWatermark, RedisSeqAllocator
from tests.support import pass_through_validator
from tests.support.pg import pg_available, pg_connection, pg_execute
from tests.support.slm import FakeSlmBackend, judge_payload

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"
REDIS_URL = "redis://127.0.0.1:6379/0"

pytestmark = pytest.mark.skipif(
    not pg_available(PG_DSN), reason="PG 未就绪（需 docker compose --profile core up -d）"
)

from packages.agent_core.injection import Deps, ModelGateway
from services.control_plane.accounts.pg_stores import PgUserStore
from services.control_plane.accounts.stores import UserRow
from services.control_plane.audit.pg_ledger import PgAuditLedger
from services.control_plane.sessions.pg_history import PgEventHistoryStore
from services.control_plane.sessions.pg_stores import PgSessionStore
from services.control_plane.sessions.service import SessionService
from services.orchestrator.adapters import (
    PgLeaseProvider,
)
from services.orchestrator.cost.pg_ledger import PgCostLedger
from services.orchestrator.dispatcher import (
    TASK_QUEUE_KEY,
    Dispatcher,
    RedisTaskQueue,
)
from services.orchestrator.tasks.pg_stores import PgGenerationTaskStore
from services.orchestrator.tasks.ports import (
    PlanningFacts,
    PlanValidationError,
    TaskDraft,
    TaskPlanDraft,
)
from tests.conftest import (
    FakeClock,
    FakeModel,
    InMemoryEventBus,
    InMemoryIdempotencyStore,
)

_MULTI_PARSE = (
    '{"intent":"GENERATE_MULTI","instances":['
    '{"slots":{"content":"时钟"},"missing_slots":[]},'
    '{"slots":{"content":"日历"},"missing_slots":[]}],'
    '"slots":{},"missing_slots":[]}'
)


def _channel_runner() -> object:
    """真实 deterministic_runner + FakeSlmBackend（脚本化 MULTI 解析 + judge 通过）。

    子任务描述（做一个时钟/日历）走 SIMPLE 关键词路径，不消费 SLM 脚本。
    """
    backend = FakeSlmBackend(
        parse_script=[_MULTI_PARSE],
        judge_script=[judge_payload(1.0, 1.0, 1.0, 0.0)],
    )
    return build_deterministic_runner(
        dsn=PG_DSN, slm=LocalSlmInterpreter(backend=backend),
    )


class TwoTaskPlanLLM:
    def plan(self, facts: PlanningFacts, repair_errors: tuple[PlanValidationError, ...]) -> TaskPlanDraft:
        return TaskPlanDraft(tasks=(
            TaskDraft(index=1, description="做一个时钟", grid=GridSpec._2X2),
            TaskDraft(index=2, description="做一个日历", grid=GridSpec._4X4),
        ))


@pytest.fixture(autouse=True)
def clean_infra() -> None:
    """每例前清空任务相关表（集成测试隔离）。"""
    with pg_connection(PG_DSN) as conn:
        pg_execute(
            conn,
            "TRUNCATE TABLE users, sessions, checkpoint, audit_event, "
            "generation_task, task_turn, cost_ledger CASCADE",
        )


@pytest.fixture
def svc() -> SessionService:
    store = PgSessionStore(PG_DSN)
    PgUserStore(PG_DSN).insert(UserRow(id="fan-u", email="fan@x.com", password_hash="x"))
    return SessionService(store, audit=PgAuditLedger(PG_DSN))


def _deps(event_bus: InMemoryEventBus, ledger: PgCostLedger | None = None,
          done_outputs: int = 1) -> Deps:
    model = FakeModel()
    model.set_script([ModelOutput(
        content='{"signal":"DONE","bundle_ref":"bundle/fan"}', usage=Usage(1, 1)
    ) for _ in range(done_outputs)])
    return Deps(
        model=cast(ModelGateway, model),  # cast 仅静态满足端口，运行时替身不变
        checkpoint_store=build_checkpoint_store(PG_DSN, REDIS_URL),
        idempotency_store=InMemoryIdempotencyStore(),
        event_bus=event_bus,
        clock=FakeClock(),
        lease_provider=PgLeaseProvider(PG_DSN),
        owner="fan-worker",
        seq_allocator=RedisSeqAllocator(
            REDIS_URL,
            watermark=HistorySeqWatermark(PgEventHistoryStore(PG_DSN)),
        ),
        cost_ledger=ledger,
    )


def test_planning_creates_two_tasks_with_distinct_run_ids(svc: SessionService) -> None:
    """B1/B2 + ADR-033：父任务经真实通道解析出 MULTI IntentIR → 扇出门触发
    → 落 2 条 generation_task + 2 个不同 run_id（planning 预打标字段已退役）。"""
    sid = svc.create("fan-u", "t", "4x4").id
    row = svc.submit_message(sid, "fan-u", "做一个时钟和一个日历", [])
    queue = RedisTaskQueue(REDIS_URL, TASK_QUEUE_KEY + ":fan-" + uuid4().hex)
    queue.enqueue({
        "session_id": sid, "user_id": "fan-u", "run_id": row.run_id, "trace_id": "trace-integ",
        "description": "做一个时钟和一个日历", "grid": "",
    })
    store = PgGenerationTaskStore(PG_DSN)
    events = InMemoryEventBus()
    dispatcher = Dispatcher(
        queue=queue, deps=_deps(events), sessions=svc,
        validator=pass_through_validator, task_store=store,
        plan_llm=TwoTaskPlanLLM(), deterministic_runner=_channel_runner(),
    )
    assert dispatcher.process_one() == 1

    tasks = store.list_by_session(sid)
    assert len(tasks) == 2
    run_ids = [t.run_id for t in tasks]
    assert all(run_ids) and len(set(run_ids)) == 2  # 不同 run_id，不撞 UNIQUE


def test_child_task_completion_triggers_fan_in_once(svc: SessionService) -> None:
    """B3：子任务完成不各自写终态；全部终态时 Coordinator 单次裁决。"""
    from services.orchestrator.tasks.pg_stores import GenerationTaskData
    from services.orchestrator.tasks.states import TaskState

    sid = svc.create("fan-u", "t", "4x4").id
    row = svc.submit_message(sid, "fan-u", "做一个时钟和一个日历", [])
    store = PgGenerationTaskStore(PG_DSN)
    store.create_many((
        GenerationTaskData(
            id="fan-t1", session_id=sid, parent_run_id=row.run_id or "",
            run_id="fan-run-1", original_description="多任务", description="时钟",
            task_index=1, task_total=2, state=TaskState.QUEUED.value,
        ),
        GenerationTaskData(
            id="fan-t2", session_id=sid, parent_run_id=row.run_id or "",
            run_id="fan-run-2", original_description="多任务", description="日历",
            task_index=2, task_total=2, state=TaskState.QUEUED.value,
        ),
    ))
    bus = InMemoryEventBus()
    # fan-in 需要 session 处于 RUNNING；先只标一个 DONE，不应裁决
    store.update_state("fan-t1", TaskState.DONE.value, result_ref="bundle/1")
    dispatcher = Dispatcher(
        queue=RedisTaskQueue(REDIS_URL, TASK_QUEUE_KEY + ":fan2"),
        deps=_deps(bus), sessions=svc, validator=pass_through_validator,
        task_store=store,
    )
    assert dispatcher.aggregator.fan_in_if_complete(sid, "fan-u", row.run_id or "") is False
    assert svc.get(sid).state.value == "RUNNING"

    # 第二个也终态 → 裁决 COMPLETED，只写一次
    store.update_state("fan-t2", TaskState.DONE.value, result_ref="bundle/2")
    assert dispatcher.aggregator.fan_in_if_complete(sid, "fan-u", row.run_id or "") is True
    assert svc.get(sid).state.value == "COMPLETED"
    assert svc.get(sid).bundle_ref == "bundle/1"


_S10_DESC = "来一个 2x1 电量条，再要一个 4x2 今日日程卡片"


def test_s10_desc_real_chain_fanout_via_intent_ir(svc: SessionService) -> None:
    """P1+ADR-033 离线复现 S10 真实链路（真 PG/Redis，mock 模型端口）：

    场景驱动入队（与 tests/realmodel/assembly、run_scenarios.py 同形，无 planning
    字段——该字段已退役）→ 真实通道解析出 GENERATE_MULTI IntentIR → planning_gate
    触发 → 扇出 2 子任务（真落 generation_task + 真 Redis 入队）→ 循环消费 →
    Coordinator fan-in 会话 COMPLETED；cost_ledger 落 generation_path="plan"
    账行（真实 PgCostLedger）。
    """
    from services.orchestrator.tasks.states import TaskState as _TaskState

    sid = svc.create("fan-u", "t", "").id
    row = svc.submit_message(sid, "fan-u", _S10_DESC, [])
    queue = RedisTaskQueue(REDIS_URL, TASK_QUEUE_KEY + ":s10-" + uuid4().hex)
    # 关键：不带 planning 字段——正是此前扇出链路在真实驱动下零触发的形态
    queue.enqueue({
        "session_id": sid, "user_id": "fan-u", "run_id": row.run_id or "", "trace_id": "trace-integ",
        "description": _S10_DESC, "grid": "", "attachment_ids": [],
    })
    ledger = PgCostLedger(PG_DSN)
    store = PgGenerationTaskStore(PG_DSN)
    events = InMemoryEventBus()
    dispatcher = Dispatcher(
        queue=queue, deps=_deps(events, ledger, done_outputs=2), sessions=svc,
        validator=pass_through_validator, task_store=store,
        plan_llm=TwoTaskPlanLLM(), deterministic_runner=_channel_runner(),
    )
    assert dispatcher.process_one() == 1  # 父任务：IntentIR 门 → 规划 → 扇出
    tasks = store.list_by_session(sid)
    assert len(tasks) == 2
    assert all(t.state == _TaskState.QUEUED.value for t in tasks)
    assert dispatcher.process_one() == 1  # 子任务 1：run() → DONE
    assert dispatcher.process_one() == 1  # 子任务 2：run() → DONE → fan-in
    tasks = store.list_by_session(sid)
    assert all(t.state == _TaskState.DONE.value and t.result_ref for t in tasks)
    assert svc.get(sid).state.value == "COMPLETED"
    # plan 成本账行（真 PG）：generation_path="plan"，run_id={parent}-plan
    entries = ledger.entries_for_session(sid)
    plan_rows = [e for e in entries if e.generation_path == "plan"]
    assert len(plan_rows) == 1
    assert plan_rows[0].run_id == f"{row.run_id}-plan"
    assert plan_rows[0].session_id == sid
