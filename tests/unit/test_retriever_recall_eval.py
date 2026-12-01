"""M10 召回质量评测与词法重排测试（contract: f76a7264-recall-rerank）。

覆盖：指标已知解（hit@k/MRR/nDCG@k）、evaluate_recall 多配置聚合、
lexical_rerank 相关性重排与确定性、search_in_memory 的 RerankPort 接线、
RetrievalService 端口透传、scripts/eval_recall.py 门禁退出码。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from packages.agent_core.types import Candidate
from services.retriever.domain import RetrievalQuery
from tests.support.control_plane import AuditLedger as InMemoryAuditLedger

ROOT = Path(__file__).resolve().parents[2]


def _q(intent: str = "日历 翻月", grid: str = "4x4") -> RetrievalQuery:
    return RetrievalQuery(
        grid=grid,
        widget_type="calendar",
        capability=("date",),
        spec_hash="spec-1",
        recipe_version="v3",
        intent=intent,
        token_budget=1000,
    )


# ---------------------------------------------------------------------------
# 指标已知解
# ---------------------------------------------------------------------------


def test_hit_at_k_known_solution() -> None:
    from services.retriever.eval_recall import hit_at_k

    # frozenset 匹配 relevant 的 Sequence|frozenset 声明；成员/判定语义不变。
    assert hit_at_k(["a", "b", "c"], frozenset({"a"}), 3) == 1.0
    assert hit_at_k(["b", "c", "a"], frozenset({"a"}), 2) == 0.0
    assert hit_at_k(["b", "c", "a"], frozenset({"a"}), 3) == 1.0
    assert hit_at_k(["b", "c"], frozenset({"a"}), 5) == 0.0


def test_mrr_known_solution() -> None:
    from services.retriever.eval_recall import mrr

    # frozenset 匹配 relevant 的 Sequence|frozenset 声明；成员/判定语义不变。
    assert mrr(["a", "b", "c"], frozenset({"b"})) == pytest.approx(0.5)
    assert mrr(["b", "a"], frozenset({"b"})) == pytest.approx(1.0)
    assert mrr(["a", "b"], frozenset({"x"})) == pytest.approx(0.0)
    assert mrr([], frozenset({"a"})) == pytest.approx(0.0)


def test_ndcg_at_k_known_solution() -> None:
    from services.retriever.eval_recall import ndcg_at_k

    # ranked=[a,b,c], relevant={a,c}, k=3
    # DCG = 1/log2(2) + 0 + 1/log2(4) = 1.5
    # IDCG = 1/log2(2) + 1/log2(3)
    expected = 1.5 / (1.0 + 1.0 / __import__("math").log2(3))
    # frozenset 匹配 relevant 的 Sequence|frozenset 声明；成员/判定语义不变。
    assert ndcg_at_k(["a", "b", "c"], frozenset({"a", "c"}), 3) == pytest.approx(expected)
    assert ndcg_at_k(["a", "c", "b"], frozenset({"a", "c"}), 3) == pytest.approx(1.0)
    assert ndcg_at_k(["b", "c", "a"], frozenset({"a"}), 3) == pytest.approx(1.0 / 2.0)


def test_evaluate_recall_aggregates_rows() -> None:
    from services.retriever.eval_recall import RecallRow, evaluate_recall

    rows = [
        RecallRow(
            row_id="r-1",
            query="日历 翻月",
            grid="4x4",
            widget_type="calendar",
            corpus=(Candidate("c-a", "月视图日历", 0.9), Candidate("c-b", "天气", 0.8)),
            relevant=frozenset({"c-a"}),
        ),
        RecallRow(
            row_id="r-2",
            query="番茄钟 计时",
            grid="2x2",
            widget_type="timer",
            corpus=(Candidate("c-c", "天气 预报", 0.9), Candidate("c-d", "番茄钟 倒计时", 0.5)),
            relevant=frozenset({"c-d"}),
        ),
    ]

    def rank_by_name(row: RecallRow) -> list[str]:
        # 确定性注入排序：按 corpus 里 doc_id 反序，r-2 的相关文档排最后
        ordered = sorted(row.corpus, key=lambda c: c.doc_id, reverse=True)
        return [c.doc_id for c in ordered]

    report = evaluate_recall(rows, rank_by_name, k_values=(1, 3), config_name="test")
    assert report.config_name == "test"
    # r-1: 排序 [c-b, c-a] → hit@1=0, hit@3=1, mrr=0.5
    # r-2: 排序 [c-d, c-c] → hit@1=1, hit@3=1, mrr=1.0
    assert report.hit_at_k[1] == pytest.approx(0.5)
    assert report.hit_at_k[3] == pytest.approx(1.0)
    assert report.mrr == pytest.approx(0.75)
    assert len(report.per_row) == 2


# ---------------------------------------------------------------------------
# lexical_rerank
# ---------------------------------------------------------------------------


def test_lexical_rerank_promotes_relevant_candidate() -> None:
    from services.retriever.hybrid_search import lexical_rerank

    fused = [
        Candidate("doc-v", "天气 股票 指数 大盘 行情", 0.9, "rrf"),
        Candidate("doc-l", "月视图日历 支持农历显示与翻月", 0.3, "rrf"),
    ]
    ranked = lexical_rerank("日历 翻月 农历", fused)
    assert ranked[0].doc_id == "doc-l"
    assert ranked[0].score > ranked[1].score


def test_lexical_rerank_zero_overlap_preserves_order() -> None:
    from services.retriever.hybrid_search import lexical_rerank

    fused = [
        Candidate("b", "天气 预报", 0.7, "rrf"),
        Candidate("a", "电池 电量", 0.9, "rrf"),
    ]
    ranked = lexical_rerank("股票 行情", fused)
    assert [c.doc_id for c in ranked] == ["a", "b"]


def test_lexical_rerank_is_deterministic_and_tiebreaks_by_doc_id() -> None:
    from services.retriever.hybrid_search import lexical_rerank

    fused = [
        Candidate("b", "日历 翻月", 0.5, "rrf"),
        Candidate("a", "日历 翻月", 0.5, "rrf"),
    ]
    first = lexical_rerank("日历 翻月", fused)
    second = lexical_rerank("日历 翻月", fused)
    assert [c.doc_id for c in first] == [c.doc_id for c in second]
    assert [c.doc_id for c in first] == ["a", "b"]


# ---------------------------------------------------------------------------
# search_in_memory 重排阶段接线
# ---------------------------------------------------------------------------


class _RecordingRerank:
    """测试桩：记录调用并反转候选顺序（显式注入，非源码 fake）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    def rerank(self, query: str, candidates: list[Candidate]) -> list[Candidate]:
        self.calls.append((query, [c.doc_id for c in candidates]))
        return list(reversed(candidates))


def test_search_in_memory_uses_rerank_port_when_injected() -> None:
    from services.retriever.hybrid_search import search_in_memory

    port = _RecordingRerank()
    candidates = [Candidate("c1", "日历 翻月", 0.9), Candidate("c2", "日历 翻月", 0.8)]
    result = search_in_memory(_q(), candidates=candidates, rerank_port=port)
    assert port.calls, "注入 RerankPort 时必须消费端口（修复闲置接线）"
    assert port.calls[0][0] == "日历 翻月"
    assert [c.chunk_ref.split("/")[1].split("#")[0] for c in result.chunks] == [
        "c2",
        "c1",
    ]


def test_search_in_memory_falls_back_to_lexical_and_bumps_snapshot() -> None:
    from services.retriever.hybrid_search import _SNAPSHOT_VERSIONS, search_in_memory

    assert _SNAPSHOT_VERSIONS["rerank"] == "lexical-v2"
    candidates = [
        Candidate("doc-v", "天气 股票 指数 大盘 行情", 0.9),
        Candidate("doc-l", "月视图日历 支持农历显示与翻月", 0.3),
    ]
    result = search_in_memory(_q(intent="日历 翻月 农历"), candidates=candidates)
    assert result.chunks[0].chunk_ref.startswith("corpus/doc-l#")


# ---------------------------------------------------------------------------
# RetrievalService 端口透传
# ---------------------------------------------------------------------------


class _StubCorpusStore:
    def __init__(self, candidates: list[Candidate]) -> None:
        self._candidates = candidates

    def candidates(self, query: RetrievalQuery) -> list[Candidate]:
        return self._candidates


class _StubCorpusObjects:
    def put_summary(self, bundle_id: str, text: str) -> str:
        return f"corpus/{bundle_id}#sha256:stub"

    def get_summary(self, ref: str) -> str:
        return ref


def test_retrieval_service_passes_rerank_port_to_search() -> None:
    from services.retriever.ports import CorpusStorePort
    from services.retriever.service import RetrievalService

    port = _RecordingRerank()
    svc = RetrievalService(
        # cast 仅静态满足 CorpusStorePort，运行时仍是同一个测试替身。
        cast(CorpusStorePort, _StubCorpusStore([Candidate("c1", "日历 翻月", 0.9)])),
        InMemoryAuditLedger(),
        _StubCorpusObjects(),
        rerank=port,  # type: ignore[arg-type]
    )
    svc.search(_q())
    assert port.calls, "RetrievalService.search 必须把 rerank 端口传入检索核心"


# ---------------------------------------------------------------------------
# CLI 门禁
# ---------------------------------------------------------------------------


def test_eval_recall_cli_gate_passes() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_recall.py")],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"门禁应通过：{proc.stdout}\n{proc.stderr}"
    assert "rrf+lexical" in proc.stdout


def test_eval_recall_cli_gate_fails_when_floor_raised() -> None:
    env = dict(os.environ)
    env["WIDGETPILOT_RECALL_FLOOR"] = "1.01"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_recall.py")],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert proc.returncode != 0, "下限抬到不可达时应退出码非 0"


def test_eval_recall_cli_rerank_beats_bm25_baseline() -> None:
    """优化必须可证明：rrf+lexical 配置 hit@3 严格优于 bm25-only 基线。"""
    from services.retriever.eval_recall import compare_configs, load_rows

    rows = load_rows(ROOT / "packages" / "datasets" / "retrieval_golden.jsonl")
    reports = compare_configs(rows, k_values=(3,))
    assert reports["rrf+lexical"].hit_at_k[3] > reports["bm25-only"].hit_at_k[3], (
        "rerank 优化必须可证明: "
        + {k: v.hit_at_k for k, v in reports.items()}.__repr__()
    )
