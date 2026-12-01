"""ADR-006 §6.2 统一 seq 域 + 类型化事件发射（生产真实 Redis 原子 INCR）。

事件 seq 由 ``wp:eventseq:{session_id}`` 的 Redis INCR 统一分配，M04 loop、
M05 sink、Coordinator、子任务共用这一域；首次用 max(session.last_seq, 事件窗口
最大 seq) 一次性 seed。``next_seq``（事件重算）降级为 seed 兜底，不再作运行时
分配器——解决并发写撞号（原 next_seq 从 bus.all() 取 max+1，并发必然撞）。

ADR-031：计数器与事件 Stream key 都有 TTL（闲置自动回收）；计数器在 key 缺失
（TTL 过期 / 显式删除 / Redis 重建）时由 ``SeqWatermarkPort`` 从 PG 历史事件
恢复水位再 INCR——seq 不回退，SSE 去重/续传与 trace 对齐不被破坏。水位端口
是必需配置：缺失时拒绝猜测「全新会话」，直接 fail-fast（不留静默撞号窗口）。
"""
from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable
from uuid import uuid4

import redis

from packages.agent_core.events import seq as events_seq
from packages.agent_core.injection import EventBus, SeqAllocator
from packages.agent_core.types import AgentEvent, JsonObject
from services.control_plane.sessions.history import AgentEventHistoryPort
from services.orchestrator.op_timing import slow_redis_op

logger = logging.getLogger(__name__)

SEQ_KEY_PREFIX = "wp:eventseq:"
"""统一 seq 域前缀（每 session 一个原子计数器）。"""

EVENT_STREAM_KEY_PREFIX = "checkpoint:events:"
"""实时事件 Stream key 前缀（与 RedisEventBus / 治理清理共用，ADR-031）。"""

_ENV_EVENT_TTL = "WIDGETPILOT_EVENT_KEY_TTL_SECONDS"
DEFAULT_EVENT_KEY_TTL_SECONDS = 7 * 24 * 3600
"""事件类 Redis key 默认闲置 TTL（7 天）；活跃会话每次写都刷新。"""

# ADR-031：Lua 保证「INCR + EXPIRE」「SETNX + EXPIRE」「水位抬高 + EXPIRE」
# 各自原子；并发进程看到缺失计数器时以条件 SET（只升不降）恢复水位，绝不撞号。
SEQ_NEXT_LUA = """
local v = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
return v
"""
SEQ_SEED_LUA = """
local created = redis.call('SETNX', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return created
"""
SEQ_RAISE_LUA = """
local v = tonumber(redis.call('GET', KEYS[1]) or '0')
local floor = tonumber(ARGV[1])
if v < floor then
  redis.call('SET', KEYS[1], floor)
  v = floor
end
redis.call('EXPIRE', KEYS[1], ARGV[2])
return v - 1
"""


def load_event_key_ttl() -> int:
    """读取事件 key TTL 配置（缺配置用默认值，非正数/非整数 fail-fast）。"""
    raw = os.getenv(_ENV_EVENT_TTL, "")
    if not raw:
        return DEFAULT_EVENT_KEY_TTL_SECONDS
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"{_ENV_EVENT_TTL} 必须是正整数秒，实际 {raw!r}"
        ) from exc
    if value <= 0:
        raise RuntimeError(
            f"{_ENV_EVENT_TTL} 必须是正整数秒，实际 {value}"
        )
    return value


def stream_key_for(session_id: str) -> str:
    """按会话生成事件 Stream key（结构性前缀集中一处，ADR-031）。"""
    return EVENT_STREAM_KEY_PREFIX + session_id


@runtime_checkable
class SeqWatermarkPort(Protocol):
    """seq 水位端口（ADR-031）：返回该会话历史事件最大 seq，无事件返回 -1。"""

    def max_seq(self, session_id: str) -> int:
        """权威水位（PG agent_event_history 的 MAX(seq)）。"""
        ...


class HistorySeqWatermark:
    """把既有 AgentEventHistoryPort 适配成 seq 水位端口（生产真实 PG）。"""

    def __init__(self, history: AgentEventHistoryPort) -> None:
        self._history = history

    def max_seq(self, session_id: str) -> int:
        rows = self._history.query(session_id, None, 1)
        return int(rows[0].seq) if rows else -1


class RedisSeqAllocator:
    """Redis 原子 seq 分配器（生产真实实现；无 fake 降级）。

    ADR-031：key 缺失时先按持久水位自愈（抬高计数器），再返回 seq；
    INCR/EXPIRE 与条件 SET 都在 Lua 内原子完成，多进程并发不撞号。
    """

    def __init__(
        self,
        redis_url: str,
        watermark: SeqWatermarkPort | None = None,
        ttl_seconds: int | None = None,
    ) -> None:
        """注入 Redis URL、可选水位端口与 TTL（缺省从环境读，非正数 fail-fast）。"""
        ttl = load_event_key_ttl() if ttl_seconds is None else int(ttl_seconds)
        if ttl <= 0:
            raise RuntimeError(f"事件 key TTL 必须为正整数秒，实际 {ttl}")
        self._url = redis_url
        self._watermark = watermark
        self._ttl = ttl
        self._client: redis.Redis | None = None

    def _conn(self) -> redis.Redis:
        if self._client is None:
            self._client = redis.from_url(self._url)
        return self._client

    def _max_seq(self, session_id: str) -> int:
        """取持久水位（PG 历史）；未注入端口时 fail-fast，不用弱水位猜。"""
        if self._watermark is None:
            raise RuntimeError(
                "seq 水位端口未注入：计数器 key 缺失时无法安全恢复，"
                "拒绝从 0 重数（ADR-031；请注入 HistorySeqWatermark）"
            )
        return self._watermark.max_seq(session_id)

    def seed(self, session_id: str, value: int) -> None:
        """一次性 seed：仅在计数器不存在时写入（SETNX 语义），并刷新 TTL。"""
        conn = self._conn()
        key = SEQ_KEY_PREFIX + session_id
        with slow_redis_op("seq.seed", session_id=session_id):
            conn.eval(SEQ_SEED_LUA, 1, key, int(value), self._ttl)

    def next(self, session_id: str) -> int:
        """原子增一并返回新 seq（0-based）；计数器缺失时先恢复持久水位。"""
        key = SEQ_KEY_PREFIX + session_id
        with slow_redis_op("seq.next", session_id=session_id):
            conn = self._conn()
            value = int(conn.eval(SEQ_NEXT_LUA, 1, key, self._ttl))
            if value != 1:
                return value - 1
            # INCR 返回 1 = 该 key 此前不存在（TTL 过期 / DEL / Redis 重建）。
            # 水位 W 的最大已发 seq 为 W；下一条必须 ≥ W+1：
            # 把计数器抬到 W+2 后返回 W+1；后续 INCR 继续单调。
            # 条件 SET 只升不降——并发恢复不会把别的进程已推进的计数器回退。
            watermark = self._max_seq(session_id)
            return int(
                conn.eval(SEQ_RAISE_LUA, 1, key, watermark + 2, self._ttl)
            )

    def purge(self, session_id: str) -> None:
        """显式清理计数器 key（运维/测试逃生口；不自动在终态调用）。"""
        with slow_redis_op("seq.purge", session_id=session_id):
            self._conn().delete(SEQ_KEY_PREFIX + session_id)


def purge_event_keys(redis_url: str, session_id: str) -> None:
    """显式清理某会话的 seq 计数器 + 事件 Stream（ADR-031 运维接口）。"""
    client = redis.from_url(redis_url)
    with slow_redis_op("event.purge", session_id=session_id):
        client.delete(
            SEQ_KEY_PREFIX + session_id, stream_key_for(session_id)
        )


class TypedEventEmitter:
    """事件发射器（经 event_bus 落 Redis Stream，带可选任务/轮次归因字段）。"""

    def __init__(
        self,
        bus: EventBus,
        allocator: SeqAllocator,
        session_id: str,
        run_id: str,
        trace_id: str = "",
    ) -> None:
        """注入事件总线与统一 seq 分配器（协议类型：生产复用 deps.seq_allocator
        同一实例，避免每个 emitter 各建连接池；计数器域由 Redis key 决定）。"""
        self._bus = bus
        self._allocator = allocator
        self._session_id = session_id
        self._run_id = run_id
        self._trace_id = trace_id or str(uuid4())

    def emit(
        self,
        kind: str,
        payload: JsonObject,
        *,
        task_id: str | None = None,
        task_index: int | None = None,
        turn: int | None = None,
        branch_id: str | None = None,
        phase: str = "RUNNING",
    ) -> None:
        """发出一条带可选 task/turn/branch 归因的事件（N=1 调用方不传这些字段）。"""
        seq = self._allocator.next(self._session_id)
        event = AgentEvent(
            seq=seq,
            session_id=self._session_id,
            run_id=self._run_id,
            ts=datetime.now(UTC).isoformat(),
            kind=kind,
            phase=phase,
            payload=payload,
            trace_id=self._trace_id,
            task_id=task_id,
            task_index=task_index,
            turn=turn,
            branch_id=branch_id,
        )
        self._bus.emit(event)


def seed_from_window(allocator: RedisSeqAllocator, bus: EventBus, session_id: str, last_seq: int) -> None:
    """用 session.last_seq 与事件窗口最大值一次性 seed（防 seq 回退）。

    ADR-031 后运行时由 ``RedisSeqAllocator.next`` 自愈（水位来自 PG 历史），
    本函数保留为显式播种入口（运维/迁移/测试），不再需要调用点各自接线。
    """
    window_max = events_seq.next_seq(bus.window(session_id, 500), session_id)
    allocator.seed(session_id, max(last_seq, window_max))


__all__ = [
    "DEFAULT_EVENT_KEY_TTL_SECONDS",
    "EVENT_STREAM_KEY_PREFIX",
    "SEQ_KEY_PREFIX",
    "SEQ_NEXT_LUA",
    "SEQ_RAISE_LUA",
    "SEQ_SEED_LUA",
    "HistorySeqWatermark",
    "RedisSeqAllocator",
    "SeqWatermarkPort",
    "TypedEventEmitter",
    "load_event_key_ttl",
    "purge_event_keys",
    "seed_from_window",
    "stream_key_for",
]
