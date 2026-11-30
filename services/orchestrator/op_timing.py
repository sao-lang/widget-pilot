"""关键基础设施调用耗时打点（2026-11-29 链路可观测收口）。

链路追踪盲区收口之一：Redis（seq 分配 / 事件总线 / 事件桥接 / 响应缓存）此前
零计时，慢调用只能靠下游超时暴露。本模块提供统一 contextmanager：超过阈值
记 WARNING（结构化 op/elapsed/归属字段），低于阈值零开销零噪音。

设计约束：
- 不做开关/采样/兼容层——直接接线，慢即告警；
- 阈值常量集中此处，调参不改调用方；
- 只用于同步调用点（本仓库 Redis/PG 访问均为同步）。
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic
from typing import Final

__all__ = ["SLOW_REDIS_MS", "slow_redis_op"]

logger = logging.getLogger(__name__)

SLOW_REDIS_MS: Final[int] = 100
"""Redis 慢调用阈值：seq 分配/事件发射属热路径，100ms 已足以说明异常。"""


@contextmanager
def slow_redis_op(op: str, *, slow_ms: int = SLOW_REDIS_MS, **fields: object) -> Iterator[None]:
    """包一段 Redis 调用，超阈值记 WARNING（op + 耗时 + 归属字段）。

    Args:
        op: 操作名（如 "event_bus.emit"）。
        slow_ms: 慢调用阈值（默认 SLOW_REDIS_MS）。
        fields: 归属字段（session_id/run_id/kind 等），进日志便于定位。
    """
    start = monotonic()
    try:
        yield
    finally:
        elapsed_ms = int((monotonic() - start) * 1000)
        if elapsed_ms >= slow_ms:
            extra = " ".join(f"{k}={v}" for k, v in fields.items())
            logger.warning("slow redis op: %s elapsed_ms=%d %s", op, elapsed_ms, extra)
