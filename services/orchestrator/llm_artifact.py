"""ADR-021 LLM 兜底路径产物物化工厂（worker 注入 Dispatcher 的 llm_artifact_sink）。

模型经 DONE 信封自报的 ``spec.tsx`` 只是不可信文本；本工厂把它收口为真实产物
管线：构造最小 WidgetSpec（intent/grid）→ tsx 写 source store →
validate_and_test 三门禁 → BundleService.assemble 真成包，返回真实 bundle_id。

失败语义（绝不假绿）：
- 门禁未过且 ``WIDGETPILOT_REWORK_LLM=on`` 且有 gateway → 走
  try_bound_rework（ADR-013 返工③端口，最多一次）后用同款三门禁重验一次；
- 仍不过 / 返工关闭 / 缺端口 → 返回 None，调用方保持 FAILED（ADR-019 D4/D5）。
- 装配依赖不全（JWT/S3/依赖模块）→ 工厂返回 None（fail-open，与
  build_deterministic_runner 同纪律）；本模块不含任何 fake/内存桩。
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Final

from packages.agent_core.types import JsonObject, JsonValue
from services.deterministic.compiler import assert_valid_spec, build_manifest
from services.orchestrator.bundle_pipeline import build_bundle_pipeline

if TYPE_CHECKING:
    from packages.agent_core.injection import ModelGateway
    from services.guardrails.output_ports import ValidateResult
    from services.orchestrator.bundle_pipeline import BundlePipeline
    from services.orchestrator.rework.model_ports import ReworkLLMPort

__all__ = ["LlmArtifactSinkFn", "build_llm_artifact_sink", "build_minimal_llm_spec"]

logger = logging.getLogger(__name__)

LlmArtifactSinkFn = Callable[[str, str, str, str, str | None, str], tuple[str, int] | None]
"""sink 签名：(session_id, run_id, user_id, description, grid, tsx) -> (bundle_id, elapsed_ms) | None。

返回 ``(bundle_id, elapsed_ms)`` 表示「模型 TSX 已过三门禁并成包」，elapsed_ms 为
validate_and_test 沙箱真耗时（与确定性通道 ADR-013 §3.4 同口径，供调用方回灌
成本账）；None 表示门禁未过，调用方必须保持 FAILED，不得用模型自报字符串冒充产物。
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
"""widget_id 的 uuid5 命名空间（与确定性编译器的命名空间区分，防 id 撞车）。"""


def build_minimal_llm_spec(description: str, grid: str | None, tsx: str) -> JsonObject:
    """构造能过 WidgetSpec JSON Schema 的最小 spec（字段要求对齐 compiler.py）。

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
        "widget_id": "",  # 先占位，算完内容 hash 再回填（同 compile_spec 的可复现约定）
        "grid": grid_value,
        "widget_type": "custom",
        "intent": description,
        "attachments": [],
        "layout_slots": [{"slot": "main", "content": description}],
        "capabilities": capability_list,
        "data_contract": {"sources": ["static"], "storage_namespace": "llm/fallback-loop"},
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

    与 channel.gate 同构：tsx 经 make_object_ref 以 ``key#sha256:...`` 引用喂给
    validate_and_test；不同 source_key 产生不同 source_ref，避开其全局结果
    缓存命中旧失败（返工重验必须真跑）。
    """
    from services.guardrails.output_ports import make_object_ref
    from services.sandbox_runner.entry import validate_and_test

    payload = tsx.encode("utf-8")
    source_ref = make_object_ref(source_key, payload)
    pipeline.evidence_store.put(source_key, payload)
    manifest = build_manifest(spec, recipe_id="llm-fallback")
    # build_manifest 的 model 字段是确定性通道口径；LLM 兜底产物如实标注（schema 允许任意非空串）。
    manifest["model"] = "llm-fallback"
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
    model_gateway: ModelGateway | None = None,
) -> LlmArtifactSinkFn | None:
    """装配 LLM 产物物化 sink；依赖不全返回 None（fail-open，非造假）。

    Args:
        dsn: PG 连接串（真实 BundleService 依赖）。
        redis_url: Redis 连接串（artifact 事件扇出）。
        jwt_secret: BundleService confirm_secret 必填；空/None → 返回 None。
        model_gateway: 真实模型网关；仅 ``WIDGETPILOT_REWORK_LLM=on`` 时用于
            构造 GatewayReworkLLM（on 且缺 gateway → fail-fast，不静默降级）。

    Returns:
        符合 :data:`LlmArtifactSinkFn` 的闭包；依赖不全返回 None。
    """
    pipeline = build_bundle_pipeline(dsn=dsn, redis_url=redis_url, jwt_secret=jwt_secret)
    if pipeline is None:
        return None
    # 返工③ env 门控（与 build_deterministic_runner 同口径）：off 默认零模型。
    rework_llm = os.getenv("WIDGETPILOT_REWORK_LLM", "off").strip().lower()
    rework_port: ReworkLLMPort | None = None
    if rework_llm == "on":
        if model_gateway is None:
            raise RuntimeError(
                "WIDGETPILOT_REWORK_LLM=on 但缺 ModelGateway（返工③禁止静默降级）"
            )
        from services.orchestrator.rework.model_ports import GatewayReworkLLM

        rework_port = GatewayReworkLLM(model_gateway)
    elif rework_llm != "off":
        raise RuntimeError(f"WIDGETPILOT_REWORK_LLM 值非法：{rework_llm!r}（仅 on/off）")

    def sink(
        session_id: str,
        run_id: str,
        user_id: str,
        description: str,
        grid: str | None,
        tsx: str,
    ) -> tuple[str, int] | None:
        """把模型自报 TSX 物化为真实 bundle；未过门禁返回 None（绝不假绿）。

        成功返回 ``(bundle_id, elapsed_ms)``：elapsed_ms 取最终放行那次
        validate_and_test 的沙箱真耗时（与确定性通道 ADR-013 §3.4 同口径），
        供 dispatcher 回灌成本账 sandbox_minutes。
        """
        from services.control_plane.bundles.adapter import is_validation_passed
        from services.deterministic.rework import try_bound_rework

        spec = build_minimal_llm_spec(description, grid, tsx)
        try:
            assert_valid_spec(spec)
        except ValueError as exc:
            # 描述为空等导致 schema 不过：诚实失败，不硬凑（返工也不修输入）。
            logger.warning("llm artifact spec invalid, fail closed: %s", exc)
            return None
        validation, source_ref = _gate(
            spec, tsx, f"code/{session_id}/{run_id}/llm.tsx",
            session_id=session_id, run_id=run_id, pipeline=pipeline,
        )
        if not is_validation_passed(validation):
            # 返工③：最多一次有界 LLM 返工。它吃 WidgetSpec——本 spec 已过
            # assert_valid_spec，结构天然匹配；输出非法由端口侧 fail-closed 拒绝。
            candidate = try_bound_rework(
                spec, validation, description, rework_port, rework_llm=rework_llm,
            )
            if candidate is None:
                logger.info(
                    "llm artifact gates failed (%s), rework_llm=%s",
                    validation.reason_code, rework_llm,
                )
                return None
            # 2026-11-27 真实 E2E 修复：重验必须用返工 spec **重渲染**的 TSX
            # （与确定性通道 gate 同构），而不是把原始 tsx 原样重验——否则
            # 返工永远命中同一 GUARD_OUTPUT_HIT，白做一次模型调用。
            from services.deterministic.compiler import (
                assert_tsx_contract_ok,
                render_tsx,
            )

            rework_tsx = render_tsx(candidate)
            assert_tsx_contract_ok(candidate, rework_tsx)
            # 重验一次：source_key 不同 → source_ref 不同 → 不命中全局结果缓存。
            revalidated, rework_ref = _gate(
                candidate, rework_tsx, f"code/{session_id}/{run_id}/llm.rework.tsx",
                session_id=session_id, run_id=run_id, pipeline=pipeline,
            )
            if not is_validation_passed(revalidated):
                logger.info(
                    "llm artifact rework still failed (%s)", revalidated.reason_code,
                )
                return None
            spec, validation, source_ref = candidate, revalidated, rework_ref
        bundle = pipeline.bundle_service.assemble(
            validation=validation, spec=spec, source_ref=source_ref,
            user_id=user_id, session_id=session_id, run_id=run_id,
        )
        bundle_id = bundle.get("bundle_id")
        if not (isinstance(bundle_id, str) and bundle_id):
            return None
        # ADR-013 §3.4：沙箱真耗时随产物一并带回（返工重验取重验那次耗时）。
        return bundle_id, int(validation.elapsed_ms)

    return sink
