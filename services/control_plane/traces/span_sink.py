"""M18 span 生产端：PgSpanTracer 把 M03 Tracer 协议落到 trace_span 表（M11 拥有表）。

原 G1 缺口闭环：`Deps.tracer` 曾恒 NoOp（trace_span 只有写入口无生产 span 源）。
本实现读取 `packages.agent_core.loop.run.run_trace_context`（(session_id, run_id,
trace_id)，由 run() 在生成 trace_id 后设置、finally 复位）给 span 行打归属；
上下文缺席（如纯单测直接调 tracer）时 span 退化为 NoOp——不编造归属。

采集失败隔离：写 PG 失败只告警不打挂 run 主链（观测失败不改变业务终态，
与 M11 on_terminal 的隔离语义一致）。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Self
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from packages.agent_core.loop.run import run_trace_context
from packages.agent_core.types import JsonObject, JsonValue
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import TraceSpan

logger = logging.getLogger(__name__)


def _as_int(value: JsonValue) -> int | None:
    """seq 属性收窄；非法形状返回 None（写行时跳过该 span，不伪造 0 对齐）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


class PgSpanTracer:
    """M03 ``Tracer`` 协议的 PG 生产实现（无状态，可并发）。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN（每 span 开短 Session，span 频率低无连接压力）。"""
        self._factory = make_session_factory(dsn)

    def span(self, name: str, **attrs: JsonValue) -> _PgSpan:
        """创建一个 span；进入时取上下文与时间戳，退出时落一行 trace_span。"""
        return _PgSpan(self._factory, name, dict(attrs))


class _PgSpan:
    """单 span 生命周期：__enter__ 记起点，__exit__ 写行（失败只告警）。"""

    def __init__(self, factory: sessionmaker[Session], name: str, attrs: JsonObject) -> None:
        self._factory = factory
        self._name = name
        self._attrs: JsonObject = dict(attrs)
        self._span_id = f"span-{uuid4().hex[:16]}"
        self._start_ts: datetime | None = None
        self._ctx: tuple[str, str, str] | None = None

    def __enter__(self) -> Self:
        self._start_ts = datetime.now(UTC)
        self._ctx = run_trace_context.get()
        return self

    def set_attribute(self, key: str, value: JsonValue) -> None:
        """写一个 span 属性（如 CALL_MODEL 的 tokens）。"""
        self._attrs[key] = value

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        """落一行 trace_span；上下文缺席 / 写库失败均不打挂业务。

        traceback 参数为 Span 协议签名载体（异常信息已在 attrs["error"] 落证）。
        """
        if self._ctx is None:
            return  # 无归属上下文（run() 之外直接调 tracer）→ 丢弃，不编造
        session_id, run_id, trace_id = self._ctx
        end_ts = datetime.now(UTC)
        if exc_type is not None:
            self._attrs["error"] = f"{exc_type.__name__}: {str(exc_value)[:200]}"
        span_seq = _as_int(self._attrs.get("seq", 0))
        if span_seq is None:
            logger.warning("trace span dropped: invalid seq attr for %s", self._name)
            return
        try:
            from sqlalchemy import insert as sa_insert

            with session_scope(self._factory) as session:
                session.execute(
                    sa_insert(TraceSpan).values(
                        span_id=self._span_id,
                        parent_span_id=None,
                        trace_id=trace_id,
                        session_id=session_id,
                        run_id=run_id,
                        seq=span_seq,
                        phase=str(self._attrs.get("phase", "")),
                        segment=self._name,
                        start_ts=self._start_ts,
                        end_ts=end_ts,
                        attributes=self._attrs,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 采集失败隔离（不改变业务终态）
            logger.warning("trace span write failed: %s", exc)


__all__ = ["PgSpanTracer"]
