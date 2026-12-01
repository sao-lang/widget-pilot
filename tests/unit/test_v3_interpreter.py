"""v3 三层解释器 TDD（ADR-013（原 ADR-016 已合并））：规则层 + 三层降级判据。

首版只验理解层本身（不接 validate_chain、不依赖真权重）：
- RuleInterpreter 三件套：共现消歧 / 分散槽位聚合 / 后置 grid 分配
- LocalExtractorInterpreter（fake 后端注入，ADR-028 目标9 P2 取代 kNN）
- 三层降级判据与按层可观测；真权重冒烟走 skip-if-missing（podman 卷挂载）
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest


@dataclass(frozen=True)
class _FakeAttachment:
    id: str
    role: str = ""
    insight_ref: str = ""


def _import(name: str):
    import importlib
    return importlib.import_module(name)


# ---------- 结构 ----------

def test_interpreter_public_api() -> None:
    mod = _import("services.guardrails.interpreter")
    for symbol in ("Interpreter", "RuleInterpreter", "LocalExtractorInterpreter",
                   "InterpreterRouter", "SlotFill", "InterpretResult", "LayerUsed"):
        assert hasattr(mod, symbol), f"缺导出符号 {symbol}"


def test_slot_fill_frozen_and_evidence() -> None:
    SlotFill = _import("services.guardrails.interpreter.types").SlotFill
    fill = SlotFill(
        intent_id="widget.clock",
        instance_id="h:0",
        slots={"grid": "2x2", "data": "date", "host": "桌面"},
        missing_slots=(),
        evidence=("grid@12:2x2",),
    )
    assert fill.slots["grid"] == "2x2"
    from dataclasses import FrozenInstanceError

    with pytest.raises(FrozenInstanceError):
        fill.instance_id = "h:1"  # frozen dataclass：字段不可重新赋值


# ---------- 规则层三件套（实测反例） ----------

def test_host_alias_not_counted_as_two_instances() -> None:
    """「桌面+卡片」是同一 widget 两种叫法 → 1 个实例（v2 实测假阳性）。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret("桌面上加个 2x2 显示今天日期的卡片", (), {})
    assert result.kind == "compiled"
    assert len(result.instances) == 1


def test_scattered_slots_aggregate_into_one_instance() -> None:
    """grid 在句尾「尺寸就 2x2 吧」也归入同一 widget。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret(
        "我在桌面上想要一个能看到倒计时的卡片，尺寸就 2x2 吧，倒计时到本周五晚上八点", (), {}
    )
    assert result.kind == "compiled"
    assert len(result.instances) == 1
    assert result.instances[0].slots.get("grid") == "2x2"


def test_postposed_grids_distributed_not_new_instances() -> None:
    """「规格分别 4x4 和 2x1」按实例顺序分配，不新增实例。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret(
        "我想要在桌面有个显示日期的大卡片，另外锁屏也放一个倒计时，规格分别 4x4 和 2x1", (), {}
    )
    assert result.kind == "compiled"
    assert len(result.instances) == 2
    assert [i.slots["grid"] for i in result.instances] == ["4x4", "2x1"]


def test_multi_widget_two_grids_two_instances() -> None:
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret(
        "主屏放个 2x2 的日期卡片和 4x4 的购物清单", (), {}
    )
    assert result.kind == "compiled"
    assert len(result.instances) == 2


def test_missing_grid_is_clarification() -> None:
    """缺 grid 走追问，不降级模型。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret("帮我在桌面做个显示日期的小组件", (), {})
    assert result.kind == "clarification"
    assert "grid" in result.missing_slots


def test_oos_not_touched_by_interpreter() -> None:
    """越界由 L1 在前短路；解释器本身不产拒绝类。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret("今天天气怎么样", (), {})
    assert result.kind != "compiled"


# ---------- 三层分流（ADR-032：复杂度路由 → 关键词 / 本地 SLM+judge → 主 LLM 兜底）----------

def test_router_uses_rule_first_zero_model() -> None:
    """SIMPLE 路由 + 规则层编译命中 → 不触任何模型（零模型快路径）。"""
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter

    router = Router(rule=RuleInterpreter(), slm=None)
    result = router.interpret("桌面上加个 2x2 显示今天日期的卡片", (), {})
    assert result.layer_used == types.LayerUsed.RULE
    assert result.kind == "compiled"
    assert router.last_route == "SIMPLE_PATH"
    # IntentIR 统一出口（ADR-032 决策6）
    assert result.intent_ir is not None
    assert result.intent_ir["intent"] == "GENERATE_SINGLE"
    assert result.intent_ir["layer_used"] == "KEYWORD"


def test_router_local_route_slm_parses_full_intent_ir() -> None:
    """LOCAL 路由（缺 grid）→ SLM 一次产完整 IntentIR + judge 通过。"""
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    LocalSlmInterpreter = _import(
        "services.guardrails.interpreter.local_slm").LocalSlmInterpreter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    from tests.support.slm import FakeSlmBackend, judge_payload

    backend = FakeSlmBackend(
        parse_script=[('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"content":"日期"},'
                      '"missing_slots":["grid"]}],"slots":{"content":"日期"},'
                      '"missing_slots":["grid"]}')],
        judge_script=[judge_payload(1.0, 0.9, 1.0, 0.0)],
    )
    router = Router(
        rule=RuleInterpreter(),
        slm=LocalSlmInterpreter(backend=backend),
    )
    result = router.interpret("帮我在桌面做个显示日期的小组件", (), {})
    assert router.last_route == "LOCAL_MODEL_PATH"
    # D-6 不推断：生成族缺槽 → 澄清追问（不硬编 grid）
    assert result.kind == "clarification"
    assert "grid" in result.missing_slots
    assert result.intent_ir["layer_used"] == "LOCAL_SLM"
    assert result.intent_ir["intent"] == "GENERATE_SINGLE"
    assert backend.judge_calls == 1


def test_router_short_circuits_oos_clarification() -> None:
    """SIMPLE 路由 + 规则层安全否决（out_of_scope 证据）→ 不进本地层（I14）。"""
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    LocalSlmInterpreter = _import(
        "services.guardrails.interpreter.local_slm").LocalSlmInterpreter
    from tests.support.slm import FakeSlmBackend

    backend = FakeSlmBackend(parse_script=[], judge_script=[])
    router = Router(
        rule=RuleInterpreter(),
        slm=LocalSlmInterpreter(backend=backend),
    )
    oos = router.interpret("帮我总结下这个文档然后放到一个 2x2 的卡片里", (), {})
    assert oos.kind == "clarification"
    assert any(str(e).startswith("out_of_scope") for e in oos.evidence)
    assert backend.parse_calls == 0  # 安全否决不进任何模型
    assert oos.intent_ir["intent"] == "OUT_OF_SCOPE"


def test_router_fallback_when_slm_unavailable() -> None:
    """本地层不可用（权重缺失）→ 直接降主 LLM 兜底（诚实降级，禁假模型）。"""
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    LocalSlmInterpreter = _import(
        "services.guardrails.interpreter.local_slm").LocalSlmInterpreter
    from tests.support.slm import FakeSlmBackend

    backend = FakeSlmBackend(available=False)
    router = Router(
        rule=RuleInterpreter(),
        slm=LocalSlmInterpreter(backend=backend),
    )
    result = router.interpret("帮我在桌面做个显示日期的小组件", (), {})
    assert result.kind == "fallback"
    assert result.layer_used == types.LayerUsed.MAIN_LLM
    assert "parse_degraded" in result.evidence
    assert result.reason.startswith("LOCAL_LAYER_UNAVAILABLE")


def test_router_fallback_when_judge_below_threshold() -> None:
    """judge 聚合分 < 0.50 → 不重试直接降主 LLM（ADR-032 拍板阈值）。"""
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    LocalSlmInterpreter = _import(
        "services.guardrails.interpreter.local_slm").LocalSlmInterpreter
    from tests.support.slm import FakeSlmBackend, judge_payload

    backend = FakeSlmBackend(
        parse_script=[('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"grid":"2x2"},'
                      '"missing_slots":[]}],"slots":{"grid":"2x2"},"missing_slots":[]}')],
        judge_script=[judge_payload(0.3, 0.2, 0.4, 0.8)],
    )
    router = Router(
        rule=RuleInterpreter(),
        slm=LocalSlmInterpreter(backend=backend),
    )
    result = router.interpret("帮我总结这个", (), {})
    assert result.kind == "fallback" and result.layer_used == types.LayerUsed.MAIN_LLM
    assert backend.parse_calls == 1  # < 0.50 不重试


def test_router_retry_on_moderate_judge_score() -> None:
    """judge 0.50≤score<0.80 → 降温度+简化 schema 重试 1 次；重试通过即接受。"""
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    LocalSlmInterpreter = _import(
        "services.guardrails.interpreter.local_slm").LocalSlmInterpreter
    from tests.support.slm import FakeSlmBackend, judge_payload

    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    no_grid_parse = ('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"content":"日期"},'
                     '"missing_slots":["grid"]}],"slots":{"content":"日期"},'
                     '"missing_slots":["grid"]}')
    backend = FakeSlmBackend(
        parse_script=[no_grid_parse, no_grid_parse],
        judge_script=[judge_payload(0.6, 0.6, 0.7, 0.3),  # 首轮 ≈0.63 → 落重试区间
                      judge_payload(1.0, 0.9, 1.0, 0.0)],  # 重试后 ≈0.97 → 接受
    )
    router = Router(
        rule=RuleInterpreter(),
        slm=LocalSlmInterpreter(backend=backend),
    )
    result = router.interpret("帮我在桌面做个显示日期的小组件", (), {})
    assert backend.parse_calls == 2  # 重试 1 次（温度序列：parse0.3 → judge0.1 → 重试parse0.1 → judge0.1）
    assert backend.last_temperatures[2] < backend.last_temperatures[0]  # 降温度
    assert result.intent_ir is not None and result.intent_ir["retries"] == 1


def test_router_no_rule_goes_local_first() -> None:
    """rule 未注入（测试/降级）→ LOCAL 路由直进本地 SLM 层。"""
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    LocalSlmInterpreter = _import(
        "services.guardrails.interpreter.local_slm").LocalSlmInterpreter
    from tests.support.slm import FakeSlmBackend, judge_payload

    backend = FakeSlmBackend(
        parse_script=[('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"grid":"2x2",'
                      '"host":"桌面"},"missing_slots":[]}],"slots":{"grid":"2x2"},'
                      '"missing_slots":[]}')],
        judge_script=[judge_payload(1.0, 1.0, 1.0, 0.0)],
    )
    router = Router(rule=None, slm=LocalSlmInterpreter(backend=backend))
    result = router.interpret("桌面规格 2x2 放卡片", (), {})
    assert result.layer_used == types.LayerUsed.LOCAL
    assert result.kind == "compiled"


# ---------- GLiNER 真权重冒烟（权重在 infra/models/gliner/v1，podman 卷挂载） ----------

def test_real_gliner_smoke() -> None:
    """真 GLiNER ONNX 冒烟：加载健康、推理不抛异常；未就位跳过（环境阻断登记）。"""
    import os

    root = os.path.join("infra", "models", "gliner", "v1")
    if not os.path.isfile(os.path.join(root, "onnx", "model_int8.onnx")):
        pytest.skip("GLiNER 权重未就位（环境阻断登记）")
    LocalExtractorInterpreter = _import(
        "services.guardrails.interpreter.local_extractor").LocalExtractorInterpreter
    itp = LocalExtractorInterpreter()
    result = itp.interpret("在桌面上做一个 2x2 时钟", (), {})
    assert result.kind in ("compiled", "clarification", "fallback")
    assert result.layer_used.value in ("local",)


# ---------- 独立 review 回归（Round 1 Blocker/Should） ----------

def test_data_slot_is_real_token_not_regex_pattern() -> None:
    """review B1：data 槽位必须是描述中的真实命中 token，不是正则串。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    desc = "桌面上加个 2x2 显示今天日期的卡片"
    result = RuleInterpreter().interpret(desc, (), {})
    assert result.kind == "compiled"
    for inst in result.instances:
        data = inst.slots.get("data", "")
        assert data and "|" not in data
        assert data in desc, f"data 应是描述原文 token，实际={data!r}"





def test_alias_variants_single_instance() -> None:
    """review S2：负一屏卡片 / 锁屏的服务卡片 / 主屏上的万能卡片 = 1 实例。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    for desc in (
        "负一屏卡片放个 2x2 的日期",
        "锁屏的服务卡片加个 2x2 的倒计时",
        "主屏上的万能卡片放个 4x4 的清单",
    ):
        result = RuleInterpreter().interpret(desc, (), {})
        assert result.kind == "compiled", desc
        assert len(result.instances) == 1, (desc, len(result.instances))


def test_oos_with_host_and_grid_not_compiled() -> None:
    """review S1：越界动作+宿主+grid 不得被解释器编译放行。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    for desc in (
        "帮我总结下这个文档然后放到一个 2x2 的卡片里",
        "写个爬虫脚本放到桌面卡片 规格2x2",
    ):
        result = RuleInterpreter().interpret(desc, (), {})
        assert result.kind != "compiled", desc


# ---------- Round 2 独立 review 回归（Should S1/S3/S4/S5/S6） ----------

def test_positive_widget_with_query_tone_not_rejected() -> None:
    """review S1：含「怎么样/多少」但明确生成 widget 的请求不得误拒。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    for desc in (
        "桌面放个 2x2 的天气卡片，显示今天天气怎么样",
        "桌面上加个 2x2 的股票卡片，看看股票多少",
    ):
        result = RuleInterpreter().interpret(desc, (), {})
        assert result.kind == "compiled", desc


def test_longest_host_term_single_instance() -> None:
    """review S3：「主屏幕上的万能卡片」不得拆成两个宿主。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret("主屏幕上的万能卡片放个 4x4 的清单", (), {})
    assert result.kind == "compiled"
    assert len(result.instances) == 1
    assert result.instances[0].slots["host"] == "主屏幕"


def test_data_nearest_host_not_reused() -> None:
    """review S4：多实例 data 按最近宿主归属，不复用尾 token。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    result = RuleInterpreter().interpret(
        "桌面放个 2x2 的天气卡片，锁屏再放个 4x4 的日期卡片", (), {})
    assert result.kind == "compiled"
    assert [i.slots["data"] for i in result.instances] == ["天气", "日期"]



def test_rule_interpreter_integrates_attachment_tools() -> None:
    """附件规划器必须接进解释器：CSV 附件产出 rows 槽位。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter

    class _Att:
        id = "a1"; kind = "text"; role = "data_source"; insight_ref = ""

    class _Tools:
        def process_data_source(self, att):
            return {"format": "csv", "rows": [["日期", "2026-11-25"]], "row_count": 1}

    r = RuleInterpreter(attachment_tools=_Tools())
    result = r.interpret("用我传的 CSV 当数据源，做个 2x2 的日期卡片", (_Att(),), {})
    assert result.kind == "compiled"
    assert any("rows" in i.slots for i in result.instances)


def test_rule_interpreter_skips_attachment_when_not_referenced() -> None:
    """描述未提附件 → 不调工具，产物不受附件影响。"""
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter

    class _Att:
        id = "a1"; kind = "image"; role = "visual_reference"; insight_ref = ""

    class _NeverCalled:
        def process_visual(self, att):
            pytest.fail("描述未提附件，不应调用视觉工具")

    r = RuleInterpreter(attachment_tools=_NeverCalled())
    result = r.interpret("桌面上加个 2x2 的日期卡片", (_Att(),), {})
    assert result.kind == "compiled"
