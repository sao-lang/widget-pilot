"""ADR-031 事件 key 治理测试替身（规则：桩只在 tests/support/，生产源码无 fake）。

SeqRedisFake 同时模拟 Redis 字符串计数器与 Stream（XADD/XTRIM/XRANGE/
EXPIRE/eval 的 ADR-031 三段 Lua），供 seq 水位自愈、TTL、护栏 XTRIM 回归使用。
不含任何生产业务逻辑。
"""
from __future__ import annotations

import json
import threading
from typing import Any

from services.orchestrator.tasks.events import (
    SEQ_NEXT_LUA,
    SEQ_RAISE_LUA,
    SEQ_SEED_LUA,
)


class SeqRedisFake:
    """共享 Redis 替身：多实例注入同一对象 = 同一 Redis 服务。"""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.xtrim_calls: list[tuple[str, int, bool]] = []
        self.expire_calls: list[tuple[str, int]] = []
        self.delete_calls: list[tuple[str, ...]] = []
        self._seq = 0
        self._lock = threading.RLock()

    # ---- 字符串计数器（RedisSeqAllocator 契约） ----
    def get(self, key: str) -> bytes | None:
        with self._lock:
            value = self.strings.get(key)
        return value.encode() if value is not None else None

    def setnx(self, key: str, value: int) -> bool:
        with self._lock:
            if key in self.strings:
                return False
            self.strings[key] = str(int(value))
            return True

    def incr(self, key: str) -> int:
        with self._lock:
            value = int(self.strings.get(key, "0")) + 1
            self.strings[key] = str(value)
            return value

    def eval(self, script: str, numkeys: int, *args: Any) -> int:
        """只实现 ADR-031 指定的三段 Lua；未知脚本直接拒绝（不留隐式分支）。"""
        key = str(args[0])
        with self._lock:
            if script == SEQ_NEXT_LUA:
                value = self.incr(key)
                self.expire(key, int(args[1]))
                return value
            if script == SEQ_SEED_LUA:
                created = self.setnx(key, int(args[1]))
                self.expire(key, int(args[2]))
                return int(created)
            if script == SEQ_RAISE_LUA:
                value = int(self.strings.get(key, "0"))
                floor = int(args[1])
                if value < floor:
                    self.strings[key] = str(floor)
                    value = floor
                self.expire(key, int(args[2]))
                return value - 1
        raise AssertionError(f"未知 Lua 脚本: {script[:80]!r}")

    def expire(self, key: str, ttl_seconds: int) -> bool:
        with self._lock:
            existed = key in self.strings or key in self.streams
            self.ttls[key] = int(ttl_seconds)
            self.expire_calls.append((key, int(ttl_seconds)))
            return existed

    def ttl(self, key: str) -> int | None:
        with self._lock:
            return self.ttls.get(key)

    def delete(self, *keys: str) -> int:
        removed = 0
        with self._lock:
            self.delete_calls.append(tuple(keys))
            for key in keys:
                if key in self.strings:
                    del self.strings[key]
                    removed += 1
                if key in self.streams:
                    del self.streams[key]
                    removed += 1
                self.ttls.pop(key, None)
        return removed

    def expire_key(self, key: str) -> None:
        """模拟 TTL 到期：键值消失、TTL 记录消失（Stream 与计数器同语义）。"""
        with self._lock:
            self.strings.pop(key, None)
            self.streams.pop(key, None)
            self.ttls.pop(key, None)

    # ---- Stream（RedisEventBus 契约） ----
    def xadd(self, key: str, fields: dict[str, str]) -> str:
        with self._lock:
            self._seq += 1
            stream_id = f"{self._seq}-0"
            self.streams.setdefault(key, []).append((stream_id, dict(fields)))
            return stream_id

    def xtrim(self, key: str, maxlen: int, approximate: bool) -> int:
        with self._lock:
            self.xtrim_calls.append((key, maxlen, approximate))
            entries = self.streams.get(key, [])
            removed = max(0, len(entries) - maxlen)
            if removed:
                self.streams[key] = entries[-maxlen:]
            return removed

    def xrevrange(self, key: str, count: int) -> list[tuple[str, dict[str, str]]]:
        with self._lock:
            return list(reversed(self.streams.get(key, [])))[:count]

    def xrange(self, key: str) -> list[tuple[str, dict[str, str]]]:
        with self._lock:
            return list(self.streams.get(key, []))

    def scan_iter(self, match: str) -> list[str]:
        prefix = match.rstrip("*")
        with self._lock:
            return [k for k in self.streams if k.startswith(prefix)]

    def frame_seqs(self, key: str) -> list[int]:
        """按 seq 升序列出流帧（测试断言用）。"""
        return [
            int(json.loads(fields["data"])["seq"])
            for _sid, fields in self.xrange(key)
        ]


class FixedWatermark:
    """SeqWatermarkPort 替身：返回预设水位（可动态改）。"""

    def __init__(self, max_seq: int = -1) -> None:
        self.max_seq_value = max_seq

    def max_seq(self, session_id: str) -> int:
        return self.max_seq_value
