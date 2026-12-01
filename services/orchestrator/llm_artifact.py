"""ADR-021 主 LLM 产物物化工厂（worker 注入 Dispatcher 的 llm_artifact_sink）。

模型经 DONE 信封自报的 ``spec.tsx`` 只是不可信文本；本工厂把它收口为真实产物
管线：构造最小 WidgetSpec（intent/grid）→ 图片素材占位符确定性替换 → tsx 写
source store → validate_and_test 三门禁 → BundleService.assemble 真成包，返回
真实 bundle_id。

修改请求（信息准备通道解析出的 target）：以 ``bundle_service.rework`` 追加版本
链（保留原 bundle_id），非修改请求 assemble 新包——单一成包入口，不建平行管线。

失败语义（绝不假绿）：
- 门禁未过 → 返回 None，调用方保持 FAILED（ADR-019 D4/D5）；
- 装配依赖不全（JWT/S3/依赖模块）→ 工厂返回 None（fail-open，与
  build_deterministic_runner 同纪律）；本模块不含任何 fake/内存桩。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Final

from packages.agent_core.types import JsonObject, JsonValue
from services.deterministic.spec_contract import assert_valid_spec, build_manifest
from services.orchestrator.bundle_pipeline import build_bundle_pipeline

if TYPE_CHECKING:
    from services.guardrails.output_ports import ValidateResult
    from services.orchestrator.bundle_pipeline import BundlePipeline

__all__ = [
    "LlmArtifactSinkFn",
    "build_llm_artifact_sink",
    "build_minimal_llm_spec",
    "substitute_image_assets",
    "substitute_video_assets",
]

logger = logging.getLogger(__name__)

LlmArtifactSinkFn = Callable[[str, str, str, str, "str | None", str, JsonObject | None], tuple[str, int] | None]
"""sink 签名：(session_id, run_id, user_id, description, grid, tsx, prepared) -> (bundle_id, elapsed_ms) | None。

``prepared`` 是意图识别信息准备通道产出的 interp_context（可 None）：携带图片
素材（占位符替换的单一事实源）与修改目标（版本链成包）。

返回 ``(bundle_id, elapsed_ms)`` 表示「模型 TSX 已过三门禁并成包」，elapsed_ms 为
validate_and_test 沙箱真耗时（ADR-013 §3.4 口径，供调用方回灌成本账）；None 表示
门禁未过，调用方必须保持 FAILED，不得用模型自报字符串冒充产物。
"""

_VALID_GRIDS: Final[frozenset[str]] = frozenset(
    {"2x1", "1x2", "2x2", "2x3", "2x4", "3x2", "4x2", "4x3", "4x4", "5x3"}
)
"""WidgetSpec schema 的 grid 枚举；模型自报网格不在此集合时回退默认值。"""

_VALID_CAPABILITIES: Final[frozenset[str]] = frozenset(
    {"date", "timer", "local_storage", "static_data", "theme", "locale"}
)
"""WidgetSpec schema 的能力枚举；TSX 扫描出的 bridge 调用按此白名单过滤。"""

_DEFAULT_GRID: Final[str] = "2x2"
"""模型未给网格或给了非法值时的默认网格（不推断业务语义，只保 schema 合法）。"""

_SPEC_NAMESPACE: Final[uuid.UUID] = uuid.UUID("6f8f6f00-0000-4000-8000-000000000002")
"""widget_id 的 uuid5 命名空间（可复现，与 tsx 内容绑定）。"""

_PLACEHOLDER_RE = re.compile(r"\{\{IMG:([A-Za-z0-9_.-]+)\}\}")
"""图片素材占位符协议：主 LLM 按信息准备通道给出的名字原样写进 TSX。"""

_VIDEO_PLACEHOLDER_RE = re.compile(r"\{\{VIDEO:([A-Za-z0-9_.-]+)\}\}")
"""视频片段占位符协议（ADR-033）：与 {{IMG:}} 同构；替换值为 data URL。"""


def substitute_image_assets(tsx: str, assets: JsonObject | None) -> str:
    """占位符 → 真实 data URL（确定性可信槽替换）。

    未知素材名替换为空串（素材缺失诚实降级，不留死占位符）；data URL 由
    信息准备通道按 magic bytes 白名单生成，无注入面。
    """
    if not isinstance(assets, dict) or not assets:
        return _PLACEHOLDER_RE.sub("", tsx)

    def _sub(match: re.Match[str]) -> str:
        return str(assets.get(match.group(1), ""))

    return _PLACEHOLDER_RE.sub(_sub, tsx)


def substitute_video_assets(tsx: str, video_assets: JsonObject | None) -> str:
    """视频片段占位符 → 真实片段 data URL（ADR-033，语义与图片版逐字同纪律）。

    未知素材名替换为空串（片段缺失诚实降级，不留死占位符）；data URL 由
    信息准备通道按 magic bytes（webm/mp4）生成并 2MB 封顶，无注入面。
    """
    if not isinstance(video_assets, dict) or not video_assets:
        return _VIDEO_PLACEHOLDER_RE.sub("", tsx)

    def _sub(match: re.Match[str]) -> str:
        return str(video_assets.get(match.group(1), ""))

    return _VIDEO_PLACEHOLDER_RE.sub(_sub, tsx)


def build_minimal_llm_spec(description: str, grid: str | None, tsx: str) -> JsonObject:
    """构造能过 WidgetSpec JSON Schema 的最小 spec（字段要求对齐契约 schema）。

    - ``intent``/``layout_slots[].content`` 用用户描述原文（不编造成分）；
    - ``grid`` 只接受 schema 枚举值，否则回退默认（不推断）；
    - ``capabilities`` = static_data ∪ TSX 静态扫描出的 bridge 调用集合——
      声明即实际调用，避免 check_contract 的 undeclared 假失败，也不虚报；
    - ``widget_id`` = uuid5(spec 内容)，可复现且与 tsx 内容绑定（缓存键稳定）。
    """
    from services.guardrails.static_scan import collect_capability_calls, parse_tsx

    capabilities = {"static_data"}
    try:
        called = collect_capability_calls(parse_tsx(tsx))
        capabilities |= {c for c in called if c in _VALID_CAPABILITIES}
    except ValueError:  # 解析失败交给三门禁诚实判失败，装配点不编造
        capabilities = {"static_data"}
    grid_value = grid if grid is not None and grid in _VALID_GRIDS else _DEFAULT_GRID
    # 逐元素装配为 JsonValue 列表（list[str] 因型变不能直接赋给 list[JsonValue]）
    capability_list: list[JsonValue] = [c for c in sorted(capabilities)]
    spec: JsonObject = {
        "spec_version": "1.0",
        "widget_id": "",  # 先占位，算完内容 hash 再回填（可复现约定）
        "grid": grid_value,
        "widget_type": "custom",
        "intent": description,
        "attachments": [],
        "layout_slots": [{"slot": "main", "content": description}],
        "capabilities": capability_list,
        "data_contract": {"sources": ["static"], "storage_namespace": "llm/primary"},
        "style": {},
        "constraints": {"forbidden": [], "max_elements": 16},
        "language": "tsx",
        "react_version": "19",
        "import_allowlist": ["react", "@widget/bridge"],
        "export_contract": {"default": "Widget"},
        "props_contract": ["grid", "theme", "locale", "tick", "data"],
    }
    seed = json.dumps({k: v for k, v in spec.items() if k != "widget_id"},
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    spec["widget_id"] = "w-" + uuid.uuid5(_SPEC_NAMESPACE, seed).hex
    return spec


def _gate(
    spec: JsonObject,
    tsx: str,
    source_key: str,
    *,
    session_id: str,
    run_id: str,
    pipeline: BundlePipeline,
) -> tuple[ValidateResult, str]:
    """spec + 模型 TSX → 落盘 → 三门禁；返回 (ValidateResult, source_ref)。

    tsx 经 make_object_ref 以 ``key#sha256:...`` 引用喂给 validate_and_test；
    不同 source_key 产生不同 source_ref，避开其全局结果缓存命中旧失败。
    """
    from services.guardrails.output_ports import make_object_ref
    from services.sandbox_runner.entry import validate_and_test

    payload = tsx.encode("utf-8")
    source_ref = make_object_ref(source_key, payload)
    pipeline.evidence_store.put(source_key, payload)
    manifest = build_manifest(spec, recipe_id="llm-primary")
    # build_manifest 的 model 字段是确定性通道口径；主 LLM 产物如实标注
    # （schema 允许任意非空串）。
    manifest["model"] = "llm-primary"
    validation = validate_and_test(
        spec, source_ref, manifest, 0,
        session_id=session_id, run_id=run_id,
        evidence_store=pipeline.evidence_store,
        source_store=pipeline.evidence_store,
        docker_runner=pipeline.docker_runner,
        prefix=f"evidence/{session_id}/{run_id}",
    )
    return validation, source_ref


def build_llm_artifact_sink(
    *,
    dsn: str,
    redis_url: str,
    jwt_secret: str | None,
) -> LlmArtifactSinkFn | None:
    """装配主 LLM 产物物化 sink；依赖不全返回 None（fail-open，非造假）。

    Args:
        dsn: PG 连接串（真实 BundleService 依赖）。
        redis_url: Redis 连接串（artifact 事件扇出）。
        jwt_secret: BundleService confirm_secret 必填；空/None → 返回 None。
    """
    pipeline = build_bundle_pipeline(dsn=dsn, redis_url=redis_url, jwt_secret=jwt_secret)
    if pipeline is None:
        return None

    def sink(
        session_id: str,
        run_id: str,
        user_id: str,
        description: str,
        grid: str | None,
        tsx: str,
        prepared: JsonObject | None = None,
    ) -> tuple[str, int] | None:
        """把模型自报 TSX 物化为真实 bundle；未过门禁返回 None（绝不假绿）。

        成功返回 ``(bundle_id, elapsed_ms)``：elapsed_ms 取 validate_and_test
        的沙箱真耗时（ADR-013 §3.4），供 dispatcher 回灌成本账 sandbox_minutes。
        """
        prepared_ctx = prepared if isinstance(prepared, dict) else None
        assets = prepared_ctx.get("image_assets") if prepared_ctx else None
        tsx = substitute_image_assets(tsx, assets if isinstance(assets, dict) else None)
        # ADR-033：视频片段占位符同口径确定性替换（未知名→空串，诚实降级）。
        video_assets = prepared_ctx.get("video_assets") if prepared_ctx else None
        tsx = substitute_video_assets(
            tsx, video_assets if isinstance(video_assets, dict) else None
        )

        from services.control_plane.bundles.adapter import is_validation_passed

        spec = build_minimal_llm_spec(description, grid, tsx)
        try:
            assert_valid_spec(spec)
        except ValueError as exc:
            # 描述为空等导致 schema 不过：诚实失败，不硬凑。
            logger.warning("llm artifact spec invalid, fail closed: %s", exc)
            return None
        validation, source_ref = _gate(
            spec, tsx, f"code/{session_id}/{run_id}/llm.tsx",
            session_id=session_id, run_id=run_id, pipeline=pipeline,
        )
        if not is_validation_passed(validation):
            case_names = [
                f"{c.name}={c.passed}"
                for c in (validation.sandbox_test.cases if validation.sandbox_test else ())
            ]
            guard_rules = [
                getattr(v, "rule_id", str(v))
                for v in ((validation.output_guard.violations if validation.output_guard else ())
                          + (validation.contract_check.violations if validation.contract_check else ()))
            ]
            logger.info(
                "llm artifact gates failed (%s) cases=%s violations=%s",
                validation.reason_code, case_names, guard_rules[:10],
            )
            return None
        # 修改请求：以目标 bundle 追加版本链；目标消失/越权（rework None）时
        # 如实降级为新包（产物真实存在，不假失败）。
        target = (prepared_ctx or {}).get("target")
        target_id = str(target.get("bundle_id", "")) if isinstance(target, dict) else ""
        bundle = None
        if target_id:
            bundle = pipeline.bundle_service.rework(
                base_bundle_id=target_id, validation=validation,
                spec=spec, source_ref=source_ref,
                user_id=user_id, session_id=session_id, run_id=run_id,
            )
            if bundle is None:
                logger.warning("rework target unavailable (%s), assemble new bundle", target_id)
        if bundle is None:
            bundle = pipeline.bundle_service.assemble(
                validation=validation, spec=spec, source_ref=source_ref,
                user_id=user_id, session_id=session_id, run_id=run_id,
            )
        bundle_id = bundle.get("bundle_id")
        if not (isinstance(bundle_id, str) and bundle_id):
            return None
        # ADR-013 §3.4：沙箱真耗时随产物一并带回。
        return bundle_id, int(validation.elapsed_ms)

    return sink
