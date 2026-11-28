"""五件套之二：GateKeeper——校验链 + kill switch + 拒绝/挂起分流（§4.2-A）。

自 dispatcher._check_guardrail 原地拆出：run() 前过 M06 校验链，硬拒绝转
FAILED、语义挂起转 AWAITING_INPUT（含 question 事件化），恢复任务跳过。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from packages.agent_core.types import JsonObject
from packages.contracts.enums import ReasonCode
from packages.contracts.types import TaskFields
from services.control_plane.sessions.service import SessionService
from services.guardrails.types import ValidationResult
from services.orchestrator.dispatch.fields import (
    _FIELD_CLARIFICATION_REPLY,
    _FIELD_CLARIFIED_GRID,
    _FIELD_DESC,
    _FIELD_GRID,
    _FIELD_RESUME,
    _FIELD_TASK_INDEX,
    REJECT_CODES,
    ValidatorFn,
    task_attachments,
    task_str,
)

logger = logging.getLogger(__name__)

AskUserEmitter = Callable[[str, str, JsonObject], None]
"""(session_id, run_id, payload) 直发 ASK_USER 事件帧（question 事件化）。"""


class GateKeeper:
    """校验链守门：放行 / 硬拒绝 FAILED / 语义挂起 AWAITING_INPUT 三分。"""

    def __init__(
        self,
        sessions: SessionService,
        validator: ValidatorFn,
        ask_user_emitter: AskUserEmitter,
    ) -> None:
        self._sessions = sessions
        self._validator = validator
        self._ask_user_emitter = ask_user_emitter

    def check(
        self, session_id: str, run_id: str, user_id: str, task: dict
    ) -> ValidationResult | None:
        """A1：run() 前过 M06 校验链；返回放行结论或 None（未校验/恢复跳过）。

        把任务字段收敛成一个 dict 传给装配层绑定的 validator 闭包——
        不感知 embedder/store 等重依赖（由 worker 装配时绑定）。命中/挂起在此
        直接回写会话状态并返回 ``ok=False`` 的结论（调用方跳过 run()）；
        放行返回 ``ok=True`` 结论（供编排把全字段传进 run()）；
        恢复任务或未注入 validator 返回 None。

        Raises:
            SessionError / ConflictError: 状态回写冲突（与 WriteBack 同口径）。
        """
        # M5（v1.8）：恢复任务（worker 从过期租约扫描重建，description 为空）跳过
        # 校验链——首次提交已过护栏，恢复是 checkpoint 续跑而非新请求，
        # 否则空描述会被判 INPUT_INVALID 误挂起，跨实例恢复能力失效。
        if task.get(_FIELD_RESUME) == "1":
            return None
        # 任务字段来自 JSON 边界，逐项归一到 TaskFields 的确定形状；
        # attachment_ids 兼容畸形标量输入（旧装配层也做 list 包裹），保持行为等价。
        attachment_ids = task_attachments(task)
        fields: TaskFields = {
            "session_id": session_id,
            "run_id": run_id,
            "description": task_str(task.get(_FIELD_DESC, "")),
            "grid": task_str(task.get(_FIELD_GRID)) or None,
            "attachment_ids": attachment_ids,
            "clarified_grid": task_str(task.get(_FIELD_CLARIFIED_GRID)),
            "clarification_reply": task_str(
                task.get(_FIELD_CLARIFICATION_REPLY, "")
            ),
            "user_id": user_id,  # B1：偏好读取租户键
            "child_task": "1" if task_str(task.get(_FIELD_TASK_INDEX)) else "",
        }
        result = self._validator(task_str(task.get(_FIELD_DESC, "")), fields)
        if result.ok:
            return result  # B2：放行结论全字段交给编排消费
        ref = result.evidence_ref or ""
        reason = result.reason_code.value if result.reason_code else ""
        if result.reason_code in REJECT_CODES:
            # 硬拒绝：转 FAILED，用 ValidationResult 带 hash 的证据替代自拼前缀（A4）
            self._sessions.fail(
                session_id, reason or ReasonCode.GUARD_INPUT_HIT.value, ref
            )
        else:
            # 语义挂起（规格缺失/冲突、role 歧义）：转 AWAITING_INPUT（C2/C3）
            reason = reason or ReasonCode.SPEC_MISSING.value
            self._sessions.mark_awaiting_input(session_id, user_id, reason, ref)
            # question 事件化（ADR-024 N1）：挂起必须发 ASK_USER 事件帧，
            # 前端实时路径才拿得到挂起原因（与 run() 内 ask_user 同 kind）。
            self._ask_user_emitter(session_id, run_id, {
                "question": reason,
                "reason": reason,
                "choices": [],
                "missing_slots": [],
                "evidence_ref": ref,
            })
        return result  # 已回写终态/挂起，调用方据此跳过 run()
