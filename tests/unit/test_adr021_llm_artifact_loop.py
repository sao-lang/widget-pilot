"""ADR-021 LLM 兜底路径结构化产物闭环：内核信封 / 系统契约 / dispatcher 物化 / sink 工厂。

覆盖四组断裂点修复：
- apply_model_output 接受 DONE 信封的 tsx/grid 白名单键（内核可信槽位）；
- 系统契约槽改为显式 JSON 信封输出契约（slots 装配断言同步更新）；
- dispatcher DONE+tsx → llm_artifact_sink 物化 → 真实 bundle 才 complete，
  物化失败 / 无 tsx / 无 sink 一律 FAILED（不假绿、不静默）；
- llm_artifact 工厂缺配置 fail-open、最小 spec 过真 schema、图片占位符可信替换。
fake 只在测试侧显式构造，不进生产源码。
"""
from __future__ import annotations

from typing import cast

from packages.agent_core.context.slots import SYSTEM_CONTRACT_TEXT, assemble
from packages.agent_core.injection import Deps, ModelGateway
from packages.agent_core.loop.run import apply_model_output
from packages.agent_core.types import ModelOutput, SlotConfig, State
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

_SIMPLE_TSX = (
    'import React from "react";\n'
    "export default function Widget(props) {\n"
    '  return <div>{String(props.data ?? "")}</div>;\n'
    "}\n"
)

_BRIDGE_TSX = (
    'import React from "react";\n'
    'import bridge from "@widget/bridge";\n'
    "export default function Widget(props) {\n"
    '  bridge.call("timer");\n'
    "  return <div>timer</div>;\n"
    "}\n"
)


# ---------- 1) apply_model_output：DONE 信封 tsx/grid 写入可信槽位 ----------

def test_apply_model_output_accepts_tsx_envelope() -> None:
    """{\"signal\":\"DONE\",\"tsx\":...,\"grid\":\"2x2\"} → spec.tsx/spec.grid 回填。"""
    state = State.initial("s-tsx", "run-tsx", "做一个2x2白噪声助眠按钮")
    out = ModelOutput(content='{"signal":"DONE","tsx":"import React from \\"react\\";","grid":"2x2"}')
    new = apply_model_output(state, out)
    assert new.spec.signal == "DONE"
    assert new.spec.tsx.startswith("import React")
    assert new.spec.grid == "2x2"


def test_apply_model_output_without_tsx_keeps_slot_empty() -> None:
    """信封不带 tsx/grid 时不覆盖既有槽位（白名单键缺席不写 None）。"""
    state = State.initial("s-tsx2", "run-tsx2", "x")
    out = ModelOutput(content='{"signal":"DONE","bundle_ref":"b1"}')
    new = apply_model_output(state, out)
    assert new.spec.tsx == ""
    assert new.spec.grid is None
    assert new.spec.bundle_ref == "b1"


# ---------- 2) 系统契约槽：显式 JSON 信封输出契约 ----------

def test_system_contract_text_is_json_envelope_contract() -> None:
    """契约文本包含 DONE 信封样例、禁止围栏与自包含要求（ADR-021）。"""
    assert '"signal":"DONE"' in SYSTEM_CONTRACT_TEXT
    assert '"tsx"' in SYSTEM_CONTRACT_TEXT
    assert "禁止 markdown 围栏" in SYSTEM_CONTRACT_TEXT
    assert "默认导出" in SYSTEM_CONTRACT_TEXT
    assert "ASK_USER" in SYSTEM_CONTRACT_TEXT
    assert "AWAIT_INPUT" in SYSTEM_CONTRACT_TEXT


def test_assemble_first_slot_carries_new_contract() -> None:
    """assemble 的系统契约槽（首槽）携带新信封契约，旧占位串不再出现。"""
    state = State.initial("s-slot", "run-slot", "做一个日历")
    msgs = assemble(state, SlotConfig())
    assert msgs[0].role == "system"
    assert msgs[0].content.startswith("系统契约")
    assert '"signal":"DONE"' in msgs[0].content
    assert "仅生成符合 WidgetSpec 的 TSX/React 控件；import 限白名单。" not in msgs[0].content


# ---------- 3) dispatcher：DONE+tsx → sink 物化 → 真实 bundle 才 complete ----------

def _pass_validator(description: str, fields: TaskFields) -> ValidationResult:
    return ValidationResult(ok=True, grid=GridSpec._4X4)


def _setup(description: str, model_content: str):
    store = InMemorySessionStore()
    svc = SessionService(store, audit=AuditLedger())
    row = svc.create("u1", "t", "4x4")
    submitted = svc.submit_message(row.id, "u1", description, [])

    class _FakeQueue:
        def __init__(self) -> None:
            self.acked = 0

        def consume(self, batch: int) -> list[dict[str, str]]:
            return [{
                "session_id": row.id, "user_id": "u1",
                "run_id": submitted.run_id or "", "trace_id": "trace-adr021",
                "description": description,
            }]

        def ack(self, task: object) -> None:
            self.acked += 1

        def dead_letter(self, task: object) -> None:
            self.acked += 1

    clock = FakeClock()
    model = FakeModel()
    model.set_script([ModelOutput(content=model_content)])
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


def _dispatcher(queue, deps, svc, **kwargs) -> Dispatcher:
    return Dispatcher(
        queue=queue,  # type: ignore[arg-type] - 测试桩非真 RedisTaskQueue
        deps=deps, sessions=svc, validator=_pass_validator, **kwargs,
    )


_DONE_ENVELOPE = '{"signal":"DONE","tsx":"import React from \\"react\\";\\nexport default function Widget() { return <div/>; }","grid":"2x2"}'


def test_done_with_tsx_and_sink_completes_with_real_bundle() -> None:
    """DONE+tsx+sink：物化出真实 bundle_id → 走 verified/complete 原路径。"""
    store, svc, row, queue, deps, _model = _setup("做一个2x2白噪声助眠按钮", _DONE_ENVELOPE)
    sink_args: list[tuple] = []

    def sink(session_id, run_id, user_id, description, grid, tsx, prepared=None):
        sink_args.append((session_id, run_id, user_id, description, grid, tsx))
        return "llm-real-b1", 0

    def verifier(bundle_id: str, user_id: str) -> bool:
        return bundle_id == "llm-real-b1" and user_id == "u1"

    dispatcher = _dispatcher(
        queue, deps, svc, llm_artifact_sink=sink, artifact_verifier=verifier,
    )
    assert dispatcher.process_one() == 1
    # sink 收到真实会话归属与模型信封内容
    sid, rid, uid, desc, grid, tsx = sink_args[0]
    assert sid == row.id and rid and uid == "u1"
    assert desc == "做一个2x2白噪声助眠按钮"
    assert grid == "2x2"  # 模型信封回填的 spec.grid
    assert tsx.startswith("import React")
    session_row = store.get(row.id)
    assert session_row is not None and session_row.state is SessionState.COMPLETED
    assert session_row.bundle_ref == "llm-real-b1"
    assert queue.acked == 1


def test_done_with_tsx_and_sink_none_stays_failed() -> None:
    """DONE+tsx 但 sink 物化失败（门禁未过）→ FAILED，不假绿。

    ADR-025 方差兜底：物化失败先经 1 次门禁反馈重掷；重掷消耗预算
    （meter 四维硬上限先触顶 → BUDGET_EXHAUSTED）或重掷后仍门禁失败
    （→ NO_VERIFIED_BUNDLE）——两条路都绝不 COMPLETED（本断言的不变量）。
    """
    store, svc, row, queue, deps, _model = _setup("做一个控件", _DONE_ENVELOPE)
    dispatcher = _dispatcher(
        queue, deps, svc, llm_artifact_sink=lambda *a: None,
    )
    assert dispatcher.process_one() == 1
    session_row = store.get(row.id)
    assert session_row is not None and session_row.state is SessionState.FAILED
    assert session_row.reason_code in ("NO_VERIFIED_BUNDLE", "BUDGET_EXHAUSTED")
    assert queue.acked == 1


def test_done_without_tsx_and_bundle_fails() -> None:
    """DONE 无 tsx 且无 bundle_ref → FAILED（既有纪律保持）。"""
    store, svc, row, queue, deps, _model = _setup("做一个控件", '{"signal":"DONE"}')
    sink_calls: list[tuple] = []

    dispatcher = _dispatcher(
        queue, deps, svc,
        llm_artifact_sink=lambda *a: sink_calls.append(a) or ("x", 0),
    )
    assert dispatcher.process_one() == 1
    assert sink_calls == []  # 无 tsx 不调 sink
    session_row = store.get(row.id)
    assert session_row is not None and session_row.state is SessionState.FAILED
    assert session_row.reason_code == "NO_VERIFIED_BUNDLE"


def test_done_with_tsx_but_no_sink_fails_not_silent() -> None:
    """DONE+tsx 但未注入 sink → 维持 FAILED（不静默、不拿自报字符串充数）。"""
    store, svc, row, queue, deps, _model = _setup("做一个控件", _DONE_ENVELOPE)
    dispatcher = _dispatcher(queue, deps, svc, llm_artifact_sink=None)
    assert dispatcher.process_one() == 1
    session_row = store.get(row.id)
    assert session_row is not None and session_row.state is SessionState.FAILED
    assert session_row.bundle_ref != "import React"  # 自报内容绝不落 bundle_ref


def test_done_with_tsx_sink_backfills_sandbox_minutes() -> None:
    """ADR-013 §3.4：LLM 物化成功后把沙箱真耗时回灌成本账（分钟口径）。"""
    store, svc, row, queue, deps, _model = _setup("做一个2x2白噪声助眠按钮", _DONE_ENVELOPE)

    class _FakeLedger:
        def __init__(self) -> None:
            self.calls: list[tuple[str, float]] = []

        def append(self, entry: object) -> None:  # pragma: no cover - 本测试不走 append
            pass

        def update_sandbox_minutes(self, run_id: str, sandbox_minutes: float) -> None:
            self.calls.append((run_id, sandbox_minutes))

    ledger = _FakeLedger()
    deps.cost_ledger = ledger  # type: ignore[assignment] - 测试注入替身
    dispatcher = _dispatcher(
        queue, deps, svc,
        llm_artifact_sink=lambda *a: ("llm-real-b2", 30_000),
        artifact_verifier=lambda bundle_id, _uid: bundle_id == "llm-real-b2",
    )
    assert dispatcher.process_one() == 1
    session_row = store.get(row.id)
    assert session_row is not None and session_row.state is SessionState.COMPLETED
    # 30_000ms = 0.5 分钟，与确定性分支同口径（elapsed_ms / 60_000）
    assert len(ledger.calls) == 1
    assert ledger.calls[0][1] == 0.5
    if session_row.run_id:
        assert ledger.calls[0][0] == session_row.run_id


def test_done_with_tsx_sink_zero_elapsed_skips_backfill() -> None:
    """elapsed_ms=0（缺省口径）不触发回灌，账本零写入。"""
    store, svc, row, queue, deps, _model = _setup("做一个控件", _DONE_ENVELOPE)

    class _FakeLedger:
        def __init__(self) -> None:
            self.calls: list[tuple[str, float]] = []

        def append(self, entry: object) -> None:  # pragma: no cover
            pass

        def update_sandbox_minutes(self, run_id: str, sandbox_minutes: float) -> None:
            self.calls.append((run_id, sandbox_minutes))

    ledger = _FakeLedger()
    deps.cost_ledger = ledger  # type: ignore[assignment] - 测试注入替身
    dispatcher = _dispatcher(
        queue, deps, svc,
        llm_artifact_sink=lambda *a: ("llm-real-b3", 0),
        artifact_verifier=lambda bundle_id, _uid: bundle_id == "llm-real-b3",
    )
    assert dispatcher.process_one() == 1
    session_row = store.get(row.id)
    assert session_row is not None and session_row.state is SessionState.COMPLETED
    assert ledger.calls == []


# ---------- 4) llm_artifact 工厂：fail-open / fail-fast / 最小 spec ----------

def test_build_llm_artifact_sink_without_jwt_secret_returns_none() -> None:
    """缺 jwt_secret → None（fail-open，与 build_deterministic_runner 同纪律）。"""
    from services.orchestrator.llm_artifact import build_llm_artifact_sink

    assert build_llm_artifact_sink(
        dsn="postgresql://x", redis_url="redis://x", jwt_secret=None,
    ) is None
    assert build_llm_artifact_sink(
        dsn="postgresql://x", redis_url="redis://x", jwt_secret="",
    ) is None


def test_build_minimal_llm_spec_passes_real_schema_and_contract() -> None:
    """最小 spec 过 assert_valid_spec，且与 build_manifest/TSX 过真 check_contract。"""
    from services.deterministic.spec_contract import assert_valid_spec, build_manifest
    from services.guardrails.contract_check import check_contract
    from services.guardrails.static_scan import parse_tsx
    from services.orchestrator.llm_artifact import build_minimal_llm_spec

    spec = build_minimal_llm_spec("做一个2x2白噪声助眠按钮", "2x2", _SIMPLE_TSX)
    assert_valid_spec(spec)  # 真 JSON Schema 校验
    manifest = build_manifest(spec, recipe_id="llm-primary")
    report = check_contract(spec, manifest, parse_tsx(_SIMPLE_TSX))
    assert report.passed, report.violations


def test_build_minimal_llm_spec_declares_scanned_bridge_calls() -> None:
    """TSX 里的 bridge 调用被静态扫描并入 capabilities（声明即实际调用）。"""
    from typing import cast

    from packages.agent_core.types import JsonValue
    from services.orchestrator.llm_artifact import build_minimal_llm_spec

    spec = build_minimal_llm_spec("做一个计时器", "2x2", _BRIDGE_TSX)
    caps = cast(list[str], [c for c in cast(list[JsonValue], spec["capabilities"])])
    assert "timer" in caps
    assert "static_data" in caps


def test_build_minimal_llm_spec_falls_back_grid_when_invalid() -> None:
    """模型自报非法网格（9x9 / None）回退默认 2x2，不推断、不炸 schema。"""
    from services.orchestrator.llm_artifact import build_minimal_llm_spec

    assert build_minimal_llm_spec("d", "9x9", _SIMPLE_TSX)["grid"] == "2x2"
    assert build_minimal_llm_spec("d", None, _SIMPLE_TSX)["grid"] == "2x2"
    assert build_minimal_llm_spec("d", "4x4", _SIMPLE_TSX)["grid"] == "4x4"


# ---------- 5) 图片素材占位符可信替换（ADR-024 v2 N3 图片类） ----------

def test_substitute_image_assets_replaces_known_tokens() -> None:
    """已知占位符 → data URL；未知占位符 → 移除（不留死占位符）。"""
    from services.orchestrator.llm_artifact import substitute_image_assets

    tsx = 'const a = "{{IMG:banner}}"; const b = "{{IMG:missing}}";'
    out = substitute_image_assets(tsx, {"banner": "data:image/png;base64,AAAA"})
    assert 'data:image/png;base64,AAAA' in out
    assert "{{IMG:" not in out
    # 无素材上下文：占位符一律清空
    assert substitute_image_assets(tsx, None) == 'const a = ""; const b = "";'


def test_substitute_image_assets_rejects_malformed_tokens() -> None:
    """非协议形状的 {{IMG:...}}（含非法字符）不被替换（防注入面扩散）。"""
    from services.orchestrator.llm_artifact import substitute_image_assets

    tsx = 'const x = "{{IMG:bad name}}";'
    out = substitute_image_assets(tsx, {"bad name": "data:image/png;base64,AAAA"})
    assert out == tsx  # 名字含空格不匹配协议正则，原样保留


# ---------- 5b. 视频片段占位符可信替换（ADR-033） ----------

def test_substitute_video_assets_replaces_known_tokens() -> None:
    """已知 {{VIDEO:}} → 片段 data URL；未知 → 移除；与 {{IMG:}} 互不干扰。"""
    from services.orchestrator.llm_artifact import substitute_video_assets

    tsx = ('<video src="{{VIDEO:clip}}" loop />'
           '<img src="{{IMG:banner}}" />'
           '<video src="{{VIDEO:missing}}" />')
    out = substitute_video_assets(tsx, {"clip": "data:video/webm;base64,AAAA"})
    assert 'data:video/webm;base64,AAAA' in out
    assert "{{VIDEO:" not in out
    assert "{{IMG:banner}}" in out  # 图片占位符不受视频替换影响
    assert substitute_video_assets(tsx, None).count('src=""') == 2


# ---------- ADR-024 N7：System 提示词风险规避强化（验收项） ----------

def test_system_contract_carries_copyright_and_safety_clauses() -> None:
    """契约文本带版权声明与隐私/越权/数据外发/设备权限风险红线（N7 验收）。"""
    assert "版权" in SYSTEM_CONTRACT_TEXT
    assert "不得复制受版权保护的第三方作品" in SYSTEM_CONTRACT_TEXT
    assert "隐私" in SYSTEM_CONTRACT_TEXT
    assert "不得发起网络请求" in SYSTEM_CONTRACT_TEXT
    assert "不得绕过、探测或破坏宿主沙箱" in SYSTEM_CONTRACT_TEXT
    assert "未成年人" in SYSTEM_CONTRACT_TEXT
