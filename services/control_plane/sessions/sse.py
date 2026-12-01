"""M04 SSE 事件窗口协议与 Redis 生产实现（§3.1 SSEGateway / §4.2 / §4.5）。

事件结构用 TypedDict 明确键（编码规则 4），禁裸 dict 拼装。
内存窗口实现只存在于 `tests/support/control_plane.py`；生产走 Redis Streams。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, TypedDict, runtime_checkable

from redis.exceptions import TimeoutError as RedisTimeoutError

from packages.agent_core.types import AgentEvent, JsonValue
from services.control_plane.sessions.history import AgentEventHistoryPort


class SSEEvent(TypedDict):
    """一条 SSE 事件的确定结构（§4.2 / §6.4）。"""

    seq: int
    """每会话单调递增的事件号（续传锚点）。"""
    kind: str
    """事件类型（AgentEventKind 值，此处以字符串承载便于 JSON 序列化）。"""
    payload: JsonValue
    """事件载荷（按 kind 收窄，JSON 兼容）。"""
    branchId: str | None
    """ADR-012 复审修复：分支归因（camelCase 下发），前端按分支归约视图。"""


@runtime_checkable
class EventWindow(Protocol):
    """SSE 事件源协议（规则 8/9：Redis 生产与测试替身可插拔）。"""

    def since(
        self, last_event_id: int, session_id: str | None = None
    ) -> list[SSEEvent]:
        """返回 seq > last_event_id 的事件（按 seq 升序，I5）。

        session_id：Redis 实现按会话拉流所需；测试替身可忽略。
        """
        ...


class RedisEventSource:
    """EventWindow 生产实现：把 RedisEventBus 的 AgentEvent 流适配为 SSEEvent。

    注入 window_of(session_id, n) 回调（即 RedisEventBus.window），不重实现
    Redis/schema 还原（规则 8）。session_id 由 SSE 端点按请求传入。

    Attributes:
        _window_of: (session_id, n) → AgentEvent 序列的生产回调。
        _window_n: 保留窗口大小（SSE_WINDOW_N）。
        _history: ADR-031 可选 PG 历史端口；Stream window 空（TTL 过期/
            显式清理）时从 PG 续传，避免 SSE 静默断档。
    """

    def __init__(
        self,
        window_of: Callable[[str, int], Sequence[AgentEvent]],
        window_n: int = 500,
        history: AgentEventHistoryPort | None = None,
    ) -> None:
        """注入事件窗口回调、保留窗口大小与可选历史回退端口。"""
        self._window_of = window_of
        self._window_n = window_n
        self._history = history

    def since(
        self, last_event_id: int, session_id: str | None = None
    ) -> list[SSEEvent]:
        """从 Redis 拉该会话窗口事件，转 SSE 视图，按 seq 过滤（I5）。

        Args:
            last_event_id: 客户端上次收到的 seq；只返回 seq > 此值的事件。
            session_id: 会话标识，定位 Redis Stream key（缺失则返回空）。

        Returns:
            按 seq 升序的 SSEEvent 列表（含 seq/kind/payload/branchId）。
        """
        if not session_id:
            return []  # 无 session 无法定位 Redis Stream key
        window = self._window_of(session_id, self._window_n)
        if not window:
            # ADR-031 遗留风险3：Stream key  TTL 过期/显式清理后窗口为空，
            # 不能静默断档——有历史端口就从 PG 续传；查询上限外仍有更早
            # 事件时补一帧 history_gap，语义与非空窗口的 gap 协议一致。
            return self._since_history(last_event_id, session_id)
        # §10.2-2 gap 协议：客户端游标落在窗口之前（XTRIM 截断/长时间离线）→
        # 先发一帧 history_gap，前端收到后触发一次 history 全量拉取合并——
        # 静默丢事件变显式可恢复（不再无标记断档）。
        min_seq = min(int(getattr(e, "seq", 0)) for e in window)
        result: list[SSEEvent] = []
        if last_event_id > 0 and last_event_id < min_seq - 1:
            result.append(
                {
                    "seq": min_seq - 1,
                    "kind": "history_gap",
                    "payload": {"from": last_event_id, "to": min_seq - 1},
                    "branchId": None,
                }
            )
        for event in window:
            seq = getattr(event, "seq", 0)
            if seq > last_event_id:
                result.append(
                    {
                        "seq": seq,
                        "kind": str(getattr(event, "kind", "")),
                        "payload": getattr(event, "payload", {}),
                        "branchId": getattr(event, "branch_id", None),
                    }
                )
        return result

    def _since_history(self, last_event_id: int, session_id: str) -> list[SSEEvent]:
        """Stream 窗口为空时从 PG 历史续传（ADR-031 风险3 收口）。"""
        if self._history is None:
            return []
        rows = self._history.query(session_id, None, self._window_n + 1)
        # rows 按 seq DESC；取最新 N 条（与 Stream 窗口同口径），再反转为升序。
        selected = rows[: self._window_n]
        newer = [
            r for r in selected if int(r.seq) > last_event_id
        ]
        newer.reverse()
        if not newer and len(rows) <= self._window_n:
            return []
        result: list[SSEEvent] = []
        if len(rows) > self._window_n:
            # 查询上限之外还有未取回的事件：显式 gap，不静默丢帧。
            gap_to = int(rows[self._window_n].seq)
            if gap_to > last_event_id:
                result.append(
                    {
                        "seq": gap_to,
                        "kind": "history_gap",
                        "payload": {"from": last_event_id, "to": gap_to},
                        "branchId": None,
                    }
                )
        for row in newer:
            result.append(
                {
                    "seq": int(row.seq),
                    "kind": str(row.kind),
                    "payload": row.payload,
                    "branchId": row.branch_id,
                }
            )
        return result


@runtime_checkable
class EventTailPort(Protocol):
    """SSE 实时尾随端口（ADR-008 §6）：XREAD BLOCK 生产实现由 RedisEventTail 提供。

    回放用 XREVRANGE（EventWindow），实时 tail 用本端口，二者以 stream id 衔接
    （不用 seq 做 Redis 游标）。未注入时 SSE 端点用真实 RedisEventSource 的有限
    窗口形态（发完窗口 + 心跳即关，非内存桩/非静默降级）；生产 main.py 始终注入。
    """

    def tail(
        self, last_id: str, session_id: str, timeout_ms: int
    ) -> list[tuple[str, SSEEvent]]:
        """阻塞等一批新事件（或超时），返回 [(stream_id, event), ...] 按序。

        Args:
            last_id: Redis Stream 上次读到的 id（'$' 表示只等新事件）。
            session_id: 会话标识，定位 Stream key。
            timeout_ms: XREAD BLOCK 毫秒（心跳间隔控制）。

        Returns:
            新事件列表（空表示超时无新事件）；stream_id 用于下次续传锚点。
        """
        ...



# Redis xread 返回：[(key, [(id, {field: value}), ...]), ...]；
# 用 Mapping/Sequence 收窄（协变），生产 redis.Redis 与替身都满足（不用 Any）。
type _XreadResult = Sequence[tuple[str, Sequence[tuple[str, Mapping[str, str]]]]]


@runtime_checkable
class StreamReader(Protocol):
    """XREAD 读取器端口（redis.Redis 与 tests/support 替身都实现；不用 Any）。"""

    def xread(
        self, streams: dict[str, str], count: int, block: int
    ) -> _XreadResult | None: ...


class RedisEventTail:
    """EventTailPort 生产实现：Redis Streams XREAD BLOCK 实时尾随（ADR-008 §6）。

    注入 StreamReader（生产 redis.Redis 满足该结构），不重实现事件解码，
    复用 RedisEventBus 的 Stream key 约定 ``checkpoint:events:{session_id}`` 与
    ``data`` 字段（emit 写入的 JSON）。坏帧/未知 kind 跳过，不中断流。
    """

    _KEY_PREFIX: str = "checkpoint:events:"

    def __init__(self, client: StreamReader) -> None:
        """注入 XREAD 读取器（生产 redis.Redis；测试替身在 tests/support/）。"""
        self._client = client

    def tail(
        self, last_id: str, session_id: str, timeout_ms: int
    ) -> list[tuple[str, SSEEvent]]:
        """XREAD BLOCK 等一批新事件，返回 [(stream_id, event), ...]。

        redis-py 在 BLOCK 到期且无数据时对部分客户端配置抛 ``TimeoutError``
        而非返回空列表（resp3 + retry 路径实测）——此处收敛为空批次，
        否则 SSE 长连接每空闲一个 timeout 周期必然崩溃（前端陷入重连循环）。
        """
        key = f"{self._KEY_PREFIX}{session_id}"
        streams = {key: last_id}
        try:
            raw = self._client.xread(streams, count=100, block=timeout_ms)
        except RedisTimeoutError:
            return []  # BLOCK 到期无新事件 = 正常空闲批次
        if not raw:
            return []
        out: list[tuple[str, SSEEvent]] = []
        for _stream_key, entries in raw:
            for stream_id, fields in entries:
                event = _decode_tail_frame(_stream_data(fields or {}))
                if event is not None:
                    out.append((stream_id, event))
        return out


def _stream_data(fields: Mapping[str, str] | Mapping[bytes | str, bytes | str]) -> str:
    """从 Stream fields 取 data 字符串（兼容 bytes/str 键）。"""
    for key, value in fields.items():
        if (key.decode() if isinstance(key, bytes) else key) == "data":
            return value.decode() if isinstance(value, bytes) else str(value)
    return ""


def _decode_tail_frame(raw: str) -> SSEEvent | None:
    """解码一条 tail 帧；坏 JSON / 缺字段返回 None（跳过，不中断流）。"""
    import json

    if not raw:
        return None
    try:
        obj = json.loads(raw)
        seq = int(obj["seq"])
        kind = str(obj["kind"])
        payload = obj.get("payload", {})
        # 复审修复：AgentEvent.to_dict() 顶层 branchId 下发，供前端分支归约。
        raw_branch = obj.get("branchId")
        branch = raw_branch if isinstance(raw_branch, str) and raw_branch else None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    return {"seq": seq, "kind": kind, "payload": payload, "branchId": branch}
