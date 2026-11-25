"""ADR-008 v0.3 历史事件持久化与分页（§7A.3 / §7A.4）。

purity-exempt-file: AgentEventHistoryPort 是 @runtime_checkable Protocol 接口签名；
方法体 `...` 是契约声明非占位，参数语义在 docstring 点名；生产实现 pg_history.py，
测试替身在 tests/support/adr008.py。

事件 emit 双写 Redis Stream（实时 SSE）+ PG（历史翻页）；PG 为权威历史源，
写失败 fail-closed（上抛，不静默丢历史）。只落 L1/L2 受控摘要，L0 原始
推理在 adapter 边界已剥离（reasoning.py），本模块不重复存原始 CoT。
纯逻辑（分页/游标）与端口定义在此，PG 实现在 pg_history.py。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from packages.agent_core.types import JsonValue


@dataclass(frozen=True)
class AgentEventHistory:
    """一条历史事件的存储行（§7A.3）。"""

    seq: int
    session_id: str
    run_id: str
    kind: str
    phase: str
    payload: JsonValue
    trace_id: str
    created_at: str
    task_id: str | None = None
    turn: int | None = None
    branch_id: str | None = None


@dataclass(frozen=True)
class HistoryPage:
    """游标分页结果（§7A.4）。"""

    items: list[dict[str, JsonValue | int | str]]
    next_before_seq: int | None
    has_more: bool


@runtime_checkable
class AgentEventHistoryPort(Protocol):
    """历史事件存储端口（生产 PG；测试替身在 tests/support/）。"""

    def append(self, row: AgentEventHistory) -> None:
        """追加一条历史事件（PG 失败必须上抛，fail-closed）。"""
        ...

    def query(
        self,
        session_id: str,
        before_seq: int | None,
        limit: int,
        kind: str | None = None,
    ) -> list[AgentEventHistory]:
        """按 session 查询，before_seq 省略取最新，按 seq DESC 返回至多 limit 条。"""
        ...


MAX_HISTORY_LIMIT = 200
DEFAULT_HISTORY_LIMIT = 50


class EventHistoryService:
    """历史分页纯逻辑（§7A.4）：DESC 查询后反转成升序，计算游标与 has_more。"""

    def __init__(self, store: AgentEventHistoryPort) -> None:
        self._store = store

    def history(
        self,
        session_id: str,
        *,
        before_seq: int | None = None,
        limit: int = DEFAULT_HISTORY_LIMIT,
        kind: str | None = None,
    ) -> HistoryPage:
        if not 1 <= limit <= MAX_HISTORY_LIMIT:
            raise ValueError(f"limit must be 1..{MAX_HISTORY_LIMIT}")
        rows = self._store.query(session_id, before_seq, limit + 1, kind)
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items: list[dict[str, JsonValue | int | str]] = []
        for row in reversed(page_rows):
            item: dict[str, JsonValue | int | str] = {
                "seq": row.seq,
                "sessionId": row.session_id,
                "runId": row.run_id,
                "kind": row.kind,
                "phase": row.phase,
                "payload": row.payload,
                "traceId": row.trace_id,
            }
            if row.task_id is not None:
                item["taskId"] = row.task_id
            if row.turn is not None:
                item["turn"] = row.turn
            if row.branch_id is not None:
                item["branchId"] = row.branch_id
            items.append(item)
        next_before = page_rows[-1].seq if page_rows else before_seq
        return HistoryPage(items=items, next_before_seq=next_before, has_more=has_more)
