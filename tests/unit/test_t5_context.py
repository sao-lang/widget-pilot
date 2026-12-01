"""T5 上下文收口测试（ADR-028 目标7）。

覆盖：FactSummary 失败/取消条目、ContextBudget 任务书槽、确定性 compaction
关键事实保留率=1.0、续做新附件走同一附件工具链。
"""

from __future__ import annotations

from typing import Any, cast

from packages.agent_core.context.budget import ContextBudget
from packages.agent_core.types import State, Terminal, TerminalKind
from services.orchestrator.memory.fact_summary import (
    build_fact_summary,
    fact_summary_from_payload,
)


def _state_with_terminal(kind: TerminalKind, reason: str = "") -> State:
    st = State.initial("s1", "r1", "做一个 2x2 时钟", None)
    if kind is TerminalKind.DONE:
        return st.bump(
            terminal=Terminal(kind=TerminalKind.DONE, bundle_ref="b-1",
                              finished_at="2026-11-30T00:00:00Z")
        )
    return st.bump(
        terminal=Terminal(kind=kind, reason_code=reason,
                          evidence_ref="evidence/s1/r1",
                          finished_at="2026-11-30T00:00:00Z")
    )


def test_fact_task_records_failure_status() -> None:
    """失败/取消进记忆层（验收目标 10 ③）：FactTask 带 status+reason_code。"""
    st = _state_with_terminal(TerminalKind.FAILED, "SANDBOX_TEST_FAILED")
    fact = build_fact_summary(
        "s1", st, turn_index=1, last_intent="做一个时钟",
        status="failed", reason_code="SANDBOX_TEST_FAILED", task_id="t-1",
    )
    assert fact.tasks[0].status == "failed"
    assert fact.tasks[0].reason_code == "SANDBOX_TEST_FAILED"
    # 往返 payload 不丢失败信息
    payload_fact = fact_summary_from_payload({
        "session_id": "s1", "turn_index": 1,
        "tasks": [{
            "widget_type": "custom", "grid": "2x2", "palette": None,
            "key_features": [], "last_intent": "做一个时钟", "turn_count": 1,
            "task_id": "t-1", "status": "failed",
            "reason_code": "SANDBOX_TEST_FAILED",
        }],
    })
    assert payload_fact is not None
    assert payload_fact.tasks[0].status == "failed"
    assert payload_fact.tasks[0].reason_code == "SANDBOX_TEST_FAILED"


def test_fact_default_status_done() -> None:
    """缺省 status=done（既有 DONE 事实行为不变）。"""
    st = _state_with_terminal(TerminalKind.DONE)
    fact = build_fact_summary("s1", st, turn_index=1, last_intent="做一个时钟")
    assert fact.tasks[0].status == "done"


def test_write_back_failed_writes_fact() -> None:
    """write_back FAILED 路径也写事实（此前只 DONE 写——失败轮次进记忆层）。"""
    from services.orchestrator.dispatch.write_back import WriteBack

    appended: list = []

    class _Store:
        def latest_payload(self, session_id):
            return None

        def append(self, session_id, turn_index, payload, rendered):
            appended.append((payload, rendered))

    class _Sessions:
        def __init__(self):
            self.run_id = "r1"
            from packages.contracts.enums import SessionState as SS
            self.state = SS.RUNNING

        def get(self, session_id):
            return self

        def fail(self, session_id, reason, evidence):
            pass

    class _Reader:
        def read_fact_summary_with_index(self, store, session_id):
            return 0, ""

    from services.control_plane.sessions.service import SessionService
    from services.orchestrator.memory.ports import FactSummaryStorePort

    # cast 仅静态满足端口类型；运行时仍是同一个测试替身，断言不变。
    wb = WriteBack(
        deps=None,
        sessions=cast(SessionService, _Sessions()),
        fact_summary_store=cast(FactSummaryStorePort, _Store()),
        task_store=None, task_turn_store=None,
        llm_artifact_sink=None, artifact_verifier=None,
    )
    wb.write_back("s1", "u1", _state_with_terminal(TerminalKind.FAILED, "MODEL_ERROR"))

    assert appended, "FAILED 路径必须写失败事实条目"
    payload, _ = appended[0]
    task_entry = payload["tasks"][0]
    assert task_entry["status"] == "failed"
    assert task_entry["reason_code"] == "MODEL_ERROR"


def test_budget_has_brief_slot() -> None:
    """任务书槽（ADR-028 决策8）：brief 槽有配额，比例和=1.0 锁定不破坏。"""
    budget = ContextBudget(total_tokens=100_000)
    assert budget.quota("brief") > 0
    assert budget.quota("interp") > 0
    ratios = (
        budget.catalog_ratio + budget.retrieval_ratio + budget.attachment_ratio
        + budget.memory_ratio + budget.interp_ratio + budget.conclusion_ratio
        + budget.brief_ratio
    )
    assert abs(ratios - 1.0) < 1e-6


def test_compact_overview_retention_hard_red_line() -> None:
    """compaction 关键事实保留率=1.0（硬红线）：任务/失败原因/bundle 引用全保留。"""
    from services.orchestrator.memory.compaction import compact_overview
    from services.orchestrator.memory.fact_summary import FactSummary, FactTask

    fact = FactSummary(session_id="s1", turn_index=6, tasks=(
        FactTask(widget_type="custom", grid="2x2", palette=None,
                 key_features=("时钟", "秒针"), last_intent="做一个时钟",
                 turn_count=1, task_id="t-1"),
        FactTask(widget_type="custom", grid="3x3", palette=None,
                 key_features=("天气",), last_intent="改天气卡片",
                 turn_count=2, task_id="t-2", status="failed",
                 reason_code="SANDBOX_TEST_FAILED"),
        FactTask(widget_type="custom", grid=None, palette=None,
                 key_features=(), last_intent="取消日历",
                 turn_count=3, task_id="t-3", status="cancelled"),
    ))
    overview = compact_overview(fact, current_brief="当前任务书全文……")
    # 保留率硬红线：3 任务全在、失败原因在、取消在
    for task_id in ("t-1", "t-2", "t-3"):
        assert task_id in overview
    assert "SANDBOX_TEST_FAILED" in overview
    assert "已取消" in overview  # 取消条目显式标注（确定性中文模板）
    # 当前任务档案全量保留
    assert "当前任务书全文……" in overview
    assert len(overview) <= 4000  # 概览体积约束


def test_continue_with_new_attachments_uses_same_tool_chain() -> None:
    """目标4：续做带新附件走现有附件工具链（attachments_brief 与新增同一条路径）。"""
    from services.deterministic.channel import run_deterministic

    class _Att:
        id = "att-new"
        kind = "image"
        mime = "image/png"
        filename = "logo.png"
        size = 1024

        def __init__(self) -> None:
            self.id = "att-new"

    class _Locator:
        def list_by_session(self, session_id):
            return [{"id": "t-1", "state": "CANCELLED", "description": "做一个时钟",
                     "reason_code": None, "current_bundle_ref": None,
                     "created_at": "2026-11-30T00:00:00Z"}]

    class _Reader:
        def latest_for_task(self, task_id):
            return None

        def count_continuations(self, task_id):
            return 0

    result = run_deterministic(
        "继续做刚才那个任务，用这张图做底图",
        user_id="u1", session_id="s1",
        attachments=(_Att(),),
        task_locator=_Locator(), brief_reader=_Reader(),
    )
    ctx = result["interp_context"]
    assert ctx is not None
    assert ctx["task_type"] == "continue"
    # cast 仅静态收窄 JsonValue；运行时仍是同一份 interp_context，断言不变。
    briefs = cast(list[dict[str, Any]], ctx["attachments"])
    assert briefs and briefs[0]["id"] == "att-new"
