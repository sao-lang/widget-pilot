"""WidgetSpec 契约工具：真 JSON Schema 校验 + manifest 构造（零模型）。

v2 架构（ADR-024 修订）：确定性通道只做信息准备，代码生成统一交主 LLM；
原封闭编译器（compile_spec/render_tsx/embed_assets）随生成链路下线删除。
本模块保留物化管线（llm_artifact 三门禁成包）仍需的两个纯函数。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from jsonschema import Draft202012Validator

from packages.agent_core.types import JsonObject

__all__ = ["assert_valid_spec", "build_manifest"]

_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "packages" / "contracts" / "widget_spec.schema.json"
_SPEC_SCHEMA = Draft202012Validator(json.loads(_SCHEMA_PATH.read_text(encoding="utf-8")))

# recipe_version 已随 ADR-029 降级为溯源字符串（契约 schema 字段保留）；
# 缺省值不再指向任何已退役规程 id。
_DEFAULT_RECIPE_VERSION = "llm-primary"


def assert_valid_spec(spec: JsonObject) -> None:
    """真 JSON Schema 校验；非法直接抛（fail-closed）。"""
    errors = sorted(_SPEC_SCHEMA.iter_errors(spec), key=lambda e: list(e.absolute_path))
    if errors:
        first = errors[0]
        raise ValueError(f"WidgetSpec schema invalid: {'.'.join(map(str, first.absolute_path))}: {first.message}")


def build_manifest(spec: JsonObject, *, recipe_id: str | None = None) -> JsonObject:
    """spec → manifest_draft；spec_hash/grid/capabilities 与 spec 严格一致。"""
    from services.guardrails.contract_check import compute_spec_hash

    if recipe_id is None:
        dc = spec.get("data_contract")
        ns = str(dc.get("storage_namespace", "")) if isinstance(dc, dict) else ""
        recipe_id = ns.rsplit("/", 1)[-1] or _DEFAULT_RECIPE_VERSION

    return {
        "spec_version": "v1",
        "spec_hash": compute_spec_hash(spec),
        "grid": spec["grid"],
        "widget_type": "custom",
        "capabilities": list(cast(list[str], spec["capabilities"])),
        "import_allowlist": ["react", "@widget/bridge"],
        "exports": {"default": "Widget"},
        "props": list(cast(list[str], spec["props_contract"])),
        "recipe_version": recipe_id,
        "retrieval_snapshot": "deterministic",
        "model": "deterministic",
        "prompt_version": "v3",
        "model_tier": "cheap",
    }
