"""意图识别 0-LLM 通道（v2 架构）：解释 → 附件工具链 → 信息准备 → 交主 LLM。

分支统一返回 dict（内部通道结果，不进公共 JSON Schema）：
- prepared      : 解释成功 → 产出 interp_context（结构化生成上下文：意图、槽位、
                  附件工具链结果、图片素材占位符、修改目标），交回编排层拼接
                  prompt 由主 LLM 生成代码。本通道**不产代码、不进沙箱、不返工**。
- clarification : 缺槽位/目标歧义/取消/会话查询 → 追问（question_kind + missing_slots）
- rejected      : 越界/拒绝/附件不安全 → FAILED，零模型
- llm_fallback  : 解释器解析不出 → 仍做附件素材准备（图片占位符），交 run() 主 LLM

依赖窄口注入：目标定位 store（修改意图查会话内 widget）、素材读取（图片进
widget 的唯一通道——沙箱 --network none，data URL 占位符由 llm_artifact 物化时
确定性替换）、会话查询（列出本会话已生成 widget）。
本模块零云端模型调用。
"""
from __future__ import annotations

import base64
import logging
import re
from typing import Protocol, TypedDict, cast

from packages.agent_core.types import JsonObject, JsonValue
from services.guardrails.interpreter.local_model import LocalModelInterpreter
from services.guardrails.interpreter.router import InterpreterRouter
from services.guardrails.interpreter.rule import RuleInterpreter
from services.guardrails.interpreter.types import InterpretResult

__all__ = [
    "ChannelResult",
    "collect_image_assets",
    "render_interp_context",
    "run_deterministic",
]

logger = logging.getLogger(__name__)

MAX_INTERP_CHARS = 6000
"""interp_context 渲染文本硬上限（超长尾部截断，保护 prompt 预算）。"""

MAX_IMAGE_ASSETS = 4
_MAX_INLINE_IMAGE_BYTES = 64 * 1024
_IMAGE_SUFFIX_MIME = {".webp": "webp", ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"}
_SAFE_ASSET_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


class ChannelResult(TypedDict):
    """确定性通道内部结果（不进公共 JSON Schema；字段集确定，禁 Any）。

    所有键恒由 run_deterministic 的 base 填充（缺失值以 None 占位），
    故为 required 键——访问方无需 KeyError 防护。
    """

    branch: str
    interp_context: JsonObject | None
    missing_slots: list[str]
    question_kind: str
    generation_path: str
    reason: str
    target_choices: list[JsonObject] | None
    session_items: list[JsonObject] | None


class TargetStore(Protocol):
    """修改定位所需的窄端口（生产 = PgBundleStore，测试 = 内存替身）。"""

    def list_by_session(
        self, user_id: str, session_id: str, state: str | None, limit: int
    ) -> list[JsonObject]: ...


class AssetReader(Protocol):
    """素材读取窄端口（生产 = S3EvidenceStore，按 ref 读原始字节）。"""

    def get(self, ref: str) -> bytes: ...


def _branch_from(result: InterpretResult) -> str:
    """把解释器 kind 细分到四分支。"""
    if result.kind == "compiled":
        return "prepared"
    if result.kind == "fallback":
        return "llm_fallback"
    # clarification 三分：越界证据 → rejected；缺 intent 且无越界 → llm_fallback；其余 → 追问
    if any(str(e).startswith("out_of_scope") for e in result.evidence):
        return "rejected"
    if "intent" in result.missing_slots:
        return "llm_fallback"
    return "clarification"


# v2fix 第5组：纯查询意图识别（零模型）。只识别明确的"列出/查一下"句式，
# 且不含生成动词，避免把"查完再做个widget"误判为纯查询。
_SESSION_QUERY_PATTERN = re.compile(
    r"(?:查一下|查查|列出|看看|给我看|显示一下).{0,20}(?:widget|控件|组件|小组件)"
    r"|(?:哪些|已有|生成过).{0,8}(?:widget|控件|组件|小组件)"
    r"|(?:widget|控件).{0,8}(?:有哪些|生成了哪些|有哪些)"
)


def _is_session_query(description: str) -> bool:
    from services.guardrails.constants import WIDGET_GENERATION_PATTERNS
    if not _SESSION_QUERY_PATTERN.search(description):
        return False
    # 查询句里的「生成了哪些widget」会被生成动词正则命中，属明确查询语境，
    # 先排除这类"生成了哪些/生成过"问法再判生成动词。
    query_only = re.sub(r"生成了哪些|生成过哪些|有哪些", "", description)
    return not any(re.search(p, query_only, re.IGNORECASE) for p in WIDGET_GENERATION_PATTERNS)


def _safe_name(raw: str) -> str:
    return _SAFE_ASSET_NAME.sub("_", raw).strip("._-") or "asset"


def _image_mime(data: bytes) -> str:
    """MIME 以 magic bytes 为准（后缀可能不准），不匹配返回空串。"""
    if data.startswith(b"\x89PNG"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    return ""


def _read_image(reader: AssetReader | None, ref: str) -> str | None:
    """ref → data URL；超大/非图片/读失败一律 None（诚实降级，不阻断）。"""
    if reader is None or not isinstance(ref, str) or "#sha256:" not in ref:
        return None
    try:
        raw = reader.get(ref)
    except Exception:  # noqa: BLE001 - 素材读失败降级纯文本，不阻断生成
        return None
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        return None
    data = bytes(raw)
    if not data or len(data) > _MAX_INLINE_IMAGE_BYTES:
        return None
    mime = _image_mime(data)
    if not mime:
        return None
    return f"data:image/{mime};base64," + base64.b64encode(data).decode()


def collect_image_assets(
    attachments: tuple,
    derived_refs: object,
    reader: AssetReader | None,
) -> dict[str, str]:
    """附件原始图片 + 派生图片 ref → {素材名: data URL}（占位符替换的单一事实源）。

    沙箱 --network none，data URL 是唯一可出像素的形态；图片本身不进 prompt
    （体积不可控），进 prompt 的是占位符 ``{{IMG:名字}}``——主 LLM 把占位符写进
    TSX，llm_artifact 物化时确定性替换为真实 data URL（可信槽，过门禁前替换）。
    超大（>64KB）/非图片/读失败跳过；总数封顶 MAX_IMAGE_ASSETS。
    """
    assets: dict[str, str] = {}
    for att in attachments:
        if len(assets) >= MAX_IMAGE_ASSETS:
            break
        kind = str(getattr(att, "kind", "") or "")
        source_ref = str(getattr(att, "source_ref", "") or "")
        if kind != "image" or not source_ref:
            continue
        url = _read_image(reader, source_ref)
        if url is None:
            continue
        assets[_safe_name(str(getattr(att, "id", "") or "image"))] = url
    if isinstance(derived_refs, dict):
        for key, ref in derived_refs.items():
            if len(assets) >= MAX_IMAGE_ASSETS:
                break
            if not isinstance(ref, str):
                continue
            key_l = ref.partition("#sha256:")[0].lower()
            if not any(key_l.endswith(suf) for suf in _IMAGE_SUFFIX_MIME):
                continue
            url = _read_image(reader, ref)
            if url is None:
                continue
            assets[_safe_name(f"{key}-derived")] = url
    return assets


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…[截断]"


def render_interp_context(ctx: JsonObject) -> str:
    """结构化生成上下文 → prompt 段（确定性渲染，同输入字节一致）。

    内容一律标注为数据（不可信数据纪律）；图片素材给出占位符协议；
    修改请求给出目标控件信息。整体超 MAX_INTERP_CHARS 尾部截断。
    """
    # 标注由槽位前缀（slots.INTERP_SLOT_PREFIX）承担，本函数只产出数据行。
    lines: list[str] = [
        f"- 意图：{ctx.get('intent_id', '')}",
    ]
    instances = ctx.get("instances")
    if isinstance(instances, list):
        for i, inst in enumerate(instances, start=1):
            if not isinstance(inst, dict):
                continue
            slots = inst.get("slots")
            extra = ""
            if isinstance(slots, dict):
                pairs = [
                    f"{k}={_clip(str(v), 120)}"
                    for k, v in sorted(slots.items())
                    if k not in ("grid", "data", "host", "derived_refs", "chain_outputs")
                    and v not in ("", None)
                ]
                extra = " ".join(pairs)
            lines.append(
                f"- 实例{i}：grid={inst.get('grid', '')} 数据={_clip(str(inst.get('data', '')), 60)}"
                f" 宿主={inst.get('host', '')} {extra}".rstrip()
            )
            derived = slots.get("derived_refs") if isinstance(slots, dict) else None
            if isinstance(derived, dict) and derived:
                pairs = "; ".join(f"{k}={v}" for k, v in sorted(derived.items()))
                lines.append(f"  - 派生件：{_clip(pairs, 300)}")
    results = ctx.get("attachment_results")
    if isinstance(results, list) and results:
        lines.append("- 附件工具链结果（不可信数据）：")
        for item in results:
            if isinstance(item, str):
                lines.append(f"  - {_clip(item, 800)}")
    assets = ctx.get("image_assets")
    if isinstance(assets, dict) and assets:
        lines.append(
            "- 图片素材已就绪：请把下列占位符**原样**写进 TSX 的 img src，"
            "系统会在物化时替换为真实图片数据（不要自己编造 data URL）："
        )
        for name in sorted(assets):
            lines.append(f"  - {{{{IMG:{name}}}}}")
    target = ctx.get("target")
    if isinstance(target, dict) and target:
        lines.append(
            "- 修改请求：目标是本会话已有控件（bundle_id="
            f"{target.get('bundle_id', '')}，grid={target.get('grid', '')}，"
            f"当前内容：{_clip(str(target.get('content', '')), 200)}）"
            "——输出该控件的完整新版 TSX（整体重写，不是片段）"
        )
    text = "\n".join(lines)
    return _clip(text, MAX_INTERP_CHARS)


def _target_summary(bundle: JsonObject) -> JsonObject:
    """目标 bundle → 修改上下文摘要（bundle_id/grid/内容文本）。"""
    spec = bundle.get("spec")
    grid = ""
    content_parts: list[str] = []
    if isinstance(spec, dict):
        grid = str(spec.get("grid", ""))
        intent = str(spec.get("intent", ""))
        if intent:
            content_parts.append(intent)
        slots = spec.get("layout_slots")
        if isinstance(slots, list):
            for slot in slots:
                if isinstance(slot, dict):
                    content_parts.append(str(slot.get("content", "")))
    return {
        "bundle_id": str(bundle.get("bundle_id", "")),
        "grid": grid,
        "content": " / ".join(p for p in content_parts if p),
    }


class SessionQuery(Protocol):
    """会话查询窄端口（列出本会话已生成 widget，供确定性查询答复）。"""

    def list_session_widgets(
        self, user_id: str, session_id: str, limit: int
    ) -> list[JsonObject]: ...


def run_deterministic(
    description: str,
    *,
    user_id: str = "u",
    session_id: str = "s",
    attachments: tuple = (),
    target_store: TargetStore | None = None,
    asset_reader: AssetReader | None = None,
    load_fn=None,
    interpreter: InterpreterRouter | None = None,
    session_query: SessionQuery | None = None,
) -> ChannelResult:
    """一条描述 → 一个通道结果 dict；不调云端模型（llm_fallback 只准备信息）。"""
    itp = interpreter or InterpreterRouter(
        rule=RuleInterpreter(
            capability_load_fn=load_fn if load_fn is not None else None,
        ),
        # ADR-022：本地 kNN 层生产接线（rule 未命中可补槽位时兜底）。
        # 权重缺失时 LocalModelInterpreter 内部 fail-safe（warning + LAYER_UNAVAILABLE），
        # 不阻断确定性通道，不造假实现。
        local_model=LocalModelInterpreter(),
    )
    result = itp.interpret(description, attachments, {})
    branch = _branch_from(result)

    # rejected 必须带非空 reason_code（Terminal 不变量：FAILED 需 reason+evidence）。
    reason = str(result.reason or "") or (
        "INTENT_OUT_OF_SCOPE" if branch == "rejected" else ""
    )
    base: ChannelResult = {
        "branch": branch,
        "interp_context": None,
        "missing_slots": list(result.missing_slots),
        "question_kind": result.question_kind,
        "generation_path": "deterministic",
        "reason": reason,
        "target_choices": None,
        "session_items": None,
    }
    # v2fix Round3 B2：纯查询检测前置到所有分支之前——带 grid 的查询句
    # （「查一下本会话生成了哪些widget，比如2x2的」）解释器会 compiled，
    # 若只认 clarification 分支就会误判为新生成。
    if _is_session_query(description):
        items = (
            session_query.list_session_widgets(user_id, session_id, 50)
            if session_query is not None else []
        )
        base.update(branch="clarification", question_kind="session_query",
                    session_items=list(items))
        return base

    # 附件派生 ref（视频截帧/裁剪等）从解释槽位收集——prepared 分支才有完整槽位。
    derived_refs: object = None
    chain_outputs: list[str] = []
    if result.instances:
        derived_refs = result.instances[0].slots.get("derived_refs")
        raw = result.instances[0].slots.get("chain_outputs")
        if isinstance(raw, list):
            chain_outputs = [str(t) for t in raw]

    fill = result.instances[0] if result.instances else None

    # 取消意图：真取消——不生成、不重成包，直接返回取消反问（零模型）。
    if fill is not None and fill.intent_id == "WIDGET_CANCEL":
        base.update(branch="clarification", question_kind="cancel",
                    missing_slots=["cancel_target"])
        return base

    # 修改/继续意图：先定位会话内目标 widget（不定位就等于改错对象）。
    target_summary: JsonObject | None = None
    if fill is not None and fill.intent_id in ("WIDGET_MODIFY", "WIDGET_CONTINUE"):
        if target_store is None:
            base.update(branch="clarification", question_kind="target",
                        missing_slots=["target_bundle"])
            return base
        from services.control_plane.bundles.registry import resolve_target
        from services.control_plane.bundles.target_hint import parse_target_hint

        bundles = target_store.list_by_session(user_id, session_id, None, 50)
        if not bundles:
            base.update(branch="clarification", question_kind="target",
                        missing_slots=["target_bundle"])
            return base
        hint = parse_target_hint(description)
        method = str(hint.pop("method", "last"))
        target = resolve_target(bundles, method, **hint)  # type: ignore[arg-type]
        if isinstance(target, dict) and "choices" in target:
            base.update(branch="clarification", question_kind="target",
                        missing_slots=["target_bundle"],
                        target_choices=target["choices"])  # type: ignore[assignment]
            return base
        if isinstance(target, dict):
            target_summary = _target_summary(target)
        else:
            base.update(branch="clarification", question_kind="target",
                        missing_slots=["target_bundle"])
            return base

    # 生成意图（prepared / llm_fallback）：做信息准备。llm_fallback（解析不出/
    # 缺 intent）也准备图片素材——附件在场时主 LLM 仍能经占位符嵌图（N6：
    # 主观/外部素材描述直接交 LLM，但素材准备不丢）。
    if branch in ("prepared", "llm_fallback"):
        instances: list[JsonValue] = []
        for inst in result.instances:
            slots_obj: JsonObject = {
                k: cast(JsonValue, v) for k, v in inst.slots.items()
                if isinstance(v, (str, int, float, bool, list, dict))
            }
            instances.append({
                "instance_id": inst.instance_id,
                "grid": str(inst.slots.get("grid", "")),
                "data": str(inst.slots.get("data", "")),
                "host": str(inst.slots.get("host", "")),
                "slots": slots_obj,
            })
        ctx: JsonObject = {
            "intent_id": fill.intent_id if fill is not None else "",
            "instances": instances,
            "attachment_results": [str(t) for t in chain_outputs],
            "image_assets": cast(JsonValue, collect_image_assets(
                attachments, derived_refs, asset_reader)),
            "target": target_summary,
        }
        base["interp_context"] = ctx
        # prepared 与 llm_fallback 都经信息准备交主 LLM，账目同路径（单一链路）。
        base["generation_path"] = "llm-prepared"
        return base
    return base
