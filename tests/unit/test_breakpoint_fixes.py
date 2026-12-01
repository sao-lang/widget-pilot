"""断点修复回归测试（contract: f76a7264-breakpoint-fixes）。

覆盖：C1 fork payload 补 trace_id、C3 审计带真实 trace、B1 缓存单层包装+off 门控、
B3 env 网关回填 provider/latency_ms、C5 检索槽 infra 降级护栏、A1 worker 装配
诚实化（HttpCorpusEmbedder 无消费点不构造）。
"""
from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, cast

import pytest

from packages.agent_core.errors import CoreError
from packages.agent_core.types import Candidate
from services.control_plane.turns.branch import BranchService
from services.retriever.service import RetrievalService
from tests.support.adr012 import FakeBranchPort

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# C1/C3：fork 入队 payload 与审计的 trace_id
# ---------------------------------------------------------------------------


class _RecordingAudit:
    """记录 record() 调用（含 trace_id 扩展参数）。"""

    def __init__(self) -> None:
        self.entries: list[dict[str, str]] = []

    def record(self, action: str, user_id: str, task_id: str, detail: str = "",
               trace_id: str = "") -> None:
        self.entries.append({
            "action": action, "user_id": user_id, "task_id": task_id,
            "detail": detail, "trace_id": trace_id,
        })


def test_fork_payload_carries_trace_id() -> None:
    """C1：fork 入队 payload 必带 trace_id（缺字段 = dispatcher KeyError 卡 PEL）。"""
    captured: list[dict[str, str | list[str] | None]] = []
    svc = BranchService(
        FakeBranchPort(turns=[(1, "one"), (2, "two")]),  # type: ignore[arg-type]
        audit=_RecordingAudit(),  # type: ignore[arg-type]
        # cast 仅静态对齐回调签名，运行时仍是同一个 list.append。
        task_enqueuer=cast(Any, captured.append),
    )
    svc.fork("t1", turn_id="turn-2", description="edit", user_id="u1")
    assert captured, "enqueuer 必须被调用"
    payload = captured[0]
    trace_id = payload.get("trace_id")
    assert isinstance(trace_id, str) and trace_id.startswith("trace-"), (
        f"fork payload 缺 trace_id，dispatcher 将 KeyError 卡 PEL: {sorted(payload)}"
    )


def test_branch_audit_records_real_trace() -> None:
    """C3：TURN_EDIT_FORK 审计带分叉生成的真实 trace_id（非 task_id 兜底）。"""
    captured: list[dict[str, str | list[str] | None]] = []
    audit = _RecordingAudit()
    svc = BranchService(
        FakeBranchPort(turns=[(1, "one"), (2, "two")]),  # type: ignore[arg-type]
        audit=audit,  # type: ignore[arg-type]
        # cast 仅静态对齐回调签名，运行时仍是同一个 list.append。
        task_enqueuer=cast(Any, captured.append),
    )
    svc.fork("t1", turn_id="turn-2", description="edit", user_id="u1")
    fork_entries = [e for e in audit.entries if e["action"] == "TURN_EDIT_FORK"]
    assert fork_entries, "TURN_EDIT_FORK 审计必须落"
    assert fork_entries[0]["trace_id"].startswith("trace-"), (
        f"审计 trace_id 失真（=task_id）: {fork_entries[0]}"
    )


def test_pg_branch_audit_signature_accepts_trace_id() -> None:
    """PgBranchAudit.record 签名含可选 trace_id（向后兼容缺省）。"""
    from services.control_plane.turns.pg_branch import PgBranchAudit

    params = inspect.signature(PgBranchAudit.record).parameters
    assert "trace_id" in params, "record() 需支持可选 trace_id 参数"


# ---------------------------------------------------------------------------
# B1：缓存单层包装（deps 不再全量包，off 门控只在 worker 规划端口生效）
# ---------------------------------------------------------------------------


def test_build_deps_model_not_cache_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    """deps.model 必须是裸网关：全量包装违背 ADR-025 口径且 off 门控失效。"""
    from services.orchestrator.deps import build_deps

    for key in ("WIDGETPILOT_MODEL_PROVIDERS", "WIDGETPILOT_PLAN_CACHE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MODEL_ENDPOINT", "http://localhost:1234/v1")
    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    # 隔离：build_deps 会注册并全局冻结能力 REGISTRY——本测试只验缓存包装，
    # 跳过注册避免污染后续测试（blob_reader 注册断言依赖未冻结状态）。
    import packages.agent_core.tools.registry as _registry_mod

    monkeypatch.setattr(_registry_mod, "is_frozen", lambda: True)
    deps = build_deps("postgresql://x", "redis://x")
    from services.orchestrator.model_cache import CachedModelGateway

    assert not isinstance(deps.model, CachedModelGateway), (
        "build_deps 不得全量包装 CachedModelGateway（双包+off 门控失效）"
    )


# ---------------------------------------------------------------------------
# B3：_EnvModelGateway 回填 provider/latency_ms
# ---------------------------------------------------------------------------


def test_env_gateway_backfills_provider_and_latency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.agent_core.types import ModelOutput
    from services.orchestrator import deps as deps_mod

    captured: dict[str, object] = {}

    def _fake_complete(messages, *, tier, stream, endpoint, api_key, model, tools=None):
        captured["model"] = model
        return ModelOutput(content="ok")

    monkeypatch.setattr(deps_mod.model_provider, "complete", _fake_complete)
    gw = deps_mod._EnvModelGateway("http://e", "k", "test-model")
    out = gw.complete([], tier="standard", stream=False)
    assert out.provider == "test-model", f"provider 未回填: {out.provider!r}"
    assert out.latency_ms >= 0 and captured["model"] == "test-model"


# ---------------------------------------------------------------------------
# C5：检索槽 infra 降级护栏
# ---------------------------------------------------------------------------


class _InfraFailStore:
    def candidates(self, query: object) -> list[Candidate]:
        raise CoreError.infra("MODEL_ERROR", "embedding endpoint down")


class _StubObjects:
    def put_summary(self, bundle_id: str, text: str) -> str:
        return f"corpus/{bundle_id}#sha256:stub"

    def get_summary(self, ref: str) -> str:
        return ref


class _StubAudit:
    def __init__(self) -> None:
        self.rows: list[tuple[object, ...]] = []

    def append(self, *args: object) -> None:
        self.rows.append(args)


class _RaisingRerank:
    def rerank(self, query: str, candidates: list[Candidate]) -> list[Candidate]:
        raise CoreError.infra("MODEL_ERROR", "rerank endpoint down")


def _svc(store: object, *, rerank: object | None = None) -> tuple[RetrievalService, _StubAudit]:
    audit = _StubAudit()
    svc = RetrievalService(
        store,  # type: ignore[arg-type]
        audit,  # type: ignore[arg-type]
        _StubObjects(),  # type: ignore[arg-type]
        rerank=rerank,  # type: ignore[arg-type]
        vector_available=False,
    )
    return svc, audit


def _query() -> object:
    from services.retriever.domain import RetrievalQuery

    return RetrievalQuery(
        grid="4x4", widget_type="calendar", capability=("date",),
        spec_hash="s", recipe_version="v3", intent="日历", token_budget=1000,
    )


def test_retrieval_search_degrades_on_infra_error() -> None:
    """C5：语料存储/重排端点 infra 故障 → degraded 空结果 + 审计，不上抛炸生成。"""
    svc, audit = _svc(_InfraFailStore())
    result = svc.search(_query())  # type: ignore[arg-type]
    assert result.empty is True and result.degraded is True
    assert list(result.chunks) == []
    assert audit.rows, "infra 降级必须审计留证"


def test_retrieval_rerank_infra_error_degrades_not_raises() -> None:
    """C5：rerank 端点 infra 故障在 service 层兜住（返回空/degraded）。"""
    from services.retriever.hybrid_search import search_in_memory  # noqa: F401

    store_candidates = [Candidate("c1", "日历 翻月", 0.9)]

    class _OkStore:
        def candidates(self, query: object) -> list[Candidate]:
            return store_candidates

    svc, audit = _svc(_OkStore(), rerank=_RaisingRerank())
    result = svc.search(_query())  # type: ignore[arg-type]
    assert result.empty is True and result.degraded is True
    assert audit.rows


def test_retrieval_business_error_still_raises() -> None:
    """C5 边界：business 类（契约违例）仍上抛——该炸就炸，不静默吞。"""

    class _BusinessFailStore:
        def candidates(self, query: object) -> list[Candidate]:
            raise CoreError.business("CONTRACT_MISMATCH", "bad shape")

    svc, _ = _svc(_BusinessFailStore())
    with pytest.raises(CoreError):
        svc.search(_query())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# A1：worker 装配诚实化（HttpCorpusEmbedder 无消费点不构造）
# ---------------------------------------------------------------------------


def test_worker_assembly_no_idle_embedder() -> None:
    """A1：worker 不得构造无消费点的 HttpCorpusEmbedder（O8 落地前）。"""
    source = (ROOT / "services" / "orchestrator" / "worker.py").read_text(encoding="utf-8")
    assert "HttpCorpusEmbedder(" not in source, (
        "HttpCorpusEmbedder 生产零消费（向量召回=O8 缺口），装配即闲置+说谎 vector_available"
    )
