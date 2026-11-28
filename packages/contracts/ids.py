"""跨层稳定 id 派生（单一事实源，§二.2.2-1）。

turn_id 的派生格式曾被 orchestrator 与 control_plane 双处内联（注释自认
「须同步变更」的隐性契约）；本模块是唯一权威——两端都从这里 import，
改格式只动一处。
"""
from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

__all__ = ["derive_turn_id"]


def derive_turn_id(task_id: str, turn_index: int, branch_id: str = "main") -> str:
    """轮次 id 稳定派生（ADR-012）。

    main 沿用旧式 uuid5(task_id, turn_index) 兼容存量；分支轮次用
    uuid5(task_id, branch_id, turn_index) 避免跨分支撞 id。fork 预置轮
    （pg_branch.append_turn）与 dispatcher 执行轮（_write_task_turn）必须
    共用本函数，否则同一逻辑轮派生出两个 id + 两个 turn_index。
    """
    key = (
        f"wp:turn:{task_id}:{turn_index}"
        if branch_id == "main"
        else f"wp:turn:{task_id}:{branch_id}:{turn_index}"
    )
    return str(uuid5(NAMESPACE_URL, key))
