"""ADR-008 测试替身（规则：桩只在 tests/support/，生产代码无 fake）。

FakeEventHistory / FakeRedisClient / FakeRedisStreams 均为最小可注入替身，
只实现被测契约要求的方法，不含任何业务逻辑。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from services.control_plane.sessions.history import AgentEventHistory


class FakeEventHistory:
    """AgentEventHistoryPort 测试替身；fail=True 模拟 PG 写故障。"""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.rows: list[AgentEventHistory] = []

    def append(self, row: AgentEventHistory) -> None:
        if self.fail:
            raise RuntimeError("simulated PG failure")
        self.rows.append(row)

    def query(
        self,
        session_id: str,
        before_seq: int | None,
        limit: int,
        kind: str | None = None,
    ) -> list[AgentEventHistory]:
        rows = [r for r in self.rows if r.session_id == session_id]
        if before_seq is not None:
            rows = [r for r in rows if r.seq < before_seq]
        if kind is not None:
            rows = [r for r in rows if r.kind == kind]
        rows.sort(key=lambda r: r.seq, reverse=True)
        return rows[:limit]


class FakeRedisClient:
    """最小 Redis 客户端替身（只需 xadd/xtrim）。"""

    def __init__(self) -> None:
        self.xadd_calls = 0
        self.xtrim_calls = 0
        self.expire_calls = 0

    def xadd(self, key: str, fields: dict[str, str]) -> str:
        self.xadd_calls += 1
        return f"{self.xadd_calls}-0"

    def xtrim(self, key: str, maxlen: int, approximate: bool) -> int:
        self.xtrim_calls += 1
        return 0

    def expire(self, key: str, ttl_seconds: int) -> bool:
        self.expire_calls += 1
        return True

    def xrevrange(self, key: str, count: int) -> list[tuple[str, dict[str, str]]]:
        return []

    def xrange(self, key: str) -> list[tuple[str, dict[str, str]]]:
        return []

    def scan_iter(self, match: str) -> list[str]:
        return []


@dataclass
class FakeRedisStreams:
    """最小 Redis Streams 替身（只需 xread）。"""

    streams: dict[str, list[tuple[str, dict[str, str]]]] = field(default_factory=dict)

    def enqueue(self, key: str, stream_id: str, fields: dict[str, str]) -> None:
        self.streams.setdefault(key, []).append((stream_id, fields))

    def xread(
        self, streams: dict[str, str], count: int, block: int
    ) -> list[tuple[str, list[tuple[str, dict[str, str]]]]] | None:
        """返回与 redis-py xread 同形：[(key, [(id, fields), ...]), ...]。"""
        result: list[tuple[str, list[tuple[str, dict[str, str]]]]] = []
        for key, last_id in streams.items():
            entries = [
                (sid, fields)
                for sid, fields in self.streams.get(key, [])
                if _id_gt(sid, last_id)
            ][:count]
            if entries:
                result.append((key, entries))
        return result or None


def _id_gt(stream_id: str, last_id: str) -> bool:
    """Redis Stream id 比较（仅测试替身用简化数值比较）。"""
    if last_id in ("$",):
        return False
    a = tuple(int(x) for x in stream_id.split("-"))
    b = tuple(int(x) for x in last_id.split("-"))
    return a > b


class RecordingEventEmitter:
    """EventEmitterPort 测试替身：记录 emit 调用（L2 emit 断言用）。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object], dict[str, object]]] = []

    def emit(self, kind: str, payload: dict[str, object], **kwargs: object) -> None:
        self.events.append((kind, payload, kwargs))
