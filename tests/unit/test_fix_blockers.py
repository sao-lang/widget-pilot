"""5118e0c 复审 Blocker 失败测试（TDD RED → GREEN）。

覆盖：ADR-012 分叉 run_id / fact 快照 / SSE branchId / ADR-008 segment_id / 澄清重入。
桩只在 tests/support/，本文件用最小内联 fake 仅为断言端口契约（非生产桩）。
"""
from __future__ import annotations

from typing import Any

from services.control_plane.sessions.sse import RedisEventSource, SSEEvent
from services.control_plane.turns.branch import BranchService
from services.orchestrator.reasoning import ReasoningPolicy, ReasoningStage
from services.orchestrator.reasoning_events import ReasoningEmitter
from tests.support.adr012 import FakeBranchAudit, FakeBranchPort


class _Enqueuer:
    """捕获 fork 入队 payload，返回 stream id（模拟真实 task_queue.enqueue）。"""

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    def __call__(self, task: dict[str, Any]) -> str:
        self.payloads.append(task)
        return "1710000000000-0"  # Redis Stream id，非业务 run_id


class _Emitter:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any, str | None]] = []

    def emit(self, kind: str, payload: Any, *, task_id: str | None = None,
             branch_id: str | None = None) -> None:
        self.events.append((kind, payload, branch_id))


def _service(enqueuer: _Enqueuer) -> BranchService:
    port = FakeBranchPort(turns=[(1, "第一版"), (2, "第二版")])
    port.set_turn_head(2, "bundle#sha256:abc", "DONE")
    # 让 get_turn 带 fact_summary_ref（GREEN 后端口签名扩展）
    for t in port._turns:
        if t.index == 2:
            t.fact_summary_ref = "fact-ref-2"  # type: ignore[attr-defined]
    return BranchService(port, FakeBranchAudit(), task_enqueuer=enqueuer)


def test_fork_enqueue_carries_real_run_id_and_fact_ref() -> None:
    """BLOCKER：fork 入队必须带真实 run_id（uuid4）与分叉点 fact ref。"""
    enq = _Enqueuer()
    svc = _service(enq)
    turn_id = (svc._store.get_turn("t1", "turn-2") or (None,))[0]
    # 复审 Round1 B2：多任务场景 session_id != task_id；fork 必须透传真实 session_id，
    # 否则分支事件的 Redis stream key 落到 task_id，前端订阅真实 session 收不到。
    result = svc.fork(
        "t1", turn_id=str(turn_id), description="改成红色", user_id="u1",
        session_id="real-session-1",
    )
    assert enq.payloads, "fork 必须真实入队"
    payload = enq.payloads[0]
    assert payload.get("session_id") == "real-session-1", \
        f"fork payload 必须用真实 session_id，实际 {payload.get('session_id')!r}"
    # 真实 run_id：非空、非 stream id、非伪造 run-{branch}-{index}
    assert payload.get("run_id"), "入队 payload 必须带 run_id"
    assert "-" in str(payload["run_id"]) and not str(payload["run_id"]).startswith("run-"), \
        f"run_id 必须是 uuid4，实际 {payload.get('run_id')}"
    assert result.run_id == payload["run_id"], "ForkResult.run_id 必须与入队一致"
    # fact 快照：必须为分叉点真实 ref，不得空串
    assert payload.get("fact_summary_ref") == "fact-ref-2", \
        f"fact_summary_ref 必须为分叉点快照，实际 {payload.get('fact_summary_ref')!r}"


def test_sse_event_exposes_branch_id() -> None:
    """BLOCKER：SSE 事件必须携带 branchId，前端才能按分支归约。"""
    from packages.agent_core.types import AgentEvent

    assert "branch_id" in AgentEvent.__dataclass_fields__, \
        "AgentEvent 契约应已有 branch_id 字段"
    ev = AgentEvent(
        seq=3, kind="reasoning", payload={"text": "x"},
        session_id="s1", run_id="r1", ts="2026-01-01T00:00:00Z",
        phase="RUNNING", trace_id="tr1", branch_id="b-000001",
    )

    src = RedisEventSource(lambda session_id, n: [ev], 500)  # type: ignore[arg-type]
    out: list[SSEEvent] = src.since(0, "s1")
    assert out and out[0].get("branchId") == "b-000001", \
        f"SSE 事件必须下发 branchId，实际 {out}"


def test_segment_id_includes_run_id() -> None:
    """BLOCKER：harness segment_id 必须含 run_id，否则多轮同 stage 串段。"""
    policy = ReasoningPolicy()
    e1 = policy.harness(text="意图校验通过", stage=ReasoningStage.INTENT,
                        run_id="run-A", session_id="s1", seq=1)
    e2 = policy.harness(text="意图校验通过", stage=ReasoningStage.INTENT,
                        run_id="run-B", session_id="s1", seq=2)
    assert e1.segment_id != e2.segment_id, \
        f"不同 run 的 harness 段不得共用 segment_id，实际均为 {e1.segment_id}"


def test_reasoning_emitter_forwards_run_id() -> None:
    """BLOCKER：emit_harness 必须把 run_id 传给 policy，而非写死空串。"""
    em = _Emitter()
    emitter = ReasoningEmitter(em)  # type: ignore[arg-type]
    emitter.emit_harness("说明", ReasoningStage.INTENT, run_id="run-X")
    payload = em.events[0][1]
    assert "run-X" in str(payload.get("segment_id", "")), \
        f"segment_id 应含 run_id，实际 {payload.get('segment_id')}"


def test_clarification_answer_injected_without_resume_flag() -> None:
    """BLOCKER：澄清重入（clarification_reply=1，无 resume）也必须读澄清答案。

    复审 Round1 B5：原用源码字符串断言（违反 contract），改为行为测试——
    直接调用抽出的纯函数 needs_clarification_answer 验证各任务形态。
    """
    from services.orchestrator.dispatcher import needs_clarification_answer

    assert needs_clarification_answer({"clarification_reply": "1"}) is True, \
        "澄清重入（无 resume）必须回注澄清答案"
    assert needs_clarification_answer({"resume": "1"}) is True, \
        "恢复任务仍须回注澄清答案"
    assert needs_clarification_answer({"clarification_reply": ""}) is False, \
        "普通任务不得回注"
    assert needs_clarification_answer({}) is False


def test_build_deps_injects_pg_history(monkeypatch) -> None:
    """BLOCKER：worker 的 build_deps 必须给 event bus 注入 PG history。

    用 monkeypatch 满足模型 env 的 fail-fast 前置（非造假实现），断言生产装配出的
    event_bus 真带 history 端口；否则 ADR-008 的 reasoning/业务事件永不落 PG。
    """
    monkeypatch.setenv("MODEL_ENDPOINT", "http://localhost:1/v1/chat/completions")
    monkeypatch.setenv("MODEL_API_KEY", "k")
    monkeypatch.setenv("MODEL_NAME", "m")
    from services.orchestrator.deps import build_deps

    deps = build_deps(
        "postgresql+pg8000://u:p@127.0.0.1:5432/db",
        "redis://127.0.0.1:6379/0",
    )
    bus = deps.event_bus
    assert getattr(bus, "_history", None) is not None, \
        "build_deps 的 event_bus 必须注入 PgEventHistoryStore（ADR-008 双写）"


def test_since_window_gap_emits_history_gap_frame() -> None:
    """§10.2-2 gap 协议：游标落在窗口前 → 先发 history_gap 帧（显式可恢复）。"""
    from packages.agent_core.types import AgentEvent

    def _ev(seq: int) -> AgentEvent:
        return AgentEvent(
            seq=seq, session_id="s1", run_id="r1", ts="2026-01-01T00:00:00+00:00",
            kind="checkpoint", phase="RUNNING", payload={}, trace_id="t1",
        )

    # 窗口 [100,101,102]，客户端游标 50（落后窗口起点）→ gap 帧 from=50 to=99
    src = RedisEventSource(lambda session_id, n: [_ev(100), _ev(101), _ev(102)], 500)  # type: ignore[arg-type]
    events = src.since(50, "s1")
    assert events[0]["kind"] == "history_gap"
    assert events[0]["payload"] == {"from": 50, "to": 99}
    assert [e["seq"] for e in events[1:]] == [100, 101, 102]

    # 游标=99（正好衔接窗口起点）→ 无 gap（99 与 100 连续，无丢失）
    events2 = src.since(99, "s1")
    assert all(e["kind"] != "history_gap" for e in events2)
    # 游标=90（91~99 已被截断）→ 有 gap（丢失必须显式）
    events2b = src.since(90, "s1")
    assert events2b and events2b[0]["kind"] == "history_gap"

    # 游标=0（首次连接）→ 无 gap（全量回放语义）
    events3 = src.since(0, "s1")
    assert all(e["kind"] != "history_gap" for e in events3)
