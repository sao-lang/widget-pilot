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
    collect_image_assets,
    render_interp_context,
    run_deterministic,
)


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
    """缺 grid → AWAITING_INPUT 追问，不产 interp_context（保持既有 UX）。"""
    result = run_deterministic(
        "桌面上加个卡片显示待办", user_id="u1", session_id="sess",
    )
    assert result["branch"] == "clarification"
    assert "grid" in result["missing_slots"]
    assert result["interp_context"] is None


def test_rejected_out_of_scope() -> None:
    """越界 → rejected，零模型。"""
    result = run_deterministic("今天天气怎么样", user_id="u1", session_id="sess")
    assert result["branch"] == "rejected"
    assert result["interp_context"] is None


def test_fallback_prepares_image_assets_for_llm() -> None:
    """解析不出（主观/外部素材描述）→ llm_fallback 仍准备图片素材（N6）。"""
    att = _Att("a1", kind="image", source_ref="att/a1.png#sha256:" + "a" * 64)
    reader = _Reader({"att/a1.png": _PNG})
    result = run_deterministic(
        "随便做个好看的东西", user_id="u1", session_id="sess",
        attachments=(att,), asset_reader=reader,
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
    assert result["question_kind"] == "target"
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
