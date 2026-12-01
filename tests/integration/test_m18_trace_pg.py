"""M18 真 PG 端到端：run()（FakeModel）→ PgSpanTracer 落 trace_span → 聚合 TraceView。

覆盖设计 §8.2 V1（状态派生）/V3（对齐单调）/V9（导出）/V10（hash 链）/V11（越权）/V17（幂等）。
PG 不可达则 skip（不冒充通过）。前置：迁移 0026。
"""
from __future__ import annotations

import uuid
from typing import Any, cast

import pytest

from packages.agent_core.injection import Deps, ModelGateway
from packages.agent_core.loop.run import run
from packages.agent_core.types import Input, ModelOutput, Usage
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import (
    AgentEventHistoryRow,
    GuardHit,
    Session,
)
from services.control_plane.traces.aggregator import (
    build_trace_view,
    export_trace,
    list_session_traces,
)
from services.control_plane.traces.span_sink import PgSpanTracer
from tests.conftest import FakeModel
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"

pytestmark = pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")


def _clean() -> None:
    with pg_connection(PG_DSN) as conn:
        pg_execute(conn, "TRUNCATE trace_span, trace_export_record")
        pg_execute(conn, "DELETE FROM agent_event_history WHERE session_id = 'sess-m18'")
        pg_execute(conn, "DELETE FROM guard_hit WHERE session_id = 'sess-m18'")
        pg_execute(conn, "DELETE FROM cost_ledger WHERE session_id = 'sess-m18'")
        pg_execute(conn, "DELETE FROM sessions WHERE id = 'sess-m18'")
        pg_execute(conn, "DELETE FROM audit_event WHERE session_id = 'sess-m18'")


def _write_history(dsn: str, session_id: str, bus_events: list, trace_id: str) -> None:
    """把内存 bus 事件按运行时 trace_id 落 agent_event_history（ADR-008 通道）。"""
    from sqlalchemy import insert as sa_insert

    factory = make_session_factory(dsn)
    with session_scope(factory) as session:
        for e in bus_events:
            session.execute(sa_insert(AgentEventHistoryRow).values(
                seq=int(e.seq),
                session_id=session_id,
                run_id=str(getattr(e, "runId", "run-m18")),
                kind=str(getattr(e, "kind", "")),
                phase=str(getattr(e, "phase", "")),
                payload=dict(getattr(e, "payload", {}) or {}),
                trace_id=str(getattr(e, "traceId", "")) or trace_id,
            ))


def test_trace_end_to_end_view_export_and_authz(
    fake_model: FakeModel, checkpoint_store, idem_store, event_bus, clock, lease_provider
) -> None:
    """V1/V3/V9/V10/V11/V17：span 采集 → 聚合 → 导出幂等 → 越权 403。"""
    _clean()
    factory = make_session_factory(PG_DSN)
    with session_scope(factory) as session:
        session.add(Session(id="sess-m18", user_id="u-m18"))

    model = fake_model
    model.set_script([
        ModelOutput(
            content='{"signal":"DONE","bundle_ref":"b-m18-1","reason":"OK"}',
            usage=Usage(120, 30),
        ),
    ])
    deps = Deps(
        model=model,  # type: ignore[arg-type]
        checkpoint_store=checkpoint_store,
        idempotency_store=idem_store,
        event_bus=event_bus,
        clock=clock,
        lease_provider=lease_provider,
        tracer=PgSpanTracer(PG_DSN),  # M18 真实 span 采集
    )
    state = run(
        "sess-m18", f"run-m18-{uuid.uuid4().hex[:6]}",
        Input(text="做一个 4x4 月视图日历", grid="4x4"),
        deps,
    )
    assert state.terminal is not None

    # span 已落库（CALL_MODEL + TERMINAL/DONE），trace_id 与事件同源
    from sqlalchemy import select as sa_select

    from services.control_plane.models import TraceSpan

    with session_scope(factory) as session:
        spans = session.scalars(sa_select(TraceSpan)).all()
    spans = [s for s in spans if s.session_id == "sess-m18"]
    assert len(spans) >= 2
    trace_id = spans[0].trace_id
    segments = {s.segment for s in spans}
    assert "CALL_MODEL" in segments and "TERMINAL/DONE" in segments

    # 事件历史落库（bus 事件 + 运行时 trace_id）——ADR-008 通道的测试形态
    _write_history(PG_DSN, "sess-m18", deps.event_bus.all(), trace_id)

    # 一条 guard_hit（创世 prev_hash = 64 个 "0"，对齐 M06 _GENESIS；decision 值域
    # REJECT/MASK/AWAIT，取 MASK=脱敏放行；stage 迁移固定 INPUT）
    with session_scope(factory) as session:
        session.add(GuardHit(
            session_id="sess-m18", run_id=spans[0].run_id,
            hit_type="PII", rule_id="r-1", judgement="j", excerpt="x",
            stage="INPUT", decision="MASK", trace_id=trace_id,
            prev_hash="0" * 64, row_hash="h-genesis",
        ))

    view = build_trace_view(PG_DSN, trace_id, "u-m18")
    assert view.trace_id == trace_id
    assert len(view.pipeline) == 14  # 14 步管线（V1）
    assert view.outcome == "OK"
    assert view.hash_chain_ok is True  # V10 正向：链成立
    assert any(s.segment == "CALL_MODEL" for s in view.spans)
    seqs = [a.seq for a in view.alignment]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))  # V3 单调无重叠
    assert view.data_upto_seq > 0

    # V11：越权（他人用户）→ PermissionError（router 层映射 403）
    with pytest.raises(PermissionError):
        build_trace_view(PG_DSN, trace_id, "u-other")

    # R8：会话 trace 清单
    # cast 仅静态收口 JsonObject 返回类型；运行时值与断言完全不变。
    listing = cast(dict[str, Any], list_session_traces(PG_DSN, "sess-m18", "u-m18"))
    assert listing["items"] and listing["items"][0]["trace_id"] == trace_id

    _clean()


def _s3_available() -> bool:
    """S3(MinIO) 可用探针：9000 端口连通才跑导出断言（环境阻断不假绿）。"""
    import socket

    with socket.socket() as sock:
        sock.settimeout(1.0)
        return sock.connect_ex(("127.0.0.1", 9000)) == 0


@pytest.mark.skipif(not _s3_available(), reason="S3(MinIO) 未就绪（环境阻断：镜像源拒绝，不假绿）")
def test_trace_export_idempotent_and_audited(
    fake_model: FakeModel, checkpoint_store, idem_store, event_bus, clock, lease_provider
) -> None:
    """V9/V17：导出幂等（同一 export_ref）+ TRACE_EXPORT 审计留证。"""
    _clean()
    factory = make_session_factory(PG_DSN)
    with session_scope(factory) as session:
        session.add(Session(id="sess-m18", user_id="u-m18"))

    model = fake_model
    model.set_script([
        ModelOutput(content='{"signal":"DONE","bundle_ref":"b-m18-2"}', usage=Usage(9, 3)),
    ])
    deps = Deps(
        # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个 FakeModel。
        model=cast(ModelGateway, model),
        checkpoint_store=checkpoint_store, idempotency_store=idem_store,
        event_bus=event_bus, clock=clock, lease_provider=lease_provider,
        tracer=PgSpanTracer(PG_DSN),
    )
    run("sess-m18", f"run-m18-exp-{uuid.uuid4().hex[:6]}",
        Input(text="2x2 时钟", grid="2x2"), deps)

    from sqlalchemy import select as sa_select

    from services.control_plane.models import TraceSpan

    with session_scope(factory) as session:
        spans = session.scalars(
            sa_select(TraceSpan).where(TraceSpan.session_id == "sess-m18")
        ).all()
    trace_id = spans[0].trace_id

    exp1 = export_trace(PG_DSN, trace_id, "u-m18")
    exp2 = export_trace(PG_DSN, trace_id, "u-m18")
    assert exp1["export_ref"] == exp2["export_ref"]

    from services.control_plane.models import AuditEvent

    with session_scope(factory) as session:
        audits = session.scalars(
            sa_select(AuditEvent).where(AuditEvent.session_id == "sess-m18")
        ).all()
    assert any(a.action == "TRACE_EXPORT" for a in audits)
    _clean()
