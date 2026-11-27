"""v3 三层解释器 TDD（ADR-013（原 ADR-016 已合并））：规则层 + 三层降级判据。

首版只验理解层本身（不接 validate_chain、不依赖真权重）：
- RuleInterpreter 三件套：共现消歧 / 分散槽位聚合 / 后置 grid 分配
- LocalModelInterpreter（mock 注入）+ 三层降级判据与按层可观测
- 模型存 podman 卷挂载：manifest 校验与缺权重 fail-fast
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
    for symbol in ("Interpreter", "RuleInterpreter", "LocalModelInterpreter",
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


# ---------- 三层降级 ----------

def test_router_uses_rule_first_zero_model() -> None:
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter

    class _NeverCalledLocal:
        def interpret(self, *a, **k):
            pytest.fail("规则层已命中，不应调本地模型")

    router = Router(rule=RuleInterpreter(), local_model=_NeverCalledLocal())
    result = router.interpret("桌面上加个 2x2 显示今天日期的卡片", (), {})
    assert result.layer_used == types.LayerUsed.RULE
    assert result.kind == "compiled"


def test_router_falls_to_local_when_rule_low_confidence() -> None:
    """ADR-022：rule 缺 grid 的 clarification → 本地 kNN 命中迁移 → compiled。"""
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter

    class _FakeWeight:
        """自包含 mock：embed + samples（测试不依赖真权重文件）。"""

        def embed(self, text: str) -> list[float]:
            # 「日期卡片」语境 → 样本同款向量；其余正交（低相似）
            return [1.0, 0.0] if "日期" in text else [0.0, 1.0]

        def samples(self) -> list[dict]:
            return [{
                "id": "T1", "text": "桌面上加个 2x2 的日期卡片",
                "intent": "WIDGET_GENERATION",
                "slots": {"grid": "2x2", "host": "桌面", "data": "日期"},
            }]

    model = LocalModelInterpreter(weights=_FakeWeight())
    router = Router(rule=RuleInterpreter(), local_model=model)
    # 「帮我整一个显示日期的小玩意，规格 2x2」：rule 缺 grid 追问 → kNN 命中
    result = router.interpret("帮我整一个显示日期的小玩意，规格 2x2", (), {})
    assert result.layer_used == types.LayerUsed.LOCAL
    assert result.kind == "compiled"
    assert result.instances[0].slots["grid"] == "2x2"
    # host 未在描述中出现 → 丢槽不硬塞
    assert "host" not in result.instances[0].slots


def test_router_short_circuits_oos_clarification() -> None:
    """ADR-022 分流：带 out_of_scope 证据的 clarification 不进本地层（I14）。"""
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter

    class _NeverCalledLocal:
        def interpret(self, *a, **k):
            pytest.fail("越界 clarification 不应进本地层")

    router = Router(rule=RuleInterpreter(), local_model=_NeverCalledLocal())
    oos = router.interpret("帮我总结下这个文档然后放到一个 2x2 的卡片里", (), {})
    assert oos.kind == "clarification"


def test_router_keeps_rule_clarification_when_local_misses() -> None:
    """ADR-022 分流：本地 kNN 未命中 → 返回 rule 原 clarification，不落 cloud。"""
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    RuleInterpreter = _import("services.guardrails.interpreter.rule").RuleInterpreter
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter

    class _MissWeight:
        def embed(self, text: str) -> list[float]:
            return [0.0, 1.0]  # 与样本正交 → 低于阈值

        def samples(self) -> list[dict]:
            return [{
                "id": "T1", "text": "桌面上加个 2x2 的日期卡片",
                "intent": "WIDGET_GENERATION", "slots": {"grid": "2x2"},
            }]

    router = Router(
        rule=RuleInterpreter(),
        local_model=LocalModelInterpreter(weights=_MissWeight()),
    )
    result = router.interpret("帮我在桌面做个显示日期的小组件", (), {})
    assert result.kind == "clarification"
    assert result.layer_used == types.LayerUsed.RULE


def test_router_cloud_fallback_when_all_above_fail() -> None:
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter

    class _AlwaysFail:
        def interpret(self, *a, **k):
            return types.InterpretResult.fallback("stub-fail")

    router = Router(rule=None, local_model=_AlwaysFail())
    result = router.interpret("帮我总结下这个文档然后放到一个 2x2 的卡片里", (), {})
    assert result.layer_used == types.LayerUsed.CLOUD


def test_router_no_rule_goes_local_first() -> None:
    """rule 未注入（测试/降级）→ 本地层直进（原三层链路保持）。"""
    types = _import("services.guardrails.interpreter.types")
    Router = _import("services.guardrails.interpreter.router").InterpreterRouter
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter

    class _FakeWeight:
        def embed(self, text: str) -> list[float]:
            return [1.0, 0.0]

        def samples(self) -> list[dict]:
            return [{
                "id": "T1", "text": "桌面上加个 2x2 的日期卡片",
                "intent": "WIDGET_GENERATION",
                "slots": {"grid": "2x2", "host": "桌面"},
            }]

    router = Router(rule=None, local_model=LocalModelInterpreter(weights=_FakeWeight()))
    result = router.interpret("桌面规格 2x2 放卡片", (), {})
    assert result.layer_used == types.LayerUsed.LOCAL
    assert result.kind == "compiled"


# ---------- 权重校验（podman 卷挂载路径） ----------

def test_weights_missing_fails_closed() -> None:
    """无权重 → Fallback(LAYER_UNAVAILABLE)，禁止 bigram 冒充。"""
    types = _import("services.guardrails.interpreter.types")
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter
    model = LocalModelInterpreter(weights=None, path="/infra/models/slot-tagger/v1")
    result = model.interpret("桌面上加个 2x2 的日期卡片", (), {})
    assert result.kind == "fallback"
    assert result.reason == types.FallbackReason.LAYER_UNAVAILABLE


def test_manifest_sha256_mismatch_fails() -> None:
    """权重文件 hash 与 manifest 不符 → fail-closed，不加载。"""
    loader = _import("services.guardrails.interpreter.weights")
    with pytest.raises(ValueError):
        loader.load_weights("/infra/models/slot-tagger/v1", expect_sha256="0" * 64)


# ---------- ADR-022 真权重冒烟（权重文件在 infra/models/slot-tagger/v1） ----------

def test_real_weights_load_passes_sha256() -> None:
    """真权重到位时 manifest/sha256/样本数全链校验通过；未到位则跳过。"""
    import os

    root = os.path.join("infra", "models", "slot-tagger", "v1")
    if not os.path.isfile(os.path.join(root, "model.onnx")):
        pytest.skip("真权重未就位（环境阻断登记）")
    loader = _import("services.guardrails.interpreter.weights")
    manifest = loader.load_weights(root)
    assert manifest.sample_count == len(loader.load_knn_samples(root))


def test_real_onnx_knn_smoke() -> None:
    """真 ONNX 推理冒烟：同义改写句命中迁移 grid；闲聊句 fallback。"""
    import os

    root = os.path.join("infra", "models", "slot-tagger", "v1")
    if not os.path.isfile(os.path.join(root, "model.onnx")):
        pytest.skip("真权重未就位（环境阻断登记）")
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter
    model = LocalModelInterpreter(path=root)
    hit = model.interpret("帮我整一个能显示天气的小玩意，2x2 的，放主屏", (), {})
    assert hit.kind == "compiled"
    assert hit.layer_used.value == "local"
    assert hit.instances[0].slots["grid"] == "2x2"
    assert hit.confidence >= 0.75
    miss = model.interpret("今天天气怎么样", (), {})
    assert miss.kind == "fallback"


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


def test_local_model_rejects_illegal_grid_and_low_similarity() -> None:
    """ADR-022：非法 grid 槽位丢弃 / 低相似度 → fallback，不硬塞。"""
    types = _import("services.guardrails.interpreter.types")
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter

    class _BadGridSample:
        """grid 999x999 非法枚举 → 丢槽 → GENERATION 无 grid → fallback。"""

        def embed(self, text): return [1.0, 0.0]

        def samples(self):
            return [{
                "id": "T1", "text": "桌面上加个 999x999 的日期卡片",
                "intent": "WIDGET_GENERATION", "slots": {"grid": "999x999"},
            }]

    class _LowSim:
        def embed(self, text): return [0.0, 1.0]  # 与样本正交

        def samples(self):
            return [{
                "id": "T1", "text": "桌面上加个 2x2 的日期卡片",
                "intent": "WIDGET_GENERATION", "slots": {"grid": "2x2"},
            }]

    for weights in (_BadGridSample(), _LowSim()):
        r = LocalModelInterpreter(weights=weights).interpret(
            "桌面上加个 999x999 的日期卡片", (), {})
        assert r.kind == "fallback"
        assert r.layer_used == types.LayerUsed.LOCAL


def test_local_model_no_family_is_fallback() -> None:
    """ADR-022：意图族无样本（WIDGET_CANCEL 族无 delete 样本）→ NO_FAMILY。"""
    types = _import("services.guardrails.interpreter.types")
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter

    class _EmptyCancel:
        def embed(self, text): return [1.0, 0.0]

        def samples(self):
            return [{
                "id": "T1", "text": "桌面上加个 2x2 的日期卡片",
                "intent": "WIDGET_GENERATION", "slots": {"grid": "2x2"},
            }]

    r = LocalModelInterpreter(weights=_EmptyCancel()).interpret(
        "把桌面上的旧卡片取消掉", (), {})
    assert r.kind == "fallback"
    assert r.reason == types.FallbackReason.NO_FAMILY


def test_local_model_modify_without_grid_compiles() -> None:
    """ADR-022：MODIFY 迁移无 grid 允许 compiled（rework 从目标 bundle 继承）。"""
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter

    class _ModifyWeight:
        def embed(self, text): return [1.0, 0.0]

        def samples(self):
            return [{
                "id": "T2", "text": "把日历控件改成 4x4 的",
                "intent": "WIDGET_MODIFY", "slots": {"grid": "4x4"},
            }]

    r = LocalModelInterpreter(weights=_ModifyWeight()).interpret(
        "把日历控件改一下", (), {})
    assert r.kind == "compiled"
    assert r.instances[0].intent_id == "WIDGET_MODIFY"
    assert "grid" not in r.instances[0].slots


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


def test_confidence_nonfinite_is_fallback() -> None:
    """review S6 沿革：非有限向量（NaN/-inf）fail-closed，不绕过阈值。"""
    LocalModelInterpreter = _import("services.guardrails.interpreter.local_model").LocalModelInterpreter
    for value in (float("nan"), float("-inf")):
        class _W:
            def __init__(self, v): self.v = v

            def embed(self, text):
                # 样本向量合法，查询向量非有限 → 查询归一化处 fail-closed
                return [1.0, 0.0] if "样本" in text else [self.v, 1.0]

            def samples(self):
                return [{
                    "id": "T1", "text": "样本文本 桌面上加个 2x2 的日期卡片",
                    "intent": "WIDGET_GENERATION", "slots": {"grid": "2x2"},
                }]

        r = LocalModelInterpreter(weights=_W(value)).interpret(
            "桌面上加个 2x2 的日期卡片", (), {})
        assert r.kind == "fallback", value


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
