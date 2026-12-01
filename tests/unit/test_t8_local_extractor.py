"""T8 本地抽取层测试（ADR-028 目标9 / P2）。

GLiNER 推理本体用真实权重（tests/realmodel 环境跑）；单测全部经
tests/support 注入 fake 抽取器——锁协议语义、确定性后处理、退役清单。
"""

from __future__ import annotations

from typing import cast

from services.guardrails.interpreter.local_extractor import LocalExtractorInterpreter
from services.guardrails.interpreter.types import LayerUsed


class _FakeExtractorBackend:
    """GLiNER 后端替身：预置实体抽取结果。"""

    def __init__(self, entities: list[dict], *, healthy: bool = True) -> None:
        self._entities = entities
        self.healthy = healthy
        self.calls: list[str] = []

    def extract(self, text: str, labels: list[str]) -> list[dict]:
        self.calls.append(text)
        return list(self._entities)

    def health(self) -> bool:
        return self.healthy


def _itp(entities: list[dict], **kw) -> LocalExtractorInterpreter:
    backend = _FakeExtractorBackend(entities)
    return LocalExtractorInterpreter(backend=backend, **kw)


def test_extractor_compiles_slots_from_entities() -> None:
    """实体抽取 → 槽位白名单 → compiled（schema 绑定，无格式幻觉）。"""
    itp = _itp([
        {"label": "宿主", "text": "桌面", "score": 0.92},
        {"label": "规格", "text": "2x2", "score": 0.95},
        {"label": "内容", "text": "时钟", "score": 0.88},
    ])
    result = itp.interpret("在桌面上做一个 2x2 时钟")
    assert result.kind == "compiled"
    assert result.layer_used is LayerUsed.LOCAL
    slots = result.instances[0].slots
    assert slots["grid"] == "2x2"
    assert slots["host"] == "桌面"
    assert slots["content"] == "时钟"


def test_extractor_rejects_invalid_grid() -> None:
    """grid 不合法 GridSpec 枚举 → 丢弃不硬塞（确定性后处理 3.4 + D-6 缺槽追问）。"""
    itp = _itp([
        {"label": "规格", "text": "5x99", "score": 0.9},
        {"label": "内容", "text": "时钟", "score": 0.9},
    ])
    result = itp.interpret("做一个 5x99 的时钟")
    # 非法 grid 丢弃后 GENERATION 缺 grid → clarification（D-6 不硬编规格）
    assert result.kind == "clarification"
    assert "grid" in result.missing_slots


def test_extractor_value_token_boundary() -> None:
    """槽位值必须以 token 边界出现在描述中（ADR-022 防线延续，不臆造）。"""
    itp = _itp([{"label": "宿主", "text": "冰箱", "score": 0.99}])
    result = itp.interpret("做一个 2x2 时钟")  # "冰箱"不在描述里
    assert result.kind == "clarification"
    assert "grid" in result.missing_slots  # 无 grid 不臆造规格


def test_extractor_low_confidence_clarifies() -> None:
    """置信度低于阈值 → clarification（enable_abstention 弃权语义，3.6）。"""
    itp = _itp([
        {"label": "规格", "text": "2x2", "score": 0.31},
    ], min_confidence=0.5)
    result = itp.interpret("做个小东西")
    assert result.kind == "clarification"


def test_extractor_out_of_scope_via_intent() -> None:
    """越界句 → 守门证据（channel _branch_from 映射 rejected；与 rule 层同款约定）。"""
    itp = _itp([])
    result = itp.interpret("今天天气怎么样")
    assert result.kind != "compiled"
    assert any(str(e).startswith("out_of_scope") for e in result.evidence)


def test_extractor_unhealthy_backend_honest_fallback() -> None:
    """后端不健康/加载失败 → LAYER_UNAVAILABLE fallback（不造假）。"""
    itp = _itp([], )
    # cast 仅静态还原替身真实类型，运行时仍是同一个 backend 对象。
    cast(_FakeExtractorBackend, itp._backend).healthy = False
    result = itp.interpret("做一个 2x2 时钟")
    assert result.kind == "fallback"
    assert result.reason == "LAYER_UNAVAILABLE"


def test_manager_lazy_load_and_singleton() -> None:
    """统一管理器：懒加载单例，同路径二次获取同一实例（禁各模块自加载）。"""
    from services.guardrails.interpreter.model_manager import LocalModelManager

    loaded: list[str] = []

    class _Mgr(LocalModelManager):
        def _load(self, path: str):  # type: ignore[override]
            loaded.append(path)
            return object()

    mgr = _Mgr()
    first = mgr.get("infra/models/gliner/v1")
    second = mgr.get("infra/models/gliner/v1")
    assert first is second
    assert loaded == ["infra/models/gliner/v1"]  # 只加载一次


def test_knn_retired_no_residue() -> None:
    """退役清单（红线3）：LocalModelInterpreter/OnnxEmbedder 无残留。"""
    import importlib.util

    assert importlib.util.find_spec("services.guardrails.interpreter.local_model") is None
    for module in (
        "services/guardrails/interpreter/__init__.py",
        "services/deterministic/channel.py",
        "scripts/eval_zero_llm.py",
    ):
        with open(module, encoding="utf-8") as fh:
            text = fh.read()
        assert "LocalModelInterpreter" not in text, f"{module} 仍引用 kNN"
        assert "OnnxEmbedder" not in text, f"{module} 仍引用 OnnxEmbedder"
