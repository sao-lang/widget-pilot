"""事实摘要读取容错助手（五件套共享；读失败只省略该段，不阻断任务）。"""

from __future__ import annotations

import logging

from services.orchestrator.memory.ports import FactSummaryStorePort

logger = logging.getLogger(__name__)


def read_fact_summary_with_index(
    store: FactSummaryStorePort | None, session_id: str
) -> tuple[int, str]:
    """ADR-009：读会话事实（turn_index + 文本）；读失败返回 (0, "") 容错。

    事实是建议不是门禁：PG 读故障只省略该段，不冒泡成任务失败
    （否则走不 ACK→重投→死信，违反契约 Invariant「读取失败容错」）。
    """
    if store is None:
        return 0, ""
    try:
        return store.latest(session_id)
    except Exception as exc:  # noqa: BLE001 - 事实读取失败只省略，不影响主生成链
        logger.warning("fact summary read failed; omit segment: %s", exc)
        return 0, ""


def read_fact_summary(store: FactSummaryStorePort | None, session_id: str) -> str:
    """只取渲染文本（装配用）；读失败为空串。"""
    return read_fact_summary_with_index(store, session_id)[1]
