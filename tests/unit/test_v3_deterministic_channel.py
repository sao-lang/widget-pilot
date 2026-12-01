"""意图识别 0-LLM 信息准备通道测试（ADR-024 v2 架构）。

一条真实纵向链路：描述+附件 → 解释器四分支 → 信息准备（interp_context）
→ 交主 LLM（编排层拼接 prompt）。通道不产代码、不进沙箱、无返工入口；
确定性成包管线唯一入口是 llm_artifact 物化 sink。
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import cast

from packages.agent_core.types import JsonObject
from services.deterministic.channel import (
    AssetReader,
    collect_image_assets,
    render_interp_context,
    run_deterministic,
)
from services.guardrails.interpreter.local_slm import LocalSlmInterpreter
from services.orchestrator.capabilities import DerivedWriter


@dataclass(frozen=True)
class _Att:
    """工具链视角附件引用（与 tests/support/m08._Att 同构）。"""

    id: str
    kind: str = "image"
    mime: str = "image/png"
    source_ref: str = ""
    insight_ref: str = ""


class _Reader:
    """素材读取替身：ref → 预置字节（带 hash 校验形态）。"""

    def __init__(self, blobs: dict[str, bytes]) -> None:
        self.blobs = blobs

    def get(self, ref: str) -> bytes:
        return self.blobs[ref.partition("#sha256:")[0]]


_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
_WEBP = b"RIFF" + b"0" * 4 + b"WEBP" + b"0" * 8


def _interp_result_for(description: str):
    """走真实解释器（rule 层，零模型）。"""
    from services.guardrails.interpreter.rule import RuleInterpreter

    return RuleInterpreter().interpret(description, (), {})


# ---------- 1. prepared 分支：信息准备交主 LLM ----------

def test_generation_intent_prepares_interp_context() -> None:
    """生成意图命中 → prepared + interp_context（意图/实例/槽位），零模型。"""
    result = run_deterministic(
        "主屏幕放一个 4x2 的任务清单，显示待办", user_id="u1", session_id="sess",
    )
    assert result["branch"] == "prepared"
    ctx = result["interp_context"]
    assert ctx is not None
    assert ctx["task_type"] == "generate"
    assert ctx["intent_id"] == "WIDGET_GENERATION"
    instances = cast(list[JsonObject], ctx["instances"])
    assert len(instances) >= 1
    inst = cast(JsonObject, instances[0])
    assert inst["grid"] == "4x2"
    assert inst["host"] == "主屏幕"
    # 任务简报：诉求分项覆盖生成动词句
    reqs = cast(list[JsonObject], ctx["requirements"])
    assert any("[生成]" in str(r.get("tag", "")) or r.get("tag") == "生成" for r in reqs)
    assert result["generation_path"] == "llm-prepared"


def test_rendered_interp_context_is_data_marked_and_deterministic() -> None:
    """渲染文本带不可信数据标注；同输入两次渲染字节一致。"""
    result = run_deterministic(
        "主屏幕放一个 4x2 的任务清单，显示待办", user_id="u1", session_id="sess",
    )
    ctx = result["interp_context"]
    assert ctx is not None
    t1 = render_interp_context(ctx)
    t2 = render_interp_context(ctx)
    assert t1 == t2
    # 任务简报结构：任务类型 → 规格 → 用户诉求
    assert t1.startswith("任务类型：生成新控件")
    assert "规格：grid=4x2" in t1
    assert "用户诉求" in t1


# ---------- 2. clarification / rejected / fallback ----------

def test_missing_grid_still_clarifies() -> None:
    """缺 grid → LOCAL 路径 SLM 解析 → 缺槽澄清追问（D-6 不推断，保持既有 UX）。"""
    from tests.support.slm import FakeSlmBackend, judge_payload

    slm = LocalSlmInterpreter(
        backend=FakeSlmBackend(
            parse_script=[('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"content":"待办"},'
                          '"missing_slots":["grid"]}],"slots":{"content":"待办"},'
                          '"missing_slots":["grid"]}')],
            judge_script=[judge_payload(1.0, 0.9, 1.0, 0.0)],
        ),
    )
    result = run_deterministic(
        "桌面上加个卡片显示待办", user_id="u1", session_id="sess", slm=slm,
    )
    assert result["branch"] == "clarification"
    assert "grid" in result["missing_slots"]
    assert result["intent_ir"] is not None
    assert result["intent_ir"]["layer_used"] == "LOCAL_SLM"
    assert result["interp_context"] is None


def test_rejected_out_of_scope() -> None:
    """越界（无 SLM 权重时本地层不可用）→ 诚实降级主 LLM 兜底（ADR-032）。"""
    result = run_deterministic("今天天气怎么样", user_id="u1", session_id="sess")
    assert result["branch"] == "llm_fallback"
    assert result["reason"].startswith("LOCAL_LAYER_UN")  # UNCONFIGURED/UNAVAILABLE

    # 有 SLM：通用解析自然产出 OUT_OF_SCOPE → rejected
    from tests.support.slm import FakeSlmBackend, judge_payload

    slm = LocalSlmInterpreter(
        backend=FakeSlmBackend(
            parse_script=[('{"intent":"OUT_OF_SCOPE","instances":[{"slots":{},'
                          '"missing_slots":[]}],"slots":{},"missing_slots":[]}')],
            judge_script=[judge_payload(1.0, 1.0, 1.0, 0.0)],
        ),
    )
    result = run_deterministic("今天天气怎么样", user_id="u1", session_id="sess", slm=slm)
    assert result["branch"] == "rejected"
    assert result["interp_context"] is None


def test_fallback_prepares_image_assets_for_llm() -> None:
    """解析不出（主观/外部素材描述）→ llm_fallback 仍准备图片素材（N6）。"""
    att = _Att("a1", kind="image", source_ref="att/a1.png#sha256:" + "a" * 64)
    reader = _Reader({"att/a1.png": _PNG})
    # ADR-028 目标8：图片未提用途先反问；确认 visual_reference 后 fallback 仍准备素材。
    asked = run_deterministic(
        "随便做个好看的东西", user_id="u1", session_id="sess",
        attachments=(att,), asset_reader=reader,
    )
    assert asked["question_kind"] == "attachment_role"
    result = run_deterministic(
        "随便做个好看的东西", user_id="u1", session_id="sess",
        attachments=(att,), asset_reader=reader,
        clarification_answer='{"a1": "visual_reference"}',
    )
    assert result["branch"] == "llm_fallback"
    ctx = result["interp_context"]
    assert ctx is not None
    assets = cast(JsonObject, ctx["image_assets"])
    assert "a1" in assets
    # 附件清单逐个整理：占位符落在对应附件条目上
    atts = cast(list[JsonObject], ctx["attachments"])
    assert atts and atts[0]["placeholder"] == "{{IMG:a1}}"
    text = render_interp_context(ctx)
    assert "{{IMG:a1}}" in text
    assert "素材已就绪" in text


# ---------- 3. 修改意图定位 ----------

class _TargetStore:
    """bundle 定位窄口替身（list_by_session 协议）。"""

    def __init__(self, bundles: list[dict]) -> None:
        self.bundles = bundles
        self.queries: list[tuple[str, str]] = []

    def list_by_session(self, user_id, session_id, state, limit):
        self.queries.append((user_id, session_id))
        return self.bundles


def _bundles():
    return [
        {
            "bundle_id": "b-existing", "user_id": "u1", "session_id": "sess",
            "state": "GENERATED", "created_at": "2026-11-25T10:02:00+00:00",
            "spec": {"intent": "桌面日历", "grid": "4x2",
                     "layout_slots": [{"slot": "main", "content": "日期网格"}]},
        },
    ]


def test_modify_intent_resolves_target_into_context() -> None:
    """修改意图 → 定位目标 → interp_context.target 带 bundle_id/内容（交 LLM 改）。"""
    store = _TargetStore(_bundles())
    result = run_deterministic(
        "把那个日历改一下", user_id="u1", session_id="sess", target_store=store,
    )
    assert result["branch"] == "prepared"
    ctx = result["interp_context"]
    assert ctx is not None
    assert ctx["task_type"] == "modify"
    target = ctx["target"]
    assert isinstance(target, dict)
    assert target["bundle_id"] == "b-existing"
    text = render_interp_context(ctx)
    assert "任务类型：修改已有控件" in text
    assert "b-existing" in text
    assert "完整新版 TSX" in text
    assert store.queries == [("u1", "sess")]


def test_modify_intent_ambiguous_returns_choices() -> None:
    """by_host 多候选歧义 → clarification(target) + target_choices 精准反问（S28）。"""
    bundles = [
        {**_bundles()[0], "bundle_id": "b1", "created_at": "2026-11-25T10:01:00+00:00"},
        {**_bundles()[0], "bundle_id": "b2", "created_at": "2026-11-25T10:02:00+00:00"},
    ]
    store = _TargetStore(bundles)
    result = run_deterministic(
        "把桌面那个日历改一下", user_id="u1", session_id="sess", target_store=store,
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "target_choice"  # ADR-032：多候选 → target_choice
    assert result["target_choices"] is not None
    assert len(result["target_choices"]) == 2


def test_modify_intent_without_bundles_asks_target() -> None:
    """会话内无 bundle → clarification(target)，不硬造修改。"""
    store = _TargetStore([])
    result = run_deterministic(
        "把那个日历改一下", user_id="u1", session_id="sess", target_store=store,
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "target"
    assert "target_bundle" in result["missing_slots"]


def test_cancel_intent_short_circuits_without_generation() -> None:
    """取消意图 → clarification(cancel)，不产 interp_context、不生成。"""
    result = run_deterministic(
        "取消刚才的日期显示", user_id="u1", session_id="sess",
        target_store=_TargetStore(_bundles()),
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "cancel"
    assert result["interp_context"] is None


# ---------- 4. 会话查询 ----------

def test_session_query_returns_items_without_generation() -> None:
    """「查一下已有哪些widget」→ clarification(session_query) + 列表，零生成。"""
    class _Query:
        def list_session_widgets(
            self, user_id: str, session_id: str, limit: int
        ) -> list[JsonObject]:
            return [{"bundle_id": "w1", "grid": "2x2"}]

    result = run_deterministic(
        "查一下本会话已有哪些widget", user_id="u1", session_id="sess",
        session_query=_Query(),
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "session_query"
    assert result["session_items"] == [{"bundle_id": "w1", "grid": "2x2"}]


# ---------- 5. 图片素材收集（N3 图片类单一入口） ----------

def test_collect_image_assets_reads_original_and_derived() -> None:
    """原始图片附件 + 派生图片 ref 都进素材表；非图片/读失败跳过。"""
    att = _Att("a1", kind="image", source_ref="att/a1.png#sha256:" + "a" * 64)
    csv_att = _Att("a2", kind="text", mime="text/csv", source_ref="att/a2.csv#sha256:" + "b" * 64)
    assets = collect_image_assets(
        (att, csv_att),
        {"frame_at": "derived/f.webp#sha256:" + "c" * 64},
        _Reader({"att/a1.png": _PNG, "derived/f.webp": _WEBP}),
    )
    assert set(assets) == {"a1", "frame_at-derived"}
    assert assets["a1"].startswith("data:image/png;base64,")
    assert assets["frame_at-derived"].startswith("data:image/webp;base64,")


def test_collect_image_assets_skips_oversize_and_bad_magic() -> None:
    """超大（>64KB）与 magic bytes 不匹配的一律跳过（诚实降级，不炸产物）。"""
    att = _Att("big", kind="image", source_ref="att/big.png#sha256:" + "a" * 64)
    bad = _Att("bad", kind="image", source_ref="att/bad.png#sha256:" + "b" * 64)
    reader = _Reader({"att/big.png": _PNG + b"x" * (64 * 1024),
                      "att/bad.png": b"<script>alert(1)</script>"})
    assets = collect_image_assets((att, bad), None, reader)
    assert assets == {}


def test_collect_image_assets_caps_count() -> None:
    """素材总数封顶 MAX_IMAGE_ASSETS（prompt/sink 双侧都可控）。"""
    from services.deterministic.channel import MAX_IMAGE_ASSETS

    atts = tuple(
        _Att(f"a{i}", kind="image", source_ref=f"att/a{i}.png#sha256:" + "a" * 64)
        for i in range(MAX_IMAGE_ASSETS + 2)
    )
    blobs = {f"att/a{i}.png": _PNG for i in range(MAX_IMAGE_ASSETS + 2)}
    assets = collect_image_assets(atts, None, _Reader(blobs))
    assert len(assets) == MAX_IMAGE_ASSETS


# ---------- 5b. 视频片段素材收集（ADR-033 {{VIDEO:}} 单一事实源） ----------

_WEBM = b"\x1a\x45\xdf\xa3" + b"0" * 32


def test_collect_video_assets_reads_derived_clips() -> None:
    """clip 派生 ref → 素材名取 key 去扩展名；图片/文本 ref 不进视频素材表。"""
    from services.deterministic.channel import collect_video_assets

    assets = collect_video_assets(
        {
            "clip.webm": "derived/clip.webm#sha256:" + "a" * 64,
            "f.webp": "derived/f.webp#sha256:" + "b" * 64,
        },
        _Reader({"derived/clip.webm": _WEBM, "derived/f.webp": _WEBP}),
    )
    assert set(assets) == {"clip"}
    assert assets["clip"].startswith("data:video/webm;base64,")


def test_collect_video_assets_skips_oversize_and_bad_magic() -> None:
    """超大（>2MB）与 magic bytes 不匹配的跳过；原始 mp4 整段（>2MB）天然排除。"""
    from services.deterministic.channel import collect_video_assets

    assets = collect_video_assets(
        {
            "big.webm": "derived/big.webm#sha256:" + "a" * 64,
            "bad.webm": "derived/bad.webm#sha256:" + "b" * 64,
        },
        _Reader({
            "derived/big.webm": _WEBM + b"x" * (2 * 1024 * 1024),
            "derived/bad.webm": b"<script>alert(1)</script>",
        }),
    )
    assert assets == {}


def test_collect_video_assets_caps_count_and_bad_reader() -> None:
    """片段数封顶 MAX_VIDEO_ASSETS；reader 为 None 诚实返回空表。"""
    from services.deterministic.channel import MAX_VIDEO_ASSETS, collect_video_assets

    refs = {
        f"clip{i}.webm": f"derived/clip{i}.webm#sha256:" + "a" * 64
        for i in range(MAX_VIDEO_ASSETS + 2)
    }
    blobs = {
        f"derived/clip{i}.webm": _WEBM for i in range(MAX_VIDEO_ASSETS + 2)
    }
    assets = collect_video_assets(refs, _Reader(blobs))
    assert len(assets) == MAX_VIDEO_ASSETS
    assert collect_video_assets(refs, None) == {}


# ---------- 6. spec_contract：物化管线仍需的纯函数 ----------

def test_spec_contract_validates_and_builds_manifest() -> None:
    """assert_valid_spec 过真 schema；build_manifest 的 spec_hash/grid 与 spec 一致。"""
    from services.deterministic.spec_contract import assert_valid_spec, build_manifest
    from services.orchestrator.llm_artifact import build_minimal_llm_spec

    tsx = (
        'import React from "react";\n'
        "export default function Widget(props) {\n"
        '  return <div>{String(props.data ?? "")}</div>;\n'
        "}\n"
    )
    spec = build_minimal_llm_spec("做一个2x2卡片", "2x2", tsx)
    assert_valid_spec(spec)
    manifest = build_manifest(spec, recipe_id="llm-primary")
    assert manifest["grid"] == "2x2"
    assert manifest["model"] == "deterministic"


# ---------- ADR-024 v2 修改场景：目标控件当前 TSX 进任务简报 ----------

def test_modify_target_carries_current_tsx_and_restored_assets() -> None:
    """修改已有控件：简报必须带旧版 TSX（data URL 还原成占位符并回灌素材表）。"""
    from services.deterministic.channel import render_interp_context, run_deterministic

    png_url = "data:image/png;base64," + base64.b64encode(_PNG).decode()
    old_tsx = (
        'import React from "react";\n'
        'const banner = "{{IMG:restore-1}}";\n'
        f'const legacy = "{png_url}";\n'
        "export default function Widget() { return <div>{banner}{legacy}</div>; }\n"
    )
    bundles = [{
        **_bundles()[0],
        "bundle_id": "b-old",
        "source": {"path": "widget.tsx", "content_ref": "code/s/widget.tsx#sha256:" + "d" * 64},
        "spec": {"intent": "任务清单", "grid": "4x2", "capabilities": ["static_data"]},
    }]

    class _Reader:
        def get(self, ref: str) -> bytes:
            assert ref.startswith("code/s/widget.tsx#sha256:")
            return old_tsx.encode("utf-8")

    result = run_deterministic(
        "把那个任务清单的标题改大一点",
        user_id="u1", session_id="sess",
        target_store=_TargetStore(bundles),
        asset_reader=_Reader(),
    )
    assert result["branch"] == "prepared"
    ctx = cast(JsonObject, result["interp_context"])
    assert ctx["task_type"] == "modify"

    # 旧版 data URL 被还原成 restore 占位符；还原出的素材进 image_assets
    # （物化时替换回像素——修改后图片不丢）。
    assets = cast(JsonObject, ctx["image_assets"])
    assert "restore-1" in assets
    assert assets["restore-1"] == png_url

    target = cast(JsonObject, ctx["target"])
    assert "{{IMG:restore-1}}" in str(target["tsx"])
    assert png_url not in str(target["tsx"])  # base64 不进 prompt

    text = render_interp_context(ctx)
    assert "当前 TSX 源码" in text
    assert "整体重写" in text and "原样保留" in text
    assert "不要删除、不要编造 data URL" in text


def test_modify_target_without_readable_source_degrades_honestly() -> None:
    """源码读不到（无 reader/读失败）：简报如实标注按摘要重写，不编造源码。"""
    from services.deterministic.channel import render_interp_context, run_deterministic

    bundles = [{
        **_bundles()[0],
        "bundle_id": "b-nosrc",
        "source": {"content_ref": "code/s/widget.tsx#sha256:" + "e" * 64},
        "spec": {"intent": "时钟", "grid": "2x2"},
    }]

    class _Boom:
        def get(self, ref: str) -> bytes:
            raise RuntimeError("object store unavailable")

    for reader in (None, _Boom()):
        result = run_deterministic(
            "把那个时钟改成 24 小时制",
            user_id="u1", session_id="sess",
            target_store=_TargetStore(bundles),
            asset_reader=reader,
        )
        ctx = cast(JsonObject, result["interp_context"])
        target = cast(JsonObject, ctx["target"])
        assert target["tsx"] == ""
        text = render_interp_context(ctx)
        assert "当前源码不可读" in text
        assert "```tsx" not in text


def _register_readonly_tools(blob: bytes) -> None:
    """测试专用：幂等注册只读附件工具（REGISTRY 冻结时先解冻）。"""
    from packages.agent_core.tools.registry import unfreeze_registry
    from services.orchestrator.capabilities import register_capabilities

    unfreeze_registry()
    register_capabilities(
        # cast 仅静态满足 DerivedWriter 端口，运行时仍是同一个 lambda。
        derived_writer=cast(DerivedWriter, lambda k, n, d: f"derived/{n}#sha256:{'b' * 64}"),
        blob_reader=lambda ref: blob,
    )


# ---------- 审计批次：7 类特殊场景行为锁定 ----------

def test_cancel_variants_route_to_cancel_clarification() -> None:
    """裸取消/先别做了/撤销刚才的修改 → 确定性取消反问（绝不进生成简报）。"""
    for desc in ("取消", "先别做了，改天再说", "撤销刚才的修改"):
        result = run_deterministic(desc, user_id="u1", session_id="sess")
        assert result["branch"] == "clarification", (desc, result["branch"])
        assert result["question_kind"] == "cancel", (desc, result["question_kind"])
        assert result["interp_context"] is None


def test_compound_cancel_then_generate_routes_to_generation() -> None:
    """「取消刚才那个，然后做一个 2x2 时钟」→ 生成路径（取消从句不翻主句，S3）。

    ADR-028 目标9：本地抽取层取代 kNN——GLiNER 抽不出该复合句槽位时诚实
    落 llm_fallback（信息准备仍交主 LLM 生成）；S3 不变量=绝不判取消编译。
    """
    result = run_deterministic("取消刚才那个，然后做一个 2x2 时钟", user_id="u1", session_id="sess")
    assert result["branch"] in ("prepared", "llm_fallback")
    ctx = cast(JsonObject, result["interp_context"])
    assert ctx["task_type"] == "generate"
    reqs = cast(list[JsonObject], ctx["requirements"])
    assert any("取消" in str(r.get("text", "")) for r in reqs)  # 取消诉求留痕


def test_cancel_button_is_not_a_cancel_intent() -> None:
    """「把取消按钮改成红色」的"取消"是控件特征——不翻取消意图。"""
    from services.guardrails.interpreter.rule import RuleInterpreter

    result = RuleInterpreter().interpret("把取消按钮改成红色", (), {})
    assert not (result.instances and result.instances[0].intent_id == "WIDGET_CANCEL")


def test_text_css_json_attachments_get_semantic_purpose_and_parse() -> None:
    """CSS/JSON 附件：mime 语义用途 + text.parse 正常解析（不再 degraded）。"""
    from packages.agent_core.tools.invoke import load as load_capability

    _register_readonly_tools(b".card { background: #eef; }")

    class _Att:
        def __init__(self, aid: str, mime: str) -> None:
            self.id, self.kind, self.mime = aid, "text", mime
            self.source_ref = f"att/f.{aid}#sha256:{'a' * 64}"
            self.insight_ref = ""

    # ADR-028 目标8：CSS 附件角色必澄清——先反问（sniffed 先验 style_reference），
    # 确认后进 prepared，parse 输出不降级。
    asked = run_deterministic(
        "按我上传的样式文件做一个 2x2 天气卡片，风格照着文件来",
        user_id="u1", session_id="sess", load_fn=load_capability,
        attachments=(_Att("css1", "text/css"),),
    )
    assert asked["question_kind"] == "attachment_role"
    # cast 仅静态收窄 Optional/JsonValue；运行时结果与断言不变。
    choices = cast(list[dict[str, object]], asked["target_choices"])
    assert choices[0]["sniffed_role"] == "style_reference"
    result = run_deterministic(
        "按我上传的样式文件做一个 2x2 天气卡片，风格照着文件来",
        user_id="u1", session_id="sess", load_fn=load_capability,
        attachments=(_Att("css1", "text/css"),),
        clarification_answer='{"css1": "style_reference"}',
    )
    ctx = cast(JsonObject, result["interp_context"])
    att = cast(JsonObject, (cast(list[JsonObject], ctx["attachments"]))[0])
    assert "样式" in str(att["purpose"])
    outputs = cast(list[object], att["outputs"])
    assert outputs and '"degraded": true' not in str(outputs[0]), "text.parse 不得降级"


def test_oversize_image_gets_honest_note() -> None:
    """图片超尺寸未能内联 → 简报如实标注（沙箱无网络，禁止编造 data URL）。"""

    class _Img:
        def __init__(self) -> None:
            self.id, self.kind, self.mime = "big1", "image", "image/png"
            self.source_ref = f"att/huge.png#sha256:{'a' * 64}"
            self.insight_ref = ""

    result = run_deterministic(
        "用这张图作为 2x2 卡片底图", user_id="u1", session_id="sess",
        attachments=(_Img(),),
        # cast 仅静态满足 AssetReader 端口，运行时仍是同一个 lambda。
        asset_reader=cast(AssetReader, lambda ref: b"\x89PNG" + b"x" * 100_000),
        clarification_answer='{"big1": "visual_reference"}',
    )
    ctx = cast(JsonObject, result["interp_context"])
    att = cast(JsonObject, (cast(list[JsonObject], ctx["attachments"]))[0])
    assert att["placeholder"] == ""
    assert "未能内联" in str(att["note"]) and "不要编造" in str(att["note"])
    text = render_interp_context(ctx)
    assert "无法以此出像素" in text


def test_ordinal_image_purposes_assigned() -> None:
    """「用第一张图做底图，第二张图放头像」→ 序数用途逐图落位。"""
    class _Img:
        def __init__(self, aid: str) -> None:
            self.id, self.kind, self.mime = aid, "image", "image/png"
            self.source_ref = ""
            self.insight_ref = ""

    result = run_deterministic(
        "用第一张图做底图，第二张图放头像，做一个 4x2 个人卡片",
        user_id="u1", session_id="sess", attachments=(_Img("p1"), _Img("p2")),
    )
    ctx = cast(JsonObject, result["interp_context"])
    purposes = {
        a["id"]: a["purpose"]
        for a in cast(list[JsonObject], ctx["attachments"])
    }
    assert purposes["p1"] == "底图" and purposes["p2"] == "头像"


def test_spec_grid_backfilled_from_text_attachment() -> None:
    """规格写在文本附件里（default_grid: 2x2）→ 缺 grid 先回填，不再追问。"""
    from packages.agent_core.tools.invoke import load as load_capability

    spec = "控件类型: 时钟\n默认规格(default grid): 2x2\n功能: 24小时制、星期、倒计时".encode()
    _register_readonly_tools(spec)

    class _Att:
        def __init__(self) -> None:
            self.id, self.kind, self.mime = "spec1", "text", "text/plain"
            self.source_ref = f"att/spec.txt#sha256:{'a' * 64}"
            self.insight_ref = ""

    result = run_deterministic(
        "按我上传的说明文件做一个控件，都按文件里的来",
        user_id="u1", session_id="sess", load_fn=load_capability,
        attachments=(_Att(),),
        clarification_answer='{"spec1": "config"}',
    )
    assert result["branch"] == "prepared", "角色确认后规格回填放行（不再追问 grid）"
    ctx = cast(JsonObject, result["interp_context"])
    inst = cast(JsonObject, (cast(list[JsonObject], ctx["instances"]))[0])
    assert inst["grid"] == "2x2"


def test_data_row_grid_literal_does_not_hijack_intent() -> None:
    """附件数据行里恰好出现 "4x4"（无规格语境词）→ 不得回填，照常追问。"""
    from packages.agent_core.tools.invoke import load as load_capability

    _register_readonly_tools(b"4x4,10\n2x2,8\n")

    class _Att:
        def __init__(self) -> None:
            self.id, self.kind, self.mime = "d1", "text", "text/plain"
            self.source_ref = f"att/d.txt#sha256:{'a' * 64}"
            self.insight_ref = ""

    result = run_deterministic(
        "用上传的数据做一个折线图控件", user_id="u1", session_id="sess",
        load_fn=load_capability, attachments=(_Att(),),
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "slot"


def test_modify_all_scope_word_asks_instead_of_silent_single() -> None:
    """「把两个日历都改成 4x4」→ 多目标 SLM 解析 MODIFY_MULTI → 诚实反问（不静默只改一个）。"""
    from tests.support.slm import FakeSlmBackend, judge_payload

    slm = LocalSlmInterpreter(
        backend=FakeSlmBackend(
            parse_script=[('{"intent":"MODIFY_MULTI","instances":[{"slots":{"grid":"4x4"},'
                          '"missing_slots":[]},{"slots":{"grid":"4x4"},'
                          '"missing_slots":[]}],"slots":{"grid":"4x4"},'
                          '"missing_slots":[],"target_ref":{"target":"两个日历"}}')],
            judge_script=[judge_payload(1.0, 0.9, 1.0, 0.0)],
        ),
    )
    bundles = [
        {"bundle_id": "b1", "created_at": "2026-11-28T10:00:00", "spec": {"intent": "日历", "grid": "2x2"}},
        {"bundle_id": "b2", "created_at": "2026-11-28T11:00:00", "spec": {"intent": "日历", "grid": "3x3"}},
    ]
    result = run_deterministic(
        "把两个日历都改成 4x4", user_id="u1", session_id="sess",
        target_store=_TargetStore(bundles), slm=slm,
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "target_choice"  # ADR-032：多候选 → target_choice
    assert result["target_choices"] and len(result["target_choices"]) == 2
