"""M20 契约同步：packages/contracts/model_providers.schema.json 与 Pydantic 模型一致。

schema 是 M02 契约资产（§8.4）；Pydantic 模型漂移而 schema 未同步即失败
（双向同步纪律），同步方式：重跑生成命令（见 M20 缺口文档 §实现记录）。
"""
from __future__ import annotations

import json
from pathlib import Path

from packages.agent_core.model.providers.config import ModelProvidersConfig

_CONTRACT = (
    Path(__file__).resolve().parents[2]
    / "packages" / "contracts" / "model_providers.schema.json"
)


def test_committed_schema_matches_pydantic_model() -> None:
    """契约文件与 Pydantic 生成的 JSON Schema 完全一致。"""
    committed = json.loads(_CONTRACT.read_text(encoding="utf-8"))
    generated = ModelProvidersConfig.model_json_schema()
    assert committed == generated, (
        "model_providers.schema.json 漂移：请重新生成（"
        "ModelProvidersConfig.model_json_schema()）并提交"
    )
