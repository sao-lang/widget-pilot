"""五件套之三：ChannelRouter——意图识别信息准备通道分流 + 通道终态映射（§4.2-A）。

自 dispatcher._try_deterministic 原地拆出（ADR-024 v2）：调信息准备通道，
rejected/clarification 映射确定性 State；prepared 产 interp_context 交主 LLM。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from typing import Final

from packages.agent_core.types import Decision, DecisionKind, Input, JsonObject, State
from services.orchestrator.dispatch.fields import normalize_reason

logger = logging.getLogger(__name__)

_ENV_DETERMINISTIC: Final[str] = "WIDGETPILOT_DETERMINISTIC"

DeterministicRunnerFn = Callable[[Input, str, str], dict[str, object]]
"""确定性通道钩子签名：(run_input, session_id, run_id) -> 通道结果 dict。"""

OccurrenceSink = Callable[[str, str, str, str], None]
"""ADR-019 D3：(session_id, run_id, generation_path, branch) 分流决策留证回调。"""


class ChannelRouter:
    """确定性通道分流：rejected/clarification 终态映射，prepared 交主 LLM。"""

    def __init__(
        self,
        deterministic_runner: DeterministicRunnerFn | None,
        occurrence_sink: OccurrenceSink | None,
    ) -> None:
        self._runner = deterministic_runner
        self._occurrence_sink = occurrence_sink

    def route(
        self, session_id: str, run_id: str, run_input: Input
    ) -> tuple[State | None, JsonObject | None]:
        """意图识别信息准备通道分流（ADR-024 v2）。

        返回 ``(state, interp_context)``：
        - state 非 None：确定性命中（rejected/clarification），用其走完后置义务；
        - state None + interp_context 非 None：信息准备完成，调用方把它拼接进
          prompt 交主 LLM 生成（run()），物化时把 interp_context 传给 sink；
        - state None + interp_context None：走纯 run() 链路。

        只在 validation.ok 之后被调用；同一安全校验不重复（通道不跑进护栏）。
        开关 off / 未注入 runner / 通道异常 → (None, None)（fail-open 分桶留证
        ADR-024 §6.2-2，不吞任务、不造假绿）。命中分支的 ack/fan-in/task_store
        更新由编排的公共后置路径承担，本方法不旁路丢义务。
        """
        from services.orchestrator.request_context import generation_path_var

        def record(path: str, branch: str) -> None:
            """设本请求 path（供 cost_sink 读）+ occurrence 留证（ADR-019 D2/D3）。"""
            generation_path_var.set(path)
            if self._occurrence_sink is not None:
                self._occurrence_sink(session_id, run_id, path, branch)

        if self._runner is None:
            record("llm-only", "no-runner")
            return None, None
        if os.getenv(_ENV_DETERMINISTIC, "on").strip().lower() == "off":
            record("llm-only", "disabled")
            return None, None
        try:
            result = self._runner(run_input, session_id, run_id)
            branch = str(result.get("branch", ""))
            base = State.initial(session_id, run_id, run_input.text, run_input.grid)
            path = str(result.get("generation_path", "deterministic"))
            logger.info("deterministic branch=%s path=%s session=%s run=%s",
                        branch, path, session_id, run_id)
            if branch == "rejected":
                record(path, branch)
                # 越界为确定性失败：显式 FAILED 终态，绝不静默回落云端。
                reason = normalize_reason(str(result.get("reason") or ""), branch)
                evidence = str(result.get("evidence_ref") or "").strip() or (
                    f"deterministic/{session_id}/{run_id}/{branch}"
                )
                return base.terminate(
                    Decision(DecisionKind.FAILED, reason_code=reason),
                    evidence_ref=evidence,
                ), None
            if branch == "clarification":
                record(path, branch)
                # B2（review）：把精准反问信息带出 ChannelResult → SessionRow。
                # State.pause(reason) 不写 spec.reason，故用 contextvar 传载荷，
                # 由 WriteBack 落到 mark_awaiting_input(evidence_ref=...)。
                from services.orchestrator.request_context import (
                    clarification_payload_var,
                )

                reason = str(result.get("reason") or "").strip() or "SPEC_MISSING"
                choices = result.get("target_choices")
                raw_slots = result.get("missing_slots")
                missing_slots = (
                    [str(slot) for slot in raw_slots]
                    if isinstance(raw_slots, list) else []
                )
                clarification_payload_var.set(json.dumps(
                    {
                        "reason": reason,
                        "question_kind": str(result.get("question_kind") or ""),
                        "choices": choices or [],
                        "missing_slots": missing_slots,
                    },
                    ensure_ascii=False, default=str,
                ))
                return base.pause(reason), None
            if branch == "cancelled":
                # 对话取消真闭环（2026-12-01 审计修复）：通道已执行取消
                # （bundle 删除 + 任务行 CANCELLED），此处落确定性终态。
                # USER_CANCELLED 是合法 ReasonCode（normalize_reason 直通）；
                # 不走 DONE——DONE 无 bundle 会被 write_back 判假绿。
                record(path, branch)
                interp = result.get("interp_context")
                target = interp.get("target") if isinstance(interp, dict) else None
                bundle_id = str((target or {}).get("bundle_id") or "")
                return base.terminate(
                    Decision(DecisionKind.FAILED, reason_code="USER_CANCELLED"),
                    evidence_ref=f"cancel/{bundle_id or session_id}",
                ), None
            if branch == "prepared" or (
                branch == "llm_fallback" and result.get("interp_context") is not None
            ):
                # 信息准备完成：交主 LLM 生成（run()），不产代码、不进沙箱。
                interp = result.get("interp_context")
                record(
                    "llm-prepared" if isinstance(interp, dict) else "llm-only",
                    branch,
                )
                if isinstance(interp, dict):
                    return None, interp
                return None, None
            # 其余（解释器 fallback 无上下文 / 未知分支）→ 纯 LLM 链路。
            record("llm-only", branch or "llm_fallback")
            return None, None
        except Exception as exc:  # noqa: BLE001 - 通道故障 fail-open 到 LLM，不阻断任务
            # fail-open 分流（ADR-024 §6.2-2）：按异常类型分桶留证，区分
            # "解释器/规划器 bug"与"真长尾句式"，确定性覆盖侵蚀可观测。
            err_class = type(exc).__name__
            logger.warning("deterministic runner failed (%s), fall back to run(): %s",
                           err_class, exc)
            record("llm-only", f"error:{err_class}")
            return None, None
