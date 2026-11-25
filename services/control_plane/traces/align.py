"""M18 seq ↔ span 对齐与六值状态派生（设计 §3.4【契约约定】，唯一实现处）。

对齐规则：事件 e 属于「seq ≤ e.seq 的最大 seq span」（单调前序遍历前进）；
事件 seq 小于首个 span 的 seq → 映射 None（对齐缺口，视图必须标注不静默丢弃）。
"""
from __future__ import annotations

from typing import Literal

from packages.contracts.types import JsonObject

SpanStatus = Literal["OK", "REPAIRED", "DENIED", "FAILED", "SKIPPED", "DEGRADED"]
"""六值节点状态（设计 §5.1；派生只在本模块，前端只渲染不判定）。"""


def build_alignment(
    spans: list[tuple[str, int]], event_seqs: list[int]
) -> list[JsonObject]:
    """构建 seq → span_id 映射表（I2：单调、无重叠）。

    Args:
        spans: (span_id, seq) 列表（重复 seq 取先到者，span 按 seq 升序处理）。
        event_seqs: 事件 seq 列表（任意顺序）。

    Returns:
        [{seq, span_id|None}] 按 seq 升序；None = 对齐缺口（事件先于首个 span）。
    """
    ordered = sorted(((sid, seq) for sid, seq in spans), key=lambda p: p[1])
    out: list[JsonObject] = []
    for seq in sorted(set(event_seqs)):
        chosen: str | None = None
        for sid, span_seq in ordered:
            if span_seq <= seq:
                chosen = sid
            else:
                break
        entry: JsonObject = {"seq": seq, "span_id": chosen}
        out.append(entry)
    return out


def derive_span_status(
    *,
    executed: bool,
    denied: bool,
    failed: bool,
    repaired: bool,
    degraded: bool,
) -> SpanStatus:
    """六值状态派生（优先级：DENIED > FAILED > REPAIRED > DEGRADED > OK > SKIPPED）。

    Args:
        executed: 该步有采集证据（span/事件）。
        denied: 护栏命中且未进入下一段。
        failed: 该段原因码为失败码 / error 事件。
        repaired: 该段产生过回边（REPAIR 事件相邻）。
        degraded: 走了降级路径（如检索 degraded / sandbox 不可用）。

    Returns:
        SpanStatus 六值之一。
    """
    if denied:
        return "DENIED"
    if failed:
        return "FAILED"
    if repaired:
        return "REPAIRED"
    if degraded:
        return "DEGRADED"
    if executed:
        return "OK"
    return "SKIPPED"


__all__ = ["SpanStatus", "build_alignment", "derive_span_status"]
