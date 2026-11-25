"""M17/M18/M19 契约同步：schema 文件与 Pydantic 模型一致（漂移即失败）。"""
from __future__ import annotations

import json
from pathlib import Path

from services.control_plane.traces.aggregator import TraceViewModel
from services.eval_runner.protocols.schemas import EvalCaseV2

_CONTRACTS = Path(__file__).resolve().parents[2] / "packages" / "contracts"


def test_trace_view_schema_synced() -> None:
    """trace_view.schema.json 与聚合器 Pydantic 模型一致（M18 §6.2）。"""
    committed = json.loads((_CONTRACTS / "trace_view.schema.json").read_text(encoding="utf-8"))
    assert committed["trace_view"]["properties"] == TraceViewModel.model_json_schema()["properties"], (
        "trace_view.schema.json 漂移：请重新生成（aggregator 模型 model_json_schema）并提交"
    )


def test_eval_case_schema_synced() -> None:
    """eval_case.schema.json 与协议 Pydantic 模型一致（M19 §6.2）。"""
    committed = json.loads((_CONTRACTS / "eval_case.schema.json").read_text(encoding="utf-8"))
    assert committed["eval_case"]["properties"] == EvalCaseV2.model_json_schema()["properties"], (
        "eval_case.schema.json 漂移：请重新生成（protocols.schemas 模型）并提交"
    )
