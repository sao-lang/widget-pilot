"""M18 Trace 只读聚合：四表（trace_span / agent_event_history / guard_hit / cost_ledger）→ TraceView。

设计 §4.1【契约约定】；纯只读（除导出缓存对象外零写副作用，I1）。
TraceView / SpanNode / PipelineNode 的 schema 契约物化到
`packages/contracts/trace_view.schema.json`（与 Pydantic 模型同步测试强制）。
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import cast

from pydantic import BaseModel
from sqlalchemy import select

from packages.agent_core.types import JsonObject
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import (
    AgentEventHistoryRow,
    CostLedger,
    GuardHit,
    Session,
    TraceExportRecord,
    TraceSpan,
)
from services.control_plane.traces.align import (
    SpanStatus,
    build_alignment,
    derive_span_status,
)

_EXPORT_EXPIRES_S = 300
# 14 步管线节点（设计 §0.2；证据来源见 _derive_pipeline）
PIPELINE_STEPS: tuple[tuple[str, str], ...] = (
    ("1", "input"), ("2", "attachment"), ("3", "semantic_check"),
    ("4", "guard_input"), ("5", "intent_routing"), ("6", "context_assembly"),
    ("7", "generation"), ("8", "guard_output"), ("9", "contract_check"),
    ("10", "sandbox"), ("11", "bundle"), ("12", "card_render"),
    ("13", "corpus_reflow"), ("14", "audit_cost"),
)


class SpanNodeModel(BaseModel):
    """瀑布图节点（§5.1 SpanNode）。"""

    span_id: str
    parent_span_id: str | None = None
    segment: str
    name: str
    seq: int
    start_ts: str
    end_ts: str | None = None
    duration_ms: int | None = None
    status: str
    attrs: JsonObject = {}


class PipelineNodeModel(BaseModel):
    """管线图节点（§5.1 PipelineNode）。"""

    step_no: str
    name: str
    status: str
    evidence: JsonObject = {}


class AlignEntryModel(BaseModel):
    """seq ↔ span_id 对齐条目（§3.4A）。"""

    seq: int
    span_id: str | None = None


class AgentEventSummaryModel(BaseModel):
    """事件摘要行（18 种 kind；未知 kind 原样透传渲染灰块，I9）。"""

    seq: int
    kind: str
    phase: str
    payload: JsonObject = {}


class GuardHitView(BaseModel):
    """护栏命中明细（I8：判据 + 原文引用）。"""

    hit_type: str
    rule_id: str
    judgement: str
    excerpt: str
    stage: str
    decision: str
    created_at: str


class CostView(BaseModel):
    """成本账视图（按 run 聚合）。"""

    run_id: str
    model_tier: str
    tokens: int
    iterations: int
    tool_calls: int
    sandbox_minutes: float
    generation_path: str


class TraceViewModel(BaseModel):
    """一次查询返回的完整视图模型（§5.1 TraceView）。"""

    trace_id: str
    session_id: str
    run_ids: list[str]
    pipeline: list[PipelineNodeModel]
    spans: list[SpanNodeModel]
    alignment: list[AlignEntryModel]
    events: list[AgentEventSummaryModel]
    guard_hits: list[GuardHitView]
    costs: list[CostView]
    outcome: str
    reason_code: str | None = None
    hash_chain_ok: bool
    data_upto_seq: int


_GUARD_GENESIS_HASH = "0" * 64
"""guard_hit 链创世 prev_hash（M06 PgGuardHitStore._GENESIS，保持同源常量）。"""


def _verify_guard_chain(hits: list[GuardHit]) -> bool:
    """guard_hit prev_hash 链链接性校验（I4：本行 prev_hash == 前行 row_hash）。"""
    prev_row_hash = _GUARD_GENESIS_HASH
    for row in hits:
        if row.prev_hash != prev_row_hash:
            return False
        prev_row_hash = row.row_hash
    return True


def _derive_pipeline(
    spans: list[TraceSpan],
    events: list[AgentEventHistoryRow],
    hits: list[GuardHit],
) -> list[PipelineNodeModel]:
    """14 步管线节点状态派生（证据齐全才 OK，缺证据 SKIPPED，不发明状态，I7）。"""
    kinds = {e.kind for e in events}
    error_kinds = {e.seq for e in events if e.kind == "error"}
    repair_seqs = {s.seq for s in spans if s.segment == "REPAIR"}
    # decision 值域 = REJECT/MASK/AWAIT（M06 HitDecision）：仅 REJECT 是拦截，
    # MASK（脱敏放行）/AWAIT（挂起等澄清）是业务正常路径（B2 修复：原全量取反误判）
    denied = any(h.decision == "REJECT" for h in hits)
    # degraded 只作用于检索类步骤（context_assembly：retrieval/context 事件载荷含
    # degraded）——不再全局传播污染其他步骤（拷问修复 M2）
    degraded_retrieval = any(
        "degraded" in json.dumps(e.payload, default=str)
        for e in events if e.kind in ("retrieval", "context")
    )

    def _st(executed: bool, failed: bool = False, repaired: bool = False,
            denied_here: bool = False, degraded_here: bool = False) -> SpanStatus:
        # denied/degraded 只作用于传入它的步骤，不跨步骤污染
        return derive_span_status(
            executed=executed, denied=denied_here,
            failed=failed, repaired=repaired, degraded=degraded_here,
        )

    out: list[PipelineNodeModel] = []
    for step_no, name in PIPELINE_STEPS:
        if name == "input":
            status = _st(bool(spans) or bool(events))
        elif name == "attachment":
            status = _st(any("attachment" in k for k in kinds))
        elif name == "guard_input":
            # stage 迁移固定 INPUT（0007）；hits 存在且含 REJECT 才 DENIED
            status = _st(bool(hits) or "guard" in kinds,
                         denied_here=denied)
        elif name == "intent_routing":
            status = _st("routing" in kinds or "reasoning" in kinds or bool(spans))
        elif name == "context_assembly":
            status = _st("retrieval" in kinds or "context" in kinds,
                         degraded_here=degraded_retrieval)
        elif name == "generation":
            has_model = any(s.segment == "CALL_MODEL" for s in spans)
            status = _st(has_model or "spec" in kinds or "code" in kinds,
                         repaired=bool(repair_seqs))
        elif name == "guard_output":
            # 出护栏证据走 validation 事件（M08）；stage 恒 INPUT 不作依据
            status = _st("validation" in kinds or "guard" in kinds)
        elif name == "contract_check":
            status = _st("validation" in kinds)
        elif name == "sandbox":
            status = _st("sandbox" in kinds)
        elif name == "bundle":
            status = _st("artifact" in kinds)
        elif name == "card_render":
            status = _st("artifact" in kinds)  # 渲染在前端，采集侧同 artifact 证据
        elif name == "corpus_reflow":
            status = _st("corpus" in kinds)
        elif name == "audit_cost":
            status = _st("cost" in kinds, failed=bool(error_kinds))
        else:  # pragma: no cover - 枚举闭合
            status = "SKIPPED"
        out.append(PipelineNodeModel(step_no=step_no, name=name, status=status,
                                     evidence={}))
    return out


def build_trace_view(dsn: str, trace_id: str, user_id: str) -> TraceViewModel:
    """四表聚合 → TraceView（§4.1 GET /api/traces/{traceId} 的服务端实现）。

    Raises:
        LookupError: trace 不存在（404）；PermissionError: 非本人（403，不区分存在性）。
    """
    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        spans = list(session.scalars(
            select(TraceSpan).where(TraceSpan.trace_id == trace_id).order_by(TraceSpan.seq)
        ).all())
        if not spans:
            raise LookupError(f"trace not found: {trace_id}")
        session_id = spans[0].session_id
        run_ids = sorted({s.run_id for s in spans})
        owner = session.get(Session, session_id)
        if owner is None or owner.user_id != user_id:
            raise PermissionError(f"trace owner mismatch: {trace_id}")
        events = list(session.scalars(
            select(AgentEventHistoryRow)
            .where(AgentEventHistoryRow.trace_id == trace_id)
            .order_by(AgentEventHistoryRow.seq)
        ).all())
        hits = list(session.scalars(
            select(GuardHit).where(GuardHit.trace_id == trace_id).order_by(GuardHit.id)
        ).all())
        costs = list(session.scalars(
            select(CostLedger).where(CostLedger.session_id == session_id,
                                     CostLedger.run_id.in_(run_ids))
        ).all())

    span_nodes: list[SpanNodeModel] = []
    for s in spans:
        span_attrs = dict(s.attributes) if isinstance(s.attributes, dict) else {}
        duration = (
            int((s.end_ts - s.start_ts).total_seconds() * 1000)
            if s.end_ts is not None else None
        )
        span_nodes.append(SpanNodeModel(
            span_id=s.span_id, parent_span_id=s.parent_span_id,
            segment=s.segment, name=s.segment, seq=int(s.seq),
            start_ts=s.start_ts.isoformat(),
            end_ts=s.end_ts.isoformat() if s.end_ts else None,
            duration_ms=duration,
            status=derive_span_status(
                executed=True, denied=False,
                failed=bool(span_attrs.get("error")),
                repaired=s.segment == "REPAIR",
                degraded=False,
            ),
            attrs=dict(span_attrs),
        ))
    alignment = build_alignment(
        [(s.span_id, int(s.seq)) for s in spans], [int(e.seq) for e in events]
    )
    terminal_error = next((e for e in events if e.kind == "error"), None)
    outcome: SpanStatus = (
        "FAILED" if terminal_error is not None else
        ("OK" if any(e.kind == "done" for e in events) else "SKIPPED")
    )
    reason_code = ""
    if terminal_error is not None:
        payload = dict(terminal_error.payload) if isinstance(terminal_error.payload, dict) else {}
        # run.py 终态 payload 形态 = {"terminal": {snapshot}}（B3 修复：嵌套取值）
        terminal = payload.get("terminal")
        source = terminal if isinstance(terminal, dict) else payload
        reason_code = str(source.get("reason_code", source.get("code", "")))
    view = TraceViewModel(
        trace_id=trace_id,
        session_id=session_id,
        run_ids=run_ids,
        pipeline=_derive_pipeline(spans, events, hits),
        spans=span_nodes,
        alignment=cast("list[AlignEntryModel]", alignment),
        events=[AgentEventSummaryModel(
            seq=int(e.seq), kind=e.kind, phase=e.phase,
            payload=dict(e.payload) if isinstance(e.payload, dict) else {},
        ) for e in events],
        guard_hits=[GuardHitView(
            hit_type=h.hit_type, rule_id=h.rule_id, judgement=h.judgement,
            excerpt=h.excerpt, stage=h.stage, decision=h.decision,
            created_at=h.created_at.isoformat(),
        ) for h in hits],
        costs=[CostView(
            run_id=c.run_id, model_tier=c.model_tier, tokens=int(c.tokens),
            iterations=int(c.iterations), tool_calls=int(c.tool_calls),
            sandbox_minutes=float(c.sandbox_minutes),
            generation_path=c.generation_path,
        ) for c in costs],
        outcome=outcome,
        reason_code=reason_code or None,
        hash_chain_ok=_verify_guard_chain(list(hits)),
        data_upto_seq=max((int(e.seq) for e in events), default=0),
    )
    return view


def build_export(view: TraceViewModel) -> tuple[bytes, str]:  # purity-exempt: dsn 参数已删除（view 自足）
    """构建导出证据包（I4：导出前 hash 链校验，失败抛 CONTRACT_MISMATCH）。

    Returns:
        (payload_bytes, content_hash)。
    """
    from packages.agent_core.errors import CoreError

    if not view.hash_chain_ok:
        raise CoreError.business(
            "CONTRACT_MISMATCH", "trace hash chain verification failed", view.trace_id
        )
    manifest_refs: list[str] = []
    for span in view.spans:
        for key, value in span.attrs.items():
            if key.endswith("_ref") and isinstance(value, str) and "/" in value:
                manifest_refs.append(f"{key}={value}")
    now = datetime.now(UTC).isoformat()
    # 幂等键纪律（V17）：content_hash 只覆盖确定性内容——exported_at/verified_at
    # 等时间戳只进 payload 不进 hash，否则两次导出 hash 恒不同、export_ref 永不
    # 复用（实测存量缺陷：幂等断言必挂）。
    canonical = {
        "format_version": "1.0",
        "trace_id": view.trace_id,
        "session_id": view.session_id,
        "run_ids": view.run_ids,
        "view": json.loads(view.model_dump_json()),
        "events": [e.model_dump() for e in view.events],  # 事件摘要全量（payload 内联）
        "hash_chain": {"chain_ok": view.hash_chain_ok},
        "manifest_refs": sorted(set(manifest_refs)),
        "exported_by": "m18",
    }
    content_hash = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    export = {
        **canonical,
        "hash_chain": {**canonical["hash_chain"], "verified_at": now},
        "exported_at": now,
    }
    payload = json.dumps(export, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return payload, content_hash


def export_trace(dsn: str, trace_id: str, user_id: str) -> JsonObject:
    """幂等导出：内容 hash 为缓存键；重复导出返回同一 export_ref（V17）。

    Returns:
        {download_url(对象 key), expires_in, export_ref}。
    """
    view = build_trace_view(dsn, trace_id, user_id)
    payload, content_hash = build_export(view)
    export_key = f"trace-export/{user_id}/{trace_id}/{content_hash}.json"
    from packages.agent_core.errors import CoreError
    from packages.contracts.enums import ReasonCode
    from services.control_plane.attachments.s3_store import S3ObjectStore

    store = S3ObjectStore()
    try:
        store.put_derived(f"trace-export/{user_id}/{trace_id}", f"{content_hash}.json", payload)
    except Exception as exc:
        # M18 不新增 ReasonCode，沿用 MODEL_ERROR + retryable 语义，router 映射 503）
        raise CoreError.infra(
            ReasonCode.MODEL_ERROR, f"object storage unavailable: {exc}"
        ) from exc
    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        existing = session.get(TraceExportRecord, export_key)
        if existing is None:
            session.add(TraceExportRecord(
                export_ref=export_key, trace_id=trace_id, user_id=user_id,
                content_hash=content_hash,
            ))
    # 导出操作写审计（§7：TRACE_EXPORT + content_hash）——必须经 PgAuditLedger.append
    # 走 prev_hash/chain_hash 链（B4 修复：ORM 直插空链值会断 audit hash 链）
    from services.control_plane.audit.pg_ledger import PgAuditLedger

    PgAuditLedger(dsn).append(
        user_id, view.session_id, "TRACE_EXPORT", "OK",
        {"trace_id": trace_id, "content_hash": content_hash}, trace_id,
    )
    return {
        "download_url": export_key,
        "expires_in": _EXPORT_EXPIRES_S,
        "export_ref": export_key,
        "content_hash": content_hash,
    }


def latest_trace_id(dsn: str, session_id: str) -> str:
    """按会话反查最新 trace_id（C2，contract f76a7264-breakpoint-fixes）。

    澄清重入对同一 run 续跑，应继承原 trace 而非新建（否则原 trace 缺后半段，
    违背 dispatcher"意图/护栏/模型/终态同 trace"口径）。无 span 时返回空串，
    由调用方回落新建——不编造。
    """
    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        span = session.scalars(
            select(TraceSpan)
            .where(TraceSpan.session_id == session_id)
            .order_by(TraceSpan.seq.desc())
            .limit(1)
        ).first()
        return span.trace_id if span is not None else ""


def list_session_traces(dsn: str, session_id: str, user_id: str) -> JsonObject:
    """会话 trace 清单（§4.1 GET /api/sessions/{id}/traces；游标分页留 cursor 语义）。"""
    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        owner = session.get(Session, session_id)
        if owner is None or owner.user_id != user_id:
            raise PermissionError(f"session owner mismatch: {session_id}")
        spans = session.scalars(
            select(TraceSpan).where(TraceSpan.session_id == session_id)
            .order_by(TraceSpan.start_ts)
        ).all()
        events = session.scalars(
            select(AgentEventHistoryRow)
            .where(AgentEventHistoryRow.session_id == session_id)
            .order_by(AgentEventHistoryRow.seq)
        ).all()
    by_trace: dict[str, list[TraceSpan]] = {}
    for s in spans:
        by_trace.setdefault(s.trace_id, []).append(s)
    events_by_trace: dict[str, int] = {}
    for e in events:
        if e.trace_id:
            events_by_trace[e.trace_id] = max(events_by_trace.get(e.trace_id, 0), int(e.seq))
    items: list[JsonObject] = []
    for trace_id, rows in sorted(by_trace.items()):
        repair = sum(1 for r in rows if r.segment == "REPAIR")
        items.append({
            "trace_id": trace_id,
            "session_id": session_id,
            "span_count": len(rows),
            "repair_count": repair,
            "started_at": rows[0].start_ts.isoformat(),
            "ended_at": (
                rows[-1].end_ts.isoformat() if rows[-1].end_ts else None
            ),
            "data_upto_seq": events_by_trace.get(trace_id, 0),
        })
    return cast(JsonObject, {"items": items, "next_cursor": None})


def search_traces(
    dsn: str,
    user_id: str,
    *,
    since: str | None = None,
    until: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    node_type: str | None = None,
    importance: str | None = None,
    limit: int = 100,
) -> JsonObject:
    """ADR-028 目标11：跨会话 trace 查询（多条件筛选 + 分页）。

    筛选：since/until（ISO 日期）、session_id、task_id（attributes.task_id）、
    node_type / importance（attributes JSONB 内的收编字段）。
    越权防线：session_id 给定走 owner 校验；不给定时仅返回该用户会话的 trace
    （join Session 表 owner 过滤，不跨租户泄漏）。
    """
    from datetime import datetime as _dt

    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        owned_ids = select(Session.id).where(Session.user_id == user_id)
        stmt = (
            select(TraceSpan.trace_id, TraceSpan.session_id)
            .where(TraceSpan.session_id.in_(owned_ids))
            .distinct()
        )
        if session_id:
            stmt = stmt.where(TraceSpan.session_id == session_id)
        if since:
            stmt = stmt.where(TraceSpan.start_ts >= _dt.fromisoformat(since))
        if until:
            stmt = stmt.where(TraceSpan.start_ts <= _dt.fromisoformat(until))
        if node_type:
            stmt = stmt.where(TraceSpan.attributes["node_type"].astext == node_type)
        if importance:
            stmt = stmt.where(TraceSpan.attributes["importance"].astext == importance)
        if task_id:
            stmt = stmt.where(TraceSpan.attributes["task_id"].astext == task_id)
        rows = session.execute(stmt.limit(limit)).all()
        return cast(JsonObject, {
            "items": [
                {"trace_id": r.trace_id, "session_id": r.session_id}
                for r in rows
            ],
            "next_cursor": None,
        })


__all__ = [
    "AgentEventSummaryModel",
    "AlignEntryModel",
    "CostView",
    "GuardHitView",
    "PipelineNodeModel",
    "SpanNodeModel",
    "TraceViewModel",
    "build_export",
    "build_trace_view",
    "export_trace",
    "list_session_traces",
    "search_traces",
]
