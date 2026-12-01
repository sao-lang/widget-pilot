"""v3 能力驱动的附件规划器 TDD（ADR-014 33 能力 + ADR-013（原 ADR-016 已合并））。

用户诉求：
- 解释器根据复杂描述决定「调哪个能力、到什么深度」，不是只认 4 个 legacy 函数
- 能力目录来自 REGISTRY（与 LLM tools 同一套，渐进式披露 L0→L1→L2）
- 一个附件可多步工具链（视频第3秒帧→裁剪、OCR+取帧等）
- 参数从描述解析（第xx秒、坐标、CSV字段）
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from packages.agent_core.tools.registry import (
    REGISTRY,
    unfreeze_registry,
)
from services.orchestrator.capabilities import register_capabilities


@pytest.fixture(autouse=True)
def _register_caps():
    """每个测试前注册 33 能力（与生产 deps 装配一致）。"""
    class _Writer:
        def put_derived(self, source_key: str, name: str, data: bytes) -> str:
            return "derived/" + name + "#sha256:" + "b" * 64

    unfreeze_registry()
    REGISTRY.clear()
    register_capabilities(include_code_exec=False, derived_writer=_Writer())
    yield
    unfreeze_registry()


@dataclass(frozen=True)
class _Att:
    id: str
    kind: str
    role: str = ""
    mime: str = ""
    insight_ref: str = ""
    source_ref: str = "att/demo/original#sha256:" + "a" * 64


def _import(name):
    import importlib
    return importlib.import_module(name)


# ---------- 能力目录：与 LLM tools 同一套 REGISTRY ----------

def test_catalog_comes_from_registry_not_hardcoded() -> None:
    """规划器的能力目录必须来自 REGISTRY（33 个），不是自造 4 个函数。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    catalog = planner.attachment_catalog()
    ids = {c["id"] for c in catalog}
    assert "tool.video.frame_at" in ids
    assert "tool.image.crop" in ids
    assert "tool.csv.filter" in ids
    assert "tool.text.parse" in ids
    assert len(ids) >= 20  # 33 能力中 24 个是附件相关，其余是 code/recipe


def test_catalog_is_l0_progressive_disclosure() -> None:
    """L0 只含 id/kind/brief/cost_hint，不泄漏 schema/handler。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    for c in planner.attachment_catalog():
        assert set(c.keys()) <= {"id", "kind", "brief", "cost_hint"}
        assert "args_schema" not in c and "handler" not in c


def test_l1_detail_on_demand() -> None:
    """L1 按需取真实 schema——渐进式披露，不全量下发。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    detail = planner.capability_schema("tool.video.frame_at")
    assert "args_schema" in detail
    props = detail["args_schema"]["properties"]
    assert "at_seconds" in props and "source_ref" in props


# ---------- 描述 → 工具链（多步 + 参数） ----------

def test_frame_at_from_description() -> None:
    """「视频第 3.5 秒的帧」→ frame_at(at_seconds=3.5)。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment(
        "用视频第 3.5 秒的帧做 2x2 卡片背景",
        (_Att("a1", "video", mime="video/mp4"),),
    )
    steps = plan.steps
    assert any(s.capability_id == "tool.video.frame_at" for s in steps)
    step = next(s for s in steps if s.capability_id == "tool.video.frame_at")
    assert step.args["at_seconds"] == 3.5


def test_frame_at_then_crop_chain() -> None:
    """「第5秒的帧裁出中间区域」→ frame_at 进链；crop 不进 0-LLM 链
    （bbox 无法从文本解析，交给主 LLM 的 L2 工具调用带真实坐标）。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment(
        "取视频第 5 秒的帧，裁出中间区域做背景",
        (_Att("a1", "video"),),
    )
    ids = [s.capability_id for s in plan.steps]
    assert ids == ["tool.video.frame_at", "tool.video.probe"]  # 信号步骤 + 默认基础解析
    assert all(s.capability_id != "tool.image.crop" for s in plan.steps)


def test_csv_field_filter_from_description() -> None:
    """「按 CSV 的 date 列筛选 2026 的行」→ csv.filter(field=date, value=2026)。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment(
        "用 CSV 里 date 列等于 2026 的行做 4x4 清单",
        (_Att("a1", "text", role="data_source", mime="text/csv"),),
    )
    filt = next((s for s in plan.steps if s.capability_id == "tool.csv.filter"), None)
    assert filt is not None
    assert filt.args["field"] == "date"
    assert "2026" in str(filt.args["value"])


def test_multi_tool_ocr_plus_frame() -> None:
    """「视频取帧并识别文字」→ frames_ocr 一步覆盖（不是只挑第一个）。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment(
        "把视频第 2 秒和第 4 秒的画面文字显示出来",
        (_Att("a1", "video"),),
    )
    ids = [s.capability_id for s in plan.steps]
    assert "tool.video.frames_ocr" in ids or "tool.video.frame_at" in ids
    assert len(ids) >= 1


def test_unmentioned_attachment_gets_default_parse() -> None:
    """附件在场但描述未提及用途 → 默认基础解析兜底（信息完整性，ADR-024 v2）。

    主 LLM 需要知道附件里有什么（尺寸/主色/文本），不能因描述没提就丢信息。
    """
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment(
        "桌面上加个 2x2 的日期卡片",
        (_Att("a1", "image"),),
    )
    assert [s.capability_id for s in plan.steps] == ["tool.image.inspect"]


# ---------- 执行：走 LOAD_CAPABILITY 协议 ----------

def test_execute_builds_decision_and_calls_gateway() -> None:
    """L2 执行必须构造 Decision 走 invoke.load（与 LLM tools 同一入口）。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    seen = []

    def fake_load(decision):
        seen.append(decision)
        return '{"ok":true,"derived_refs":{"frame_at_3.5.webp":"k#sha256:abc"}}'

    plan = planner.plan_attachment(
        "用视频第 3.5 秒的帧做背景",
        (_Att("a1", "video"),),
    )
    result = planner.execute_chain(plan, load_fn=fake_load, surface="generation")
    assert seen and seen[0].capability_id == "tool.video.frame_at"
    assert seen[0].level == 2
    assert seen[0].surface == "generation"
    assert result.ok


def test_execute_unknown_capability_fails_closed() -> None:
    planner = _import("services.guardrails.interpreter.capability_planner")
    step = planner.ToolStep("tool.not_registered", {}, "a1")
    with pytest.raises(ValueError):
        planner.execute_chain(planner.AttachmentPlan((step,)), load_fn=lambda d: "{}")


# ---------- ADR-024 修复包：前缀表/kind_allowed/参数解析/降级护栏 ----------

def test_vision_tools_excluded_from_zero_llm_catalog() -> None:
    """tool.vision.*（云端视觉模型）不进 0-LLM 附件目录与信号（零模型纪律）。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    ids = {c["id"] for c in planner.attachment_catalog()}
    assert ids and all(not i.startswith("tool.vision.") for i in ids)
    plan = planner.plan_attachment("定位图片里的按钮位置", (_Att("a1", "image"),))
    assert all(s.capability_id != "tool.vision.locate" for s in plan.steps)


def test_csv_filter_op_parsed_from_description() -> None:
    """「筛选 date 列等于 2026」→ op=eq；比较符是必填参数（此前必然 INPUT_INVALID）。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment("筛选 date 列等于 2026 的数据", (_Att("a2", "csv"),))
    steps = {s.capability_id: s.args for s in plan.steps}
    assert steps["tool.csv.filter"]["op"] == "eq"
    assert steps["tool.csv.filter"]["field"] == "date"
    assert steps["tool.csv.filter"]["value"] == "2026"


def test_csv_filter_without_op_not_planned() -> None:
    """描述里解析不出比较符 → 不规划 csv.filter（必然失败的步骤不进链）。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment("按 date 列给我整理一下", (_Att("a3", "csv"),))
    assert all(s.capability_id != "tool.csv.filter" for s in plan.steps)


def test_video_clip_span_parsed() -> None:
    """「截取第 1 到 2 秒的片段做循环背景」→ clip(start_s=1.0, end_s=2.0, loop=True)。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment(
        "截取我视频第 1 到 2 秒的片段做循环背景，做一个 2x2 背景卡片",
        (_Att("a4", "video"),),
    )
    clip = [s for s in plan.steps if s.capability_id == "tool.video.clip"]
    assert clip and clip[0].args["start_s"] == 1.0 and clip[0].args["end_s"] == 2.0
    assert clip[0].args["loop"] is True


def test_video_clip_play_count_parsed() -> None:
    """ADR-033：「最多播 3 次」→ play_count=3；无次数语义时不写该键。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment(
        "截取我视频第 1 到 2 秒的片段做循环播放的背景，最多播 3 次",
        (_Att("a7", "video"),),
    )
    clip = [s for s in plan.steps if s.capability_id == "tool.video.clip"]
    assert clip and clip[0].args["play_count"] == 3 and clip[0].args["loop"] is True
    plan2 = planner.plan_attachment(
        "截取我视频第 1 秒到 2 秒的片段做背景", (_Att("a8", "video"),),
    )
    clip2 = [s for s in plan2.steps if s.capability_id == "tool.video.clip"]
    assert clip2 and "loop" not in clip2[0].args and "play_count" not in clip2[0].args


def test_csv_select_and_sort_args_parsed() -> None:
    """「只要 name 和 age 列」→ fields 元组；「从大到小」→ descending=True。"""
    planner = _import("services.guardrails.interpreter.capability_planner")
    plan = planner.plan_attachment("只要 name 和 age 列做一个表格", (_Att("a5", "csv"),))
    sel = [s for s in plan.steps if s.capability_id == "tool.csv.select"]
    assert sel and sel[0].args["fields"] == ("name", "age")
    plan2 = planner.plan_attachment("按 date 列从大到小排序", (_Att("a6", "csv"),))
    srt = [s for s in plan2.steps if s.capability_id == "tool.csv.sort"]
    assert srt and srt[0].args["descending"] is True


def test_execute_chain_degrades_per_step_instead_of_bubbling() -> None:
    """单步工具抛错 → 结构化 degraded 输出，异常不冒泡拖垮整链（§6.2-3）。"""
    planner = _import("services.guardrails.interpreter.capability_planner")

    class _Boom:
        def __call__(self, decision):
            if decision.capability_id == "tool.video.frame_at":
                raise RuntimeError("simulated tool crash")
            return '{"handler":"tool.video.probe","extracted":{"duration_s":12}}'

    plan = planner.AttachmentPlan((
        planner.ToolStep("tool.video.frame_at", {"at_seconds": 1.0}, "a1"),
        planner.ToolStep("tool.video.probe", {}, "a1"),
    ))
    result = planner.execute_chain(plan, load_fn=_Boom())
    assert result.ok
    assert len(result.outputs) == 2
    assert '"degraded": true' in result.outputs[0]
    assert "duration_s" in result.outputs[1]
    assert "degraded_steps=1" in result.reason
