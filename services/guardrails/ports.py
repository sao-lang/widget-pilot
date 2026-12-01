"""M06 护栏留证端口（ADR-032 收口后）。

四级路由端口（Embedder / IntentClassifier / IntentGateway）随 ADR-032 级联
退役一并删除——意图解析统一走三层分流管线（关键词 → 本地 SLM+judge →
主 LLM 兜底），见 services/guardrails/interpreter/router.py。本模块只保留
留证存储端口（路由日志 / 能力审计），内存实现与 PG 实现共同满足。
"""

from __future__ import annotations

from collections import Counter
from typing import Protocol, runtime_checkable

from services.guardrails.telemetry import CapabilityAuditLogRow, IntentRouteLogRow


@runtime_checkable
class IntentRouteLogStorePort(Protocol):
    """意图裁定日志写入口：内存实现与 PG 实现共同满足（A3 接线）。"""

    def append(self, row: IntentRouteLogRow) -> None: ...

    def stats(self) -> dict[str, float]: ...


@runtime_checkable
class CapabilityAuditLogStorePort(Protocol):
    """能力请求审计日志写入口：内存实现与 PG 实现共同满足（A3 接线）。"""

    def append(self, row: CapabilityAuditLogRow) -> None: ...

    def decisions(self) -> Counter: ...
