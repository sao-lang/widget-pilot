"""任务载荷字段常量与 wire 编解码（五件套共享，单一事实源）。

字段常量此前散落 dispatcher.py 单文件内——拆分后 GateKeeper/ChannelRouter/
FanoutPlanner/Aggregator/WriteBack 各取所需，键名改动只动本文件。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Final

from packages.contracts.enums import ReasonCode
from packages.contracts.types import TaskFields
from services.guardrails.types import ValidationResult

# A1（v1.8 接线）：校验链可注入入口。签名只取生产可提供的入参，
# 复杂端口（embedder/store 等）由装配层绑定成闭包，dispatcher 不感知（关注点分离）。
ValidatorFn = Callable[[str, TaskFields], ValidationResult]

_TASK_FIELDS: Final[str] = "data"
_GROUP: Final[str] = "orchestrator"
_CONSUMER: Final[str] = "worker-1"
_FIELD_SESSION: Final[str] = "session_id"
_FIELD_RUN: Final[str] = "run_id"
_FIELD_TRACE: Final[str] = "trace_id"
"""任务级全链路 trace id（2026-11-29 透传收口）：HTTP 提交/扇出/恢复三类生产者
必须携带（HTTP 侧生成、扇出继承父任务、恢复侧新生成），dispatcher 直接读并设
run_trace_context——意图/护栏/模型/终态全部事件与 span 聚合到同一条 trace，
"从用户输入到响应"的第一段不再断链。缺失即 KeyError fail-fast，不做兼容回退。"""
_FIELD_DESC: Final[str] = "description"
_FIELD_GRID: Final[str] = "grid"
_FIELD_ATTACHMENTS: Final[str] = "attachment_ids"
_FIELD_CLARIFIED_GRID: Final[str] = "clarified_grid"
_FIELD_RESUME: Final[str] = "resume"
_FIELD_CLARIFICATION_REPLY: Final[str] = "clarification_reply"
_FIELD_USER: Final[str] = "user_id"
_FIELD_PLANNING: Final[str] = "planning"
"""ADR-006：planning=1 表示规划任务（先 V1 门禁再规划，非普通生成任务）。"""
_FIELD_TASK_ID: Final[str] = "task_id"
_FIELD_PARENT_RUN: Final[str] = "parent_run_id"
_FIELD_TASK_INDEX: Final[str] = "task_index"
_FIELD_TASK_TOTAL: Final[str] = "task_total"
_FIELD_TARGET_TASK: Final[str] = "target_task_id"
_FIELD_BRANCH: Final[str] = "branch_id"
"""ADR-012：编辑历史分叉的分支归因（透传到 task_turn.branch_id）。"""
_FIELD_PARENT_TURN: Final[str] = "parent_turn_id"
"""ADR-012：分叉来源轮 id（透传到 task_turn.parent_turn_id）。"""
_FIELD_FACT_REF: Final[str] = "fact_summary_ref"
"""ADR-012：分叉点事实摘要引用（透传到 task_turn.fact_summary_ref）。"""
_FIELD_TURN_INDEX: Final[str] = "turn_index"
"""ADR-012 复审：fork 预置轮的 index（分支执行轮复用，不再对 root 分配）。"""
_FIELD_RETRIES: Final[str] = "retries"
"""重试计数（无下划线前缀 = 随 Stream 持久化，跨 XAUTOCLAIM 往返保持）。"""
_FIELD_MSG_ID: Final[str] = "_msg_id"
"""Stream 消息 id（下划线前缀 = 仅内存，ACK 用，不入 wire）。"""
_EVIDENCE_PREFIX: Final[str] = "dispatcher"
_DEFAULT_BLOCK_MS: Final[int] = 1000
_MAX_RETRY: Final[int] = 3
_CLAIM_IDLE_MS: Final[int] = 5000
_DEAD_LETTER_SUFFIX: Final[str] = ":dead"
TASK_QUEUE_KEY: Final[str] = "orchestrator:tasks"
"""生产任务队列 Stream key（control-plane 入队 / orchestrator 消费共用）。"""
_NO_BUNDLE_REASON: Final[str] = "NO_VERIFIED_BUNDLE"
"""DONE 无可信产物时的失败原因码（M08 未接入前不假绿）。"""

# 校验「硬拒绝」原因码（不放行进模型且转 FAILED）：输入护栏命中 / 越界 / 预算 / 契约不符。
# 其余 ok=False（规格缺失/冲突、role 歧义 INPUT_INVALID、澄清请求）按语义挂起转 AWAITING_INPUT，
# 对齐 M06 §3.2「护栏拒绝 vs 语义补充」两类去向，也对齐 §3.3 状态机。
REJECT_CODES: Final[frozenset[ReasonCode]] = frozenset(
    {
        ReasonCode.GUARD_INPUT_HIT,
        ReasonCode.INTENT_OUT_OF_SCOPE,
        ReasonCode.BUDGET_EXHAUSTED,
        ReasonCode.CONTRACT_MISMATCH,
    }
)

type TaskValue = str | list[str] | None
"""任务字段值：wire 上是 JSON 对象，附件 id 列表与可空规格都是合法形态。"""

type Task = dict[str, TaskValue]
"""任务载荷：session_id/user_id/run_id/description/grid + 内部重试/消息 id。"""


def as_str(value: bytes | str | None) -> str:
    """把 redis-py 的 bytes/str 统一解码为 str（wire 契约用字符串）。"""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value if value is not None else ""


def task_str(value: TaskValue) -> str:
    """把任务字段值收窄为 str（任务 JSON 边界仍可能含 list，沿用旧 str() 行为）。"""
    return str(value) if value is not None else ""


def normalize_reason(raw: str, branch: str) -> str:
    """把通道自由字符串 reason 归一到 ReasonCode 值域（#37）。

    通道 failed 分支可能产出 "GATE_FAILED" 等非枚举串；会话 reason_code 由
    前端/审计按 ReasonCode 消费，落非枚举值会破坏契约。已知值原样返回，
    未知值按 branch 回落（rejected→INTENT_OUT_OF_SCOPE，其余→GUARD_OUTPUT_HIT）。
    """
    raw = raw.strip()
    try:
        return ReasonCode(raw).value
    except ValueError:
        return (
            ReasonCode.INTENT_OUT_OF_SCOPE.value if branch == "rejected"
            else ReasonCode.GUARD_OUTPUT_HIT.value
        )


def needs_clarification_answer(task: Task) -> bool:
    """复审 Round1 B5：是否需从 SessionRow 回注澄清答案（纯函数，可行为测试）。

    澄清重入只带 clarification_reply=1、不带 resume=1（M04:383）；恢复任务带 resume=1。
    两者都需读取 SessionRow.clarification_answer。绝不在 server payload 加 resume=1
    来"简化"判定——那会跳过校验链放开门禁。
    """
    return (
        task_str(task.get(_FIELD_RESUME)) == "1"
        or task_str(task.get(_FIELD_CLARIFICATION_REPLY)) == "1"
    )


def task_attachments(task: Task) -> list[str]:
    """从任务载荷收窄附件 id 列表（B2：attachment_refs 透传给 run Input）。

    畸形标量输入按单元素列表包裹，保持与校验链旧归一逻辑等价。
    """
    raw = task.get(_FIELD_ATTACHMENTS, [])
    if isinstance(raw, list):
        return [str(item) for item in raw]
    return [str(raw)] if raw else []


def decode_message(msg_id: str | bytes, fields: dict[bytes | str, bytes | str]) -> Task:
    """把一条 Stream 消息解码为 Task（兼容 bytes 键，附内部消息 id）。

    Args:
        msg_id: Stream 消息 id。
        fields: XREADGROUP/XAUTOCLAIM 返回的消息字段映射。

    Returns:
        含 _msg_id 的任务字典。
    """
    raw = next(
        (v for k, v in fields.items() if as_str(k) == _TASK_FIELDS),
        "{}",
    )
    task: Task = json.loads(as_str(raw))
    task[_FIELD_MSG_ID] = as_str(msg_id)
    return task


__all__ = [
    "REJECT_CODES",
    "TASK_QUEUE_KEY",
    "Task",
    "TaskValue",
    "ValidatorFn",
    "as_str",
    "decode_message",
    "needs_clarification_answer",
    "normalize_reason",
    "task_attachments",
    "task_str",
]
