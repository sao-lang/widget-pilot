"""生成中取消（ADR-024 §4.2-B）：run_id 级取消标记的单一事实源。

API 层 cancel 置 Redis 键 → run() 每个 super-step 边界经 deps.cancel_check
读取 → 命中即确定性 FAILED(USER_CANCELLED) 终态。键带 TTL（取消晚到不永久
占用内存）；前缀带项目命名空间，与队列/事件流 key 不冲突。
"""
from __future__ import annotations

from typing import Final, Protocol

__all__ = ["cancel_key", "is_cancelled", "mark_cancelled"]

CANCEL_KEY_PREFIX: Final[str] = "widgetpilot:cancel:run:"
CANCEL_TTL_S: Final[int] = 3600
"""取消标记 TTL：生成最长 15s 级，1h 绰绰有余（跨重投仍生效）。"""


class CancelStore(Protocol):
    """取消标记存储窄口（生产 = redis.Redis 子集，测试 = 内存替身）。

    生产传 redis.Redis 时在调用点显式 cast（鸭子类型兼容，集成测试真跑兜底）。
    """

    def set(self, name: str, value: str, ex: int) -> object: ...
    def exists(self, name: str) -> int: ...


def cancel_key(run_id: str) -> str:
    return f"{CANCEL_KEY_PREFIX}{run_id}"


def mark_cancelled(client: CancelStore, run_id: str) -> None:
    """置取消标记（幂等；TTL 防泄漏）。"""
    client.set(cancel_key(run_id), "1", ex=CANCEL_TTL_S)


def is_cancelled(client: CancelStore, run_id: str) -> bool:
    return bool(client.exists(cancel_key(run_id)))
