"""生产接线测试（信息准备通道 → dispatcher 分流，ADR-024 v2）。

验证 Dispatcher 在 validation.ok 后、run() 前按通道结果分流：
- prepared：interp_context 拼进 Input 交 run()（主 LLM 生成），路径留证 llm-prepared
- rejected/clarification：会话 FAILED / AWAITING_INPUT，不进 run()
- 开关 off 或未注入：与现状逐字一致
"""
from __future__ import annotations

from typing import Any, cast

from packages.agent_core.injection import Deps, ModelGateway
from packages.agent_core.types import JsonObject, ModelOutput, Usage
from packages.contracts.enums import SessionState
from packages.contracts.types import TaskFields
from services.control_plane.sessions.service import SessionService
from services.guardrails.types import GridSpec, ValidationResult
from services.orchestrator.dispatcher import Dispatcher
from tests.conftest import (
    FakeClock,
    FakeLeaseProvider,
    FakeModel,
    InMemoryCheckpointStore,
    InMemoryEventBus,
    InMemoryIdempotencyStore,
)
from tests.support import AuditLedger, InMemorySessionStore


def _pass_validator(description: str, fields: TaskFields) -> ValidationResult:
    return ValidationResult(ok=True, grid=GridSpec._4X4)


def _setup(description: str = "做一个任务清单"):
    store = InMemorySessionStore()
    svc = SessionService(store, audit=AuditLedger())
    row = svc.create("u1", "t", "4x4")
    submitted = svc.submit_message(row.id, "u1", description, [])

    class _FakeQueue:
        def __init__(self) -> None:
            self.acked = 0
            self.dead = 0

        def consume(self, batch: int) -> list[dict[str, str]]:
            return [{
                "session_id": row.id, "user_id": "u1",
                "run_id": submitted.run_id or "", "trace_id": "trace-v3det",
                "description": description,
            }]

        def ack(self, task: JsonObject) -> None:
            self.acked += 1

        def dead_letter(self, task: JsonObject) -> None:
            self.dead += 1

    clock = FakeClock()
    model = FakeModel()
    model.set_script([
        ModelOutput(content='{"signal":"DONE","bundle_ref":"model-b1","reason":"OK"}',
                    usage=Usage(1, 1))
    ])
    deps = Deps(
        model=cast(ModelGateway, model),  # cast 仅静态满足端口，运行时替身不变
        checkpoint_store=InMemoryCheckpointStore(),
        idempotency_store=InMemoryIdempotencyStore(),
        event_bus=InMemoryEventBus(),
        clock=clock,
        lease_provider=FakeLeaseProvider(clock),
        owner="test",
    )
    return store, svc, row, _FakeQueue(), deps, model


def _dispatcher(queue, deps, svc, runner=None, **kwargs):
    return Dispatcher(
        queue=queue,  # type: ignore[arg-type] - 测试桩非真 RedisTaskQueue
        deps=deps, sessions=svc,
        validator=_pass_validator, deterministic_runner=runner, **kwargs,
    )


def test_prepared_context_reaches_run_prompt() -> None:
    """prepared：interp_context 渲染进 Input → run() prompt 含意图解析槽。"""
    store, svc, row, queue, deps, model = _setup()
    calls: list[str] = []

    def runner(inp, session_id, run_id) -> dict:
        calls.append("runner")
        return {
            "branch": "prepared",
            "interp_context": {
                "intent_id": "WIDGET_GENERATION",
                "instances": [{"instance_id": "h:0", "grid": "4x2",
                               "data": "待办", "host": "桌面", "slots": {}}],
                "attachment_results": [],
                "image_assets": {},
                "target": None,
            },
            "generation_path": "llm-prepared",
        }

    dispatcher = _dispatcher(queue, deps, svc, runner)
    assert dispatcher.process_one() == 1
    assert calls == ["runner"]
    assert len(model.calls) == 1  # 主 LLM 生成（单一生成链路）
    # prompt 首条系统消息链包含意图解析槽
    system_texts = [m.content for m in model.calls[0]["messages"] if m.role == "system"]
    assert any("意图解析" in t and "grid=4x2" in t for t in system_texts)
    assert store.get(row.id).state is SessionState.COMPLETED  # type: ignore[union-attr]


def test_llm_fallback_without_context_continues_run() -> None:
    """纯 fallback（无 interp_context）：继续 run()，模型被调用，会话 COMPLETED。"""
    store, svc, row, queue, deps, model = _setup()

    def runner(inp, session_id, run_id) -> dict:
        return {"branch": "llm_fallback", "generation_path": "llm-only",
                "interp_context": None}

    dispatcher = _dispatcher(queue, deps, svc, runner)
    assert dispatcher.process_one() == 1
    assert len(model.calls) == 1  # 交回原链路
    assert store.get(row.id).state is SessionState.COMPLETED  # type: ignore[union-attr]


def test_rejected_writes_failed_without_run() -> None:
    """rejected：会话 FAILED，不进 run()，零模型。"""
    store, svc, row, queue, deps, model = _setup()

    def runner(inp, session_id, run_id) -> dict:
        return {"branch": "rejected", "reason": "INTENT_OUT_OF_SCOPE",
                "generation_path": "deterministic"}

    dispatcher = _dispatcher(queue, deps, svc, runner)
    assert dispatcher.process_one() == 1
    assert len(model.calls) == 0
    assert store.get(row.id).state is SessionState.FAILED  # type: ignore[union-attr]
    assert queue.acked == 1


def test_switch_off_skips_runner(monkeypatch) -> None:
    """WIDGETPILOT_DETERMINISTIC=off：钩子不调用，行为与现状一致（走 run）。"""
    import os

    os.environ["WIDGETPILOT_DETERMINISTIC"] = "off"
    try:
        store, svc, row, queue, deps, model = _setup()
        calls: list[str] = []

        def runner(inp, session_id, run_id) -> dict:
            calls.append("runner")
            return {"branch": "prepared", "interp_context": None}

        dispatcher = _dispatcher(queue, deps, svc, runner)
        assert dispatcher.process_one() == 1
        assert calls == []  # 开关 off，钩子零调用
        assert len(model.calls) == 1  # 原链路
        assert store.get(row.id).state is SessionState.COMPLETED  # type: ignore[union-attr]
    finally:
        os.environ.pop("WIDGETPILOT_DETERMINISTIC", None)


def test_clarification_writes_awaiting_without_run() -> None:
    """clarification：会话 AWAITING_INPUT，不进 run()，追问槽位落库。"""
    store, svc, row, queue, deps, model = _setup()

    def runner(inp, session_id, run_id) -> dict:
        return {"branch": "clarification", "reason": "SPEC_MISSING:grid",
                "missing_slots": ["grid"], "generation_path": "deterministic"}

    dispatcher = _dispatcher(queue, deps, svc, runner)
    assert dispatcher.process_one() == 1
    assert len(model.calls) == 0
    assert store.get(row.id).state is SessionState.AWAITING_INPUT  # type: ignore[union-attr]


def test_no_runner_keeps_legacy_path() -> None:
    """未注入 runner：逐字保持现状，走 run()。"""
    store, svc, row, queue, deps, model = _setup()
    dispatcher = _dispatcher(queue, deps, svc, None)
    assert dispatcher.process_one() == 1
    assert len(model.calls) == 1
    assert store.get(row.id).state is SessionState.COMPLETED  # type: ignore[union-attr]


# ---------- Fix loop（独立 review Round 1 B1-B4）----------

def test_B1_real_rejected_reason_never_crashes_terminal() -> None:
    """B1：真实通道 rejected（reason 为空）不得崩 FAILED 终态。"""
    from services.deterministic.channel import run_deterministic
    from services.guardrails.interpreter.local_slm import LocalSlmInterpreter
    from tests.support.slm import FakeSlmBackend, judge_payload

    slm = LocalSlmInterpreter(backend=FakeSlmBackend(
        parse_script=[('{"intent":"OUT_OF_SCOPE","instances":[{"slots":{},'
                      '"missing_slots":[]}],"slots":{},"missing_slots":[]}')],
        judge_script=[judge_payload(1.0, 1.0, 1.0, 0.0)],
    ))
    real = run_deterministic("今天天气怎么样", user_id="u1", session_id="sess", slm=slm)
    assert real["branch"] == "rejected"
    assert real["reason"]  # 通道已兜底非空 reason_code

    # 用真实通道结果驱动 dispatcher：不得抛 ValueError、必须 FAILED + ACK
    store, svc, row, queue, deps, model = _setup()

    def runner(inp, session_id, run_id):
        return real

    dispatcher = _dispatcher(queue, deps, svc, runner)
    assert dispatcher.process_one() == 1
    assert len(model.calls) == 0
    assert store.get(row.id).state is SessionState.FAILED  # type: ignore[union-attr]
    assert queue.acked == 1


def test_B2_prepared_context_reaches_sink_for_materialization() -> None:
    """B2：prepared 的 interp_context 必须原样传给物化 sink（占位符/版本链数据源）。"""
    _store, svc, _row, queue, deps, model = _setup()
    model.set_script([ModelOutput(content=(
        '{"signal":"DONE","tsx":"import React from \\"react\\";\\n'
        'export default function Widget() { return <div/>; }","grid":"2x2"}'
    ))])
    sink_args: list[JsonObject | None] = []
    ctx: JsonObject = {
        "intent_id": "WIDGET_GENERATION",
        "instances": [],
        "attachment_results": [],
        "image_assets": {"banner": "data:image/png;base64,AAAA"},
        "target": None,
    }

    def runner(inp, session_id, run_id) -> dict:
        return {"branch": "prepared", "interp_context": ctx,
                "generation_path": "llm-prepared"}

    def sink(session_id, run_id, user_id, description, grid, tsx, prepared=None):
        sink_args.append(prepared)
        return "real-b1", 0

    dispatcher = _dispatcher(
        queue, deps, svc, runner, llm_artifact_sink=sink,
        artifact_verifier=lambda bundle_id, _uid: bundle_id == "real-b1",
    )
    assert dispatcher.process_one() == 1
    assert len(model.calls) == 1
    assert sink_args == [ctx]  # 上下文原样透传（不截断不改写）


def test_B4_clarification_grid_answer_reaches_channel() -> None:
    """B4：runner 闭包真把 Input.grid/回答并入描述，规则层收敛（非走过场测试）。"""
    # 两条真实重入路径：grid 字段 / clarification_answer 字段
    from packages.agent_core.types import Input
    from services.guardrails.interpreter.rule import RuleInterpreter
    from services.orchestrator.deterministic_runner import (
        merge_clarification_into_description,
    )

    for inp in (
        Input(text="桌面上加个卡片显示待办", grid="4x4"),
        Input(text="桌面上加个卡片显示待办", clarification_answer="4x4"),
    ):
        merged = merge_clarification_into_description(inp)
        assert "4x4" in merged, f"runner 未并入澄清答案: {merged}"
        result = RuleInterpreter().interpret(merged)
        assert result.kind == "compiled", merged
        assert result.instances[0].slots["grid"] == "4x4"


# ---------- P1 清理 #37：确定性分支成本账 ----------

def test_rejected_hit_calls_cost_sink() -> None:
    """命中确定性分支跳过 run() 时仍须落成本账（零成本但留痕）。"""
    _store, svc, _row, queue, deps, _model = _setup()
    cost_calls: list[str] = []

    def cost_sink(state) -> None:
        cost_calls.append(state.run_id)

    def runner(inp, session_id, run_id):
        return {"branch": "rejected", "reason": "INTENT_OUT_OF_SCOPE",
                "generation_path": "deterministic"}

    dispatcher = _dispatcher(queue, deps, svc, runner, cost_sink=cost_sink)
    assert dispatcher.process_one() == 1
    assert cost_calls, "命中 rejected 分支未落成本账"


def test_prepared_cost_sink_not_double_called() -> None:
    """prepared 走 run() 内部落账一次，dispatcher 不得再调第二次。"""
    _store, svc, _row, queue, deps, _model = _setup()
    cost_calls: list[str] = []

    def cost_sink(state) -> None:
        cost_calls.append(state.run_id)

    def runner(inp, session_id, run_id):
        return {"branch": "prepared", "interp_context": None,
                "generation_path": "llm-prepared"}

    dispatcher = _dispatcher(queue, deps, svc, runner, cost_sink=cost_sink)
    assert dispatcher.process_one() == 1
    assert len(cost_calls) == 1, f"成本账重复落账: {cost_calls}"


# ---------- P1 清理 #42：命中分支终态事件 ----------

def test_rejected_hit_emits_terminal_event() -> None:
    """命中 rejected 分支须发终态事件（前端 SSE 据此关闭 loading）。"""
    _store, svc, _row, queue, deps, _model = _setup()
    emitted: list[str] = []

    def emitter(state) -> None:
        emitted.append(state.terminal.kind.value if state.terminal else "no-terminal")

    def runner(inp, session_id, run_id):
        return {"branch": "rejected", "reason": "INTENT_OUT_OF_SCOPE",
                "generation_path": "deterministic"}

    dispatcher = _dispatcher(queue, deps, svc, runner, terminal_event_emitter=emitter)
    assert dispatcher.process_one() == 1
    assert emitted == ["FAILED"], f"命中 rejected 未发终态事件: {emitted}"


def test_clarification_hit_emits_event() -> None:
    """命中 clarification 分支须发澄清事件（前端据此弹追问）。"""
    _store, svc, _row, queue, deps, _model = _setup()
    emitted: list[str] = []

    def emitter(state) -> None:
        emitted.append(state.phase.value)

    def runner(inp, session_id, run_id):
        return {"branch": "clarification", "reason": "SPEC_MISSING:grid",
                "generation_path": "deterministic"}

    dispatcher = _dispatcher(queue, deps, svc, runner, terminal_event_emitter=emitter)
    assert dispatcher.process_one() == 1
    assert emitted == ["AWAITING_INPUT"], f"澄清未发事件: {emitted}"


# ---------- P1 清理 #37：reason_code 归一 ----------

def test_reason_code_normalized_for_rejected_branch() -> None:
    """通道自由字符串归一到 ReasonCode，不落非枚举值。"""
    from packages.contracts.enums import ReasonCode
    from services.orchestrator.dispatcher import _normalize_reason

    # rejected 分支：未知自由串一律归一越界（rejected 唯一来源是解释器越界）
    assert _normalize_reason("GATE_FAILED", "rejected") == ReasonCode.INTENT_OUT_OF_SCOPE.value
    assert _normalize_reason("", "rejected") == ReasonCode.INTENT_OUT_OF_SCOPE.value
    assert _normalize_reason("OUT_OF_SCOPE_X", "rejected") == ReasonCode.INTENT_OUT_OF_SCOPE.value


# ---------- P1 收尾 ADR-019 D4/D5/#38：LLM 产物存在性校验 ----------

def test_llm_unverified_bundle_does_not_complete_session() -> None:
    """模型自报不存在的 bundle_id 不得置 DONE（no fake green）。"""
    from packages.contracts.enums import SessionState

    _store, svc, row, queue, deps, _model = _setup()
    verifier_calls: list[tuple[str, str]] = []

    def verifier(bundle_id: str, user_id: str) -> bool:
        verifier_calls.append((bundle_id, user_id))
        return False  # 模型自报的 model-b1 不存在

    dispatcher = _dispatcher(queue, deps, svc, None, artifact_verifier=verifier)
    assert dispatcher.process_one() == 1
    assert verifier_calls == [("model-b1", "u1")]
    assert svc.get(row.id).state is not SessionState.COMPLETED
    assert svc.get(row.id).state is SessionState.FAILED


def test_llm_verified_bundle_completes_session() -> None:
    """真实存在的 bundle_id 才置 DONE。"""
    from packages.contracts.enums import SessionState

    store, svc, row, queue, deps, _model = _setup()

    def verifier(bundle_id: str, user_id: str) -> bool:
        return bundle_id == "model-b1" and user_id == "u1"

    dispatcher = _dispatcher(queue, deps, svc, None, artifact_verifier=verifier)
    assert dispatcher.process_one() == 1
    assert svc.get(row.id).state is SessionState.COMPLETED
    _row = store.get(row.id)
    assert _row is not None and _row.bundle_ref == "model-b1"


# ---------- ADR-019 D2/D3：generation_path 埋点与 occurrence ----------

def test_prepared_records_path_and_occurrence() -> None:
    """prepared：path 进 contextvar + occurrence sink 收到 (session,run,path,branch)。"""
    from services.orchestrator.request_context import generation_path_var

    _store, svc, row, queue, deps, _model = _setup()
    occurrences: list[tuple[str, str, str, str]] = []
    seen_paths: list[str] = []

    def runner(inp, session_id, run_id):
        return {"branch": "prepared", "interp_context": {"intent_id": "WIDGET_GENERATION"},
                "generation_path": "llm-prepared"}

    def sink(state) -> None:
        seen_paths.append(generation_path_var.get())

    dispatcher = _dispatcher(
        queue, deps, svc, runner,
        occurrence_sink=lambda *args: occurrences.append(args),
        cost_sink=sink,
    )
    assert dispatcher.process_one() == 1
    assert seen_paths == ["llm-prepared"]  # run() 内 cost_sink 读到真实值
    assert generation_path_var.get() == "llm-only"  # 请求结束已复位，不串号
    assert len(occurrences) == 1
    sid, rid, path, branch = occurrences[0]
    assert sid == row.id and rid  # run_id 由 task 分配，非空即可
    assert (path, branch) == ("llm-prepared", "prepared")


def test_fallback_records_llm_only() -> None:
    """纯 fallback：path=llm-only 进 contextvar + occurrence 留证。"""
    from services.orchestrator.request_context import generation_path_var

    _store, svc, _row, queue, deps, _model = _setup()
    occurrences: list[tuple[str, str, str, str]] = []
    seen_paths: list[str] = []

    def runner(inp, session_id, run_id):
        return {"branch": "llm_fallback", "generation_path": "llm-only",
                "interp_context": None}

    def sink(state) -> None:
        seen_paths.append(generation_path_var.get())

    dispatcher = _dispatcher(
        queue, deps, svc, runner,
        occurrence_sink=lambda *args: occurrences.append(args),
        cost_sink=sink,
    )
    assert dispatcher.process_one() == 1
    assert "llm-only" in seen_paths  # run() 内 cost_sink 读到真实值
    assert generation_path_var.get() == "llm-only"  # 复位
    assert occurrences[0][2] == "llm-only"


# ---------- P2 复审 B2：目标反问精准信息不丢 ----------

def test_target_choices_reach_session_evidence() -> None:
    """定位不明 → choices 落到 SessionRow.evidence_ref（前端可回读精准信息）。"""
    import json

    _store, svc, row, queue, deps, _model = _setup()
    choices = [
        {"bundle_id": "b1", "grid": "4x2", "host": "桌面",
         "data": "日历", "created_at": "2026-11-25T10:00:00+00:00"},
    ]

    def runner(inp, session_id, run_id):
        return {
            "branch": "clarification", "reason": "TARGET_AMBIGUOUS",
            "question_kind": "target", "target_choices": choices,
            "missing_slots": ["target_bundle"], "generation_path": "deterministic",
        }

    dispatcher = _dispatcher(queue, deps, svc, runner)
    assert dispatcher.process_one() == 1
    session_row = svc.get(row.id)
    # N2（既有设计）：reason_code 只进审计不落 Session 主记录；精准信息走
    # evidence_ref（已落库、前端可回读），reason 也在 payload 中。
    assert session_row.evidence_ref
    payload = json.loads(session_row.evidence_ref)
    assert payload["reason"] == "TARGET_AMBIGUOUS"
    assert payload["question_kind"] == "target"
    assert payload["choices"][0]["bundle_id"] == "b1"


# ---------- ADR-025 方差兜底：物化收口单链路 + 门禁失败有界重掷 ----------

def _gate_sink(results: list[tuple[str, int] | None]):
    """物化替身：按脚本顺序返回 (bundle_id, elapsed) 或 None（门禁失败）。"""
    script = list(results)

    def sink(session_id, run_id, user_id, desc, grid, tsx, prepared=None):
        return script.pop(0) if script else None

    return sink


def test_gate_retry_second_roll_completes() -> None:
    """首轮门禁失败 → 反馈回灌重掷 → 次轮物化成功 → 会话 COMPLETED（不假绿也不卡死）。"""
    from packages.contracts.enums import SessionState

    store, svc, row, queue, deps, model = _setup()
    model.set_script([
        ModelOutput(content='{"signal":"DONE","tsx":"const a=1;"}', usage=Usage(10, 10)),
        ModelOutput(content='{"signal":"DONE","tsx":"const b=2;"}', usage=Usage(10, 10)),
    ])
    dispatcher = _dispatcher(
        queue, deps, svc, None,
        llm_artifact_sink=_gate_sink([None, ("model-fixed", 500)]),
        artifact_verifier=lambda bid, uid: bid == "model-fixed",
    )
    assert dispatcher.process_one() == 1
    assert svc.get(row.id).state is SessionState.COMPLETED
    # cast 仅静态消除 Optional 告警；运行时查询对象与断言不变。
    assert cast(Any, store.get(row.id)).bundle_ref == "model-fixed"
    # 重掷反馈进 prompt（结论槽可见门禁反馈）
    prompt_texts = [
        m.content for call in model.calls for m in call["messages"]
    ]
    assert any("门禁反馈" in text for text in prompt_texts)


def test_gate_retry_exhausted_stays_failed() -> None:
    """重掷仍失败 → FAILED(NO_VERIFIED_BUNDLE)（有界，不假绿不无限循环）。"""
    from packages.contracts.enums import SessionState

    _, svc, row, queue, deps, model = _setup()
    model.set_script([
        ModelOutput(content='{"signal":"DONE","tsx":"const a=1;"}', usage=Usage(10, 10)),
        ModelOutput(content='{"signal":"DONE","tsx":"const b=2;"}', usage=Usage(10, 10)),
    ])
    dispatcher = _dispatcher(
        queue, deps, svc, None,
        llm_artifact_sink=_gate_sink([None, None]),  # 两轮都门禁失败
    )
    assert dispatcher.process_one() == 1
    final = svc.get(row.id)
    assert final.state is SessionState.FAILED
    assert final.reason_code == "NO_VERIFIED_BUNDLE"


def test_gate_retry_never_runs_without_sink_or_tsx() -> None:
    """无 sink / 无 tsx（确定性产物）→ 重掷循环零进入（零回归）。"""
    _, svc, _, queue, deps, _ = _setup()
    dispatcher = _dispatcher(queue, deps, svc, None)  # 无 sink
    assert dispatcher.process_one() == 1  # DONE 信封 bundle_ref 直接 verified 路径
