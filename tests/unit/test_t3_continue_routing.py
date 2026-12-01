"""T3 续做路由测试（ADR-028 目标2/3/4）。

覆盖：任务书 store 端口、channel 任务行定位（含 CANCELLED/FAILED）、
select_task 澄清、失败原因双通道、续做频控、ReasonCode 文案映射。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, cast

from services.deterministic.channel import run_deterministic
from services.orchestrator.tasks.brief_store import TaskBriefData, TaskBriefStorePort
from services.orchestrator.tasks.ports import TaskStorePort


class _FakeTaskLocator:
    """任务行定位替身（TaskStorePort.list_by_session 窄口）。"""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def list_by_session(self, session_id: str) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeBriefReader:
    """任务书读取替身。"""

    def __init__(self, briefs: dict[str, TaskBriefData]) -> None:
        self._briefs = briefs
        self.continuation_counts: dict[str, int] = {}

    def latest_for_task(self, task_id: str) -> TaskBriefData | None:
        return self._briefs.get(task_id)

    def count_continuations(self, task_id: str) -> int:
        return self.continuation_counts.get(task_id, 0)


def _task_row(
    task_id: str, state: str, description: str,
    *, reason_code: str | None = None, created: datetime | None = None,
    bundle_ref: str | None = None,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "state": state,
        "description": description,
        "reason_code": reason_code,
        "current_bundle_ref": bundle_ref,
        "created_at": created or datetime(2026, 11, 30, 12, 0, 0),
    }


def _brief(task_id: str, description: str, slots: dict | None = None) -> TaskBriefData:
    return TaskBriefData(
        brief_id=f"brf_{task_id}",
        task_id=task_id,
        session_id="s1",
        kind="initial",
        task_type="create",
        parent_brief_id=None,
        source_description=description,
        payload={"slots": slots or {"grid": "2x2"}, "description": description},
        created_at=datetime(2026, 11, 30, 12, 0, 0),
    )


def _run_continue(description: str, *, locator: Any, reader: Any) -> dict[str, Any]:
    # cast 仅收口静态类型：运行时仍是同一 ChannelResult，断言与行为完全不变。
    return cast(dict[str, Any], run_deterministic(
        description,
        user_id="u1",
        session_id="s1",
        task_locator=locator,
        brief_reader=reader,
    ))


def test_continue_locates_cancelled_task_and_reads_brief() -> None:
    """取消任务可续做（验收 E2E 第 1 条的路由半段）：定位任务行+读任务书。"""
    locator = _FakeTaskLocator([_task_row("t-old", "CANCELLED", "做一个 2x2 时钟")])
    reader = _FakeBriefReader({"t-old": _brief("t-old", "做一个 2x2 时钟")})
    result = _run_continue("继续做刚才那个任务", locator=locator, reader=reader)

    assert result["branch"] == "prepared"
    ctx = result["interp_context"]
    assert ctx is not None
    assert ctx["task_type"] == "continue"
    assert ctx["target"]["task_id"] == "t-old"
    assert ctx["target"]["brief"]["source_description"] == "做一个 2x2 时钟"


def test_continue_multi_candidates_emits_select_task_clarification() -> None:
    """多候选：select_task 澄清，choices=任务列表（状态+描述+失败摘要）。"""
    base = datetime(2026, 11, 30, 12, 0, 0)
    locator = _FakeTaskLocator([
        _task_row("t-1", "DONE", "做一个 2x2 时钟", created=base),
        _task_row(
            "t-2", "FAILED", "做一个 3x3 天气卡片",
            reason_code="MODEL_ERROR", created=base + timedelta(hours=1),
        ),
    ])
    reader = _FakeBriefReader({})
    result = _run_continue("继续做刚才那个任务", locator=locator, reader=reader)

    assert result["branch"] == "clarification"
    assert result["question_kind"] == "select_task"
    choices = result["target_choices"]
    assert choices is not None and len(choices) == 2
    states = {c["task_id"]: c["state"] for c in choices}
    assert states == {"t-1": "DONE", "t-2": "FAILED"}
    failed = next(c for c in choices if c["task_id"] == "t-2")
    assert failed["failure_summary"] == "MODEL_ERROR"


def test_continue_failed_task_surfaces_failure_summary() -> None:
    """失败原因双通道之 LLM 通道：ctx.target.failure_summary 带结构化原因。"""
    locator = _FakeTaskLocator([
        _task_row("t-f", "FAILED", "做一个日历", reason_code="SANDBOX_TEST_FAILED"),
    ])
    reader = _FakeBriefReader({"t-f": _brief("t-f", "做一个日历")})
    result = _run_continue("继续做刚才那个任务", locator=locator, reader=reader)

    ctx = result["interp_context"]
    assert ctx["target"]["failure_summary"] == "SANDBOX_TEST_FAILED"
    assert ctx["target"]["failure_text"]  # 人类可读文案非空


def test_continue_frequency_limit_clarifies() -> None:
    """续做频控（ADR-028 决策7）：同任务续做达上限触发澄清不再重跑。"""
    locator = _FakeTaskLocator([_task_row("t-x", "FAILED", "做一个日历")])
    reader = _FakeBriefReader({"t-x": _brief("t-x", "做一个日历")})
    reader.continuation_counts["t-x"] = 5  # 已达上限
    result = _run_continue("继续做刚才那个任务", locator=locator, reader=reader)

    assert result["branch"] == "clarification"
    assert result["question_kind"] == "continue_limit"


def test_continue_no_task_rows_falls_back_to_target_clarification() -> None:
    """无任务行（且无 bundle）→ 既有 target 反问语义不变。"""
    locator = _FakeTaskLocator([])
    reader = _FakeBriefReader({})
    result = _run_continue("继续做刚才那个任务", locator=locator, reader=reader)

    assert result["branch"] == "clarification"
    assert result["question_kind"] == "continue_target"  # ADR-032：跨会话/无候选 → continue_target


def test_failure_reason_text_mapping() -> None:
    """ReasonCode→人类可读文案映射（确定性模板，不调模型）。"""
    from services.guardrails.constants import failure_reason_text

    assert failure_reason_text("SANDBOX_TEST_FAILED") != ""
    assert failure_reason_text("MODEL_ERROR") != ""
    assert failure_reason_text("UNKNOWN_CODE_XYZ") != ""  # 兜底文案
    assert failure_reason_text("USER_CANCELLED") == "您主动取消了该任务"


def test_task_brief_data_is_append_only_shape() -> None:
    """TaskBriefData 形状锁定（brief_id 幂等派生 f"brf_{task_id}"）。"""
    b = _brief("t-9", "做一个时钟")
    assert b.brief_id == "brf_t-9"
    assert b.kind == "initial"


def test_dispatcher_ensure_task_row_direct_path() -> None:
    """ADR-028 目标1：直路（无 task_id）补 generation_task 行 + initial 任务书。"""
    from services.orchestrator.dispatcher import Dispatcher
    from services.orchestrator.tasks.brief_store import (
        brief_id_for_task,
    )
    from services.orchestrator.tasks.pg_stores import GenerationTaskData

    created: list[GenerationTaskData] = []
    briefs: list[TaskBriefData] = []

    class _Store:
        def create_many(self, rows):
            created.extend(rows)

    class _Briefs:
        def has_for_task(self, task_id):
            return False

        def append(self, brief):
            briefs.append(brief)

    d = Dispatcher.__new__(Dispatcher)
    # cast 仅静态满足 TaskStorePort，运行时仍是同一个测试替身。
    d._task_store = cast(TaskStorePort, _Store())
    # cast 仅静态满足 TaskBriefStorePort，运行时仍是同一个测试替身。
    d._brief_store = cast(TaskBriefStorePort, _Briefs())
    task: dict[str, Any] = {"description": "做一个 2x2 时钟"}
    d._ensure_task_row(
        task, "s1", "run-abc",
        {"task_type": "generate", "description": "做一个 2x2 时钟"},
    )

    assert len(created) == 1
    assert created[0].id == "tsk-run-abc"
    assert task["task_id"] == "tsk-run-abc"
    assert len(briefs) == 1
    assert briefs[0].brief_id == brief_id_for_task("tsk-run-abc")
    assert briefs[0].kind == "initial"


def test_dispatcher_ensure_task_row_idempotent_on_existing_brief() -> None:
    """已有任务书（fanout 重投）不重复 append（幂等）。"""
    from services.orchestrator.dispatcher import Dispatcher

    appended: list = []

    class _Store:
        def create_many(self, rows):  # pragma: no cover - 不触发
            raise AssertionError("已有 task_id 不应建行")

    class _Briefs:
        def has_for_task(self, task_id):
            return True

        def append(self, brief):
            appended.append(brief)

    d = Dispatcher.__new__(Dispatcher)
    # cast 仅静态满足 TaskStorePort，运行时仍是同一个测试替身。
    d._task_store = cast(TaskStorePort, _Store())
    # cast 仅静态满足 TaskBriefStorePort，运行时仍是同一个测试替身。
    d._brief_store = cast(TaskBriefStorePort, _Briefs())
    task: dict[str, Any] = {"description": "做一个时钟", "task_id": "t-1"}
    d._ensure_task_row(task, "s1", "run-1", {"task_type": "create"})
    assert appended == []


# ---------- validate_chain 语义门放行裸继续描述（ADR-032 Open⑤ 收口）----------

def test_bare_continue_description_passes_semantic_gate() -> None:
    """裸"继续做"描述在 validate_chain 不被 INPUT_INVALID 前置拦截。

    修复前：is_modify_intent 不覆盖继续族 → grid_optional=False →
    step2 描述充分性（_has_required_slots False）拒之门外，请求到不了
    通道的 select_task 澄清。修复后 grid_optional 覆盖继续族。
    """
    from packages.contracts.enums import ReasonCode
    from services.orchestrator.validate_chain import validate_chain
    from tests.support import (
        InMemoryAuditStore,
        InMemoryGuardHitStore,
        IntentRouteLogStore,
    )

    result = validate_chain(
        "s1", "run-1", "继续做刚才那个任务", None, [],
        "WIDGET_GENERATION", 100.0,
        hit_store=InMemoryGuardHitStore(),
        route_log=IntentRouteLogStore(),
        audit_store=InMemoryAuditStore(),
    )
    assert result.reason_code is not ReasonCode.INPUT_INVALID, (
        f"裸继续描述被语义门前置拦截：{result.reason_code}"
    )
