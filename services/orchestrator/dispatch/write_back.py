"""五件套之五：WriteBack——终态回写 + 事实摘要 + task_turn（§4.2-A）。

自 dispatcher._write_back/_write_fact/_write_task_turn 原地拆出：run() 终态
映射回 SessionService（§5.2 状态迁移集中一处）、DONE 事实落账、ADR-009/012
task_turn 版本链。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable

from packages.agent_core.types import JsonObject, State, TerminalKind
from packages.contracts.enums import ReasonCode, SessionState
from services.control_plane.sessions.service import SessionService
from services.orchestrator.dispatch.fields import (
    _EVIDENCE_PREFIX,
    _FIELD_BRANCH,
    _FIELD_DESC,
    _FIELD_FACT_REF,
    _FIELD_PARENT_TURN,
    _FIELD_TURN_INDEX,
    _NO_BUNDLE_REASON,
    Task,
    task_str,
)
from services.orchestrator.llm_artifact import LlmArtifactSinkFn
from services.orchestrator.memory.fact_summary import (
    build_fact_summary,
    fact_summary_from_payload,
    render_fact_summary,
)
from services.orchestrator.memory.fact_summary_store import encode_fact_ref
from services.orchestrator.memory.ports import FactSummaryStorePort
from services.orchestrator.tasks.ports import TaskStorePort, TaskTurnStorePort

logger = logging.getLogger(__name__)


def _is_live_run(row_run_id: str, state_run_id: str) -> bool:
    """回写 run 归属判定：一致或 state_run 是 row run 的门禁重掷派生（-gN）。"""
    return state_run_id == row_run_id or re.fullmatch(rf"{re.escape(row_run_id)}-g\d+", state_run_id) is not None


class WriteBack:
    """终态回写协作件：会话状态机迁移 + FactSummary + task_turn 三写收敛。"""

    def __init__(
        self,
        deps: object,
        sessions: SessionService,
        fact_summary_store: FactSummaryStorePort | None,
        task_store: TaskStorePort | None,
        task_turn_store: TaskTurnStorePort | None,
        llm_artifact_sink: LlmArtifactSinkFn | None,
        artifact_verifier: Callable[[str, str], bool] | None,
    ) -> None:
        self._deps = deps
        self._sessions = sessions
        self._fact_summary_store = fact_summary_store
        self._task_store = task_store
        self._task_turn_store = task_turn_store
        self._llm_artifact_sink = llm_artifact_sink
        self._artifact_verifier = artifact_verifier

    def write_fact(
        self, session_id: str, state: State, last_intent: str, widget_type: str,
        *, task_id: str = "", status: str = "done", reason_code: str = "",
    ) -> None:
        """ADR-009 §1.3-B：终态生成并落**跨轮累积**的 FactSummary（零 LLM）。

        ADR-028 目标3/7：FAILED/CANCELLED 也写事实条目（status+reason_code），
        失败/取消进记忆层——续做时用户与 LLM 都能拿到上一轮为什么失败。
        读取最新事实 payload → 确定性合并（同 task 覆盖 / 跨 task 追加 /
        MAX_FACT_TASKS LRU 淘汰）→ 新行追加。读失败按首轮尽力写（不阻断）。
        """
        if self._fact_summary_store is None:
            return

        from services.orchestrator.dispatch.fact_reader import (
            read_fact_summary_with_index,
        )

        # 读上一轮 turn 也走容错（读失败按 turn 1 尽力写，不阻断已完成的会话）
        prev_turn, _ = read_fact_summary_with_index(self._fact_summary_store, session_id)
        try:
            prev = fact_summary_from_payload(
                self._fact_summary_store.latest_payload(session_id)
            )
        except Exception as exc:  # noqa: BLE001 - 累积输入读失败退化为首轮
            logger.warning("fact prev payload read failed; treat as first turn: %s", exc)
            prev = None
        fact = build_fact_summary(
            session_id, state,
            turn_index=prev_turn + 1,
            last_intent=last_intent,
            widget_type=widget_type,
            prev=prev,
            task_id=task_id,
            status=status,
            reason_code=reason_code,
        )
        self._fact_summary_store.append(
            session_id, fact.turn_index,
            {
                "session_id": fact.session_id,
                "turn_index": fact.turn_index,
                "tasks": [
                    {
                        "widget_type": t.widget_type, "grid": t.grid,
                        "palette": t.palette, "key_features": list(t.key_features),
                        "last_intent": t.last_intent, "turn_count": t.turn_count,
                        "status": t.status, "reason_code": t.reason_code,
                    }
                    for t in fact.tasks
                ],
            },
            render_fact_summary(fact),
        )

    def _write_terminal_fact(
        self, session_id: str, state: State, last_intent: str, widget_type: str,
        *, status: str, reason_code: str, task_id: str = "",
    ) -> None:
        """FAILED/CANCELLED 终态事实写入（尽力而为：失败只丢证据不阻断）。"""
        try:
            self.write_fact(
                session_id, state, last_intent, widget_type,
                task_id=task_id, status=status, reason_code=reason_code,
            )
        except Exception as exc:  # noqa: BLE001 - 事实写失败只丢证据
            logger.warning("terminal fact write failed; continue: %s", exc)

    def write_back(
        self,
        session_id: str, user_id: str,
        state: State,
        *,
        last_intent: str = "",
        widget_type: str = "custom",
        interp_context: JsonObject | None = None,
        task_id: str = "",
    ) -> None:
        """把 run() 终态映射回 SessionService（§5.2 状态迁移集中一处）。

        Args:
            session_id: 会话标识。
            user_id: 会话 owner（租户校验用，不再传空——review B1）。
            state: run() 返回的最终 State。
            last_intent: 本轮用户描述（ADR-009 FactSummary 用）。
            widget_type: 本轮归一化控件类型（FactSummary 用）。
            interp_context: 信息准备通道产出（ADR-024 v2）；物化 sink 据此做
                图片占位符替换与修改目标版本链成包，None 即普通 assemble。
            task_id: 本轮归属的 generation_task id（§1.3-B 跨轮累积合并键）。
        """
        # ADR-028 竞态守卫（保护 awaiting/done/failed 三路）：
        # ① 用户已取消（run_id 一致）→ 保持 CANCELLED 不被任何回写覆盖，
        #   同时把取消条目记入 FactSummary（失败/取消进记忆层，ADR-028 目标7）；
        # ② 旧 run 迟到回写（run_id 不一致）→ 只写审计绝不覆盖新任务状态。
        # 派生 run（门禁重掷 {run_id}-gN，dispatcher.py 同款派生）视作同一任务
        # 合法回写，不误伤。
        row_now = self._sessions.get(session_id)
        if row_now.state is SessionState.CANCELLED:
            logger.info(
                "session already cancelled by user; keep CANCELLED (run=%s)",
                state.run_id,
            )
            self._write_terminal_fact(
                session_id, state, last_intent, widget_type,
                status="cancelled", reason_code="USER_CANCELLED", task_id=task_id,
            )
            return
        if not _is_live_run(str(row_now.run_id), state.run_id):
            self._record_stale_write_back(session_id, user_id, row_now, state)
            return
        if state.terminal is None:
            # 无终态但进入挂起（ask_user / AWAIT_INPUT）→ 等用户输入
            if state.phase is SessionState.AWAITING_INPUT:
                # B2（review）：deterministic clarification 的 reason 不进 State，
                # 用 contextvar 承载；精准 choices 落 evidence_ref（已有列，无迁移）。
                from services.orchestrator.request_context import (
                    clarification_payload_var,
                )

                payload = clarification_payload_var.get()
                # LLM ask_user 路径（run() 内 ASK_USER pause）：通道 payload 为空，
                # 反问文本在 spec.question——同样带出（反问要带精准信息设计，
                # 2026-11-27 S06 复盘：AWAITING evidence_ref=None 是空洞挂起）。
                if not payload and state.spec.question:
                    payload = json.dumps(
                        {
                            "reason": ReasonCode.CLARIFICATION_REQUIRED.value,
                            "question": state.spec.question,
                            "choices": [],
                            "missing_slots": [],
                        },
                        ensure_ascii=False,
                    )
                payload_obj = json.loads(payload) if payload else {}
                reason = (
                    str(payload_obj.get("reason"))
                    if payload_obj.get("reason")
                    else (state.spec.reason or "SPEC_MISSING")
                )
                self._sessions.mark_awaiting_input(
                    session_id, user_id, reason_code=reason,
                    evidence_ref=payload or None,
                )
            return
        if state.terminal.kind is TerminalKind.DONE:
            # ADR-025 物化收口：物化单链路在 dispatcher._drive_run（含门禁
            # 重掷）——此处只消费已物化的 bundle_ref。None/空 → FAILED 不假绿。
            bundle_ref = state.terminal.bundle_ref
            # ADR-019 D4/D5/#38：DONE 的 bundle_ref 必须是真实产物。M09 成包
            # （BundleService.assemble）本身以三门禁全过为前提，故"bundle 存在且
            # 属主"等价于"该产物已过三门禁"——不必在此重跑 validate_and_test。
            # 空引用（review B6）与校验失败一律不假绿。
            verified = bool(bundle_ref) and (
                self._artifact_verifier is None
                or self._artifact_verifier(bundle_ref, user_id)
            )
            if not verified:
                self._sessions.fail(
                    session_id,
                    _NO_BUNDLE_REASON,
                    f"{_EVIDENCE_PREFIX}/{session_id}/{state.run_id}/unverified-bundle",
                )
            else:
                self._sessions.complete(session_id, bundle_ref)  # type: ignore[arg-type]
                # ADR-009：仅成功且有产物时生成事实；失败 turn 不生成新事实。
                # 写失败只丢事实证据（store 层 fail-closed 抛异常），不回滚已完成的
                # 会话状态、不阻断 ACK——事实是建议不是门禁。
                try:
                    self.write_fact(session_id, state, last_intent, widget_type,
                                    task_id=task_id)
                except Exception as exc:  # noqa: BLE001 - 事实写失败只丢证据
                    logger.warning("fact summary write failed; continue: %s", exc)
        else:
            # FAILED / HANDOFF：原因码 + 证据引用缺一不可（A14）
            # （竞态守卫已在方法入口统一校验 run_id/CANCELLED，此处只管落地。）
            reason = state.terminal.reason_code or "HUMAN_REQUIRED"
            evidence = state.terminal.evidence_ref or (
                f"{_EVIDENCE_PREFIX}/{session_id}/{state.run_id}"
            )
            self._sessions.fail(session_id, reason, evidence)
            # ADR-028 目标3：失败轮次进记忆层（续做时失败原因可回溯）。
            self._write_terminal_fact(
                session_id, state, last_intent, widget_type,
                status="failed", reason_code=reason, task_id=task_id,
            )

    def _record_stale_write_back(
        self, session_id: str, user_id: str, row_now: object, state: State,
    ) -> None:
        """ADR-028 决策7：迟到回写只留审计证据，绝不覆盖当前会话状态。"""
        from services.control_plane.audit.ledger import AuditActions

        expected = getattr(row_now, "run_id", "")
        logger.warning(
            "stale write-back skipped: session=%s expected_run=%s late_run=%s",
            session_id, expected, state.run_id,
        )
        try:
            self._sessions.audit.append(
                user_id=user_id,
                session_id=session_id,
                action=AuditActions.STALE_WRITE_BACK_SKIPPED,
                decision="STALE_WRITE_BACK_SKIPPED",
                payload={
                    "expected_run_id": expected,
                    "late_run_id": state.run_id,
                    "state": getattr(getattr(row_now, "state", None), "value", ""),
                },
                trace_id="",
            )
        except Exception as exc:  # noqa: BLE001 - 审计失败不阻断回写降级路径
            logger.error("stale write-back audit failed: %s", exc)

    def write_task_turn(
        self, task_id: str, session_id: str, run_id: str, task: Task, state: State,
        *, fact_index: int = 0,
    ) -> None:
        """ADR-009：迭代修改写一条 task_turn（turn_id 幂等，PG 失败由 store fail-closed）。

        ``fact_index`` 是本轮 run 实际使用的事实快照序号（M6 修复）：载荷缺
        fact_summary_ref 时按本轮真实读取的快照编码，让下一次 fork 能读回
        「本轮看到的上下文」而不是空引用。
        """
        store = self._task_store
        turn_store = self._task_turn_store
        if store is None or turn_store is None:
            return
        # ADR-012 B13：branch_id 从任务载荷透传（缺省 main，兼容无分支流程）
        branch_id = task_str(task.get(_FIELD_BRANCH)) or "main"
        # 复审修复（BLOCKER）：fork 预置轮的 index 从 payload 复用；分支场景不再对 root
        # task 调 allocate_turn（否则污染 root last_turn_index，且与 fork 预置轮 index 不一致）。
        fork_index = task_str(task.get(_FIELD_TURN_INDEX))
        if branch_id != "main" and fork_index.isdigit():
            turn_index = int(fork_index)
        else:
            # S6（review）：advisory 锁原子分配，避免并发同任务迭代撞 turn_index
            turn_index = store.allocate_turn(task_id)
        result_ref = (
            state.terminal.bundle_ref
            if state.terminal and state.terminal.kind is TerminalKind.DONE
            else None
        )
        from services.orchestrator.tasks.pg_stores import TaskTurnData
        from services.orchestrator.tasks.pg_stores import turn_id as derive_turn_id
        from services.orchestrator.tasks.states import TaskState

        parent_turn_id = task_str(task.get(_FIELD_PARENT_TURN)) or None
        # 复审修复：单一事实源派生 id，与 pg_branch 预置轮同 key（不再内联两套规则）。
        turn_id_value = derive_turn_id(task_id, turn_index, branch_id)
        # ADR-012 B9/B13：事实摘要引用从任务载荷透传（分叉点快照），成本按 run_id 归因；
        # 载荷缺省（首轮）按本轮真实读取的快照编码（M6 修复：引用链不再恒空）。
        fact_ref = task_str(task.get(_FIELD_FACT_REF)) or (
            encode_fact_ref(session_id, fact_index) if fact_index > 0 else None
        )
        cost_ref = run_id  # cost_ledger.run_id 唯一，按 run_id 归因到本轮（不虚构 evidence_ref 列）
        turn = TaskTurnData(
            task_id=task_id,
            turn_index=turn_index,
            parent_run_id=run_id,
            run_id=run_id,
            user_intent=task_str(task.get(_FIELD_DESC)),
            fact_summary_ref=fact_ref,
            result_bundle_ref=result_ref or "",
            cost_ref=cost_ref,
            state=TaskState.DONE.value if result_ref else TaskState.FAILED.value,
            id=turn_id_value,
            branch_id=branch_id,
            parent_turn_id=parent_turn_id,
        )
        turn_store.append(turn)
        # 复审修复（BLOCKER）：分支执行轮的产物/游标写分支 task 行，不污染 root task
        # 的 current_bundle_ref 与 last_turn_index（后者曾让分支轮凭空推进 root head）。
        terminal_state = TaskState.DONE.value if result_ref else TaskState.FAILED.value
        state_target = branch_id if branch_id != "main" else task_id
        store.update_state(
            state_target,
            terminal_state,
            current_bundle_ref=result_ref,
            last_turn_index=turn_index,
        )
