"""M04 编排回路 dispatcher（B1b + review B1/B2/B3/B6 修复）。

把「提交描述 → 入队 → 消费 → agent loop → 终态回写」接成生产可运行链路：
- RedisTaskQueue：Redis Streams 队列（consumer group + 成功后 ACK + PEL 重投）；
- Dispatcher.process_one：取任务跑 M03 run()，终态映射回 SessionService。

关键不变量（review 修复）：
- 任务携带 user_id，挂起回写用真实 owner（不再传空，避免 ForbiddenError）；
- 仅 run()+回写成功才 ACK；失败留 PEL，由 xautoclaim 重投，超上限写死信+
  fail 落终态（不静默丢任务）；
- 恢复任务由 worker 从 sessions 表按 run_id 反查完整 session_id/user_id 后入队；
- DONE 无 bundle_ref 转 FAILED（M08 未接入前不假绿）。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Final, cast
from uuid import uuid4

import redis

from packages.agent_core.injection import Deps
from packages.agent_core.loop.run import run
from packages.agent_core.tools.registry import level0
from packages.agent_core.types import (
    Decision,
    DecisionKind,
    Input,
    JsonObject,
    State,
    TerminalKind,
)
from packages.contracts.enums import ReasonCode, SessionState
from packages.contracts.types import TaskFields
from services.control_plane.sessions.service import SessionService
from services.guardrails.types import ValidationResult
from services.orchestrator.llm_artifact import LlmArtifactSinkFn
from services.orchestrator.memory.fact_summary import (
    build_fact_summary,
    render_fact_summary,
)
from services.orchestrator.memory.fact_summary_store import encode_fact_ref
from services.orchestrator.memory.ports import FactSummaryStorePort
from services.orchestrator.reasoning import ReasoningStage
from services.orchestrator.reasoning_events import ReasoningSink
from services.orchestrator.tasks.ports import (
    PlanLLM,
    PlanningFacts,
    TaskStorePort,
    TaskTurnStorePort,
)
from services.orchestrator.tasks.states import TaskState

if TYPE_CHECKING:
    from services.orchestrator.tasks.fanout import FanoutResult

logger = logging.getLogger(__name__)
"""dispatcher 模块日志器（事实摘要写失败只告警不阻断主流程）。"""


def _l0_catalog() -> tuple[JsonObject, ...]:
    """从启动期冻结的 registry 取 L0 目录（ADR-003 / B1）。"""
    return tuple(level0())


# A1（v1.8 接线）：校验链可注入入口。签名只取生产可提供的入参，
# 复杂端口（embedder/store 等）由装配层绑定成闭包，dispatcher 不感知（关注点分离）。
ValidatorFn = Callable[[str, TaskFields], ValidationResult]

# P1：确定性通道钩子。返回内部 dict（branch/bundle/reason/missing_slots），
# 只在 validation.ok 后调用，命中 compiled 走确定性成包、其余交回 run()。
DeterministicRunnerFn = Callable[[Input, str, str], dict[str, object]]
OccurrenceSink = Callable[[str, str, str, str], None]
"""ADR-019 D3：(session_id, run_id, generation_path, branch) 分流决策留证回调。"""
_ENV_DETERMINISTIC: Final[str] = "WIDGETPILOT_DETERMINISTIC"
# 校验「硬拒绝」原因码（不放行进模型且转 FAILED）：输入护栏命中 / 越界 / 预算 / 契约不符。
# 其余 ok=False（规格缺失/冲突、role 歧义 INPUT_INVALID、澄清请求）按语义挂起转 AWAITING_INPUT，
# 对齐 M06 §3.2「护栏拒绝 vs 语义补充」两类去向，也对齐 §3.3 状态机。
_REJECT_CODES: Final[frozenset[ReasonCode]] = frozenset(
    {
        ReasonCode.GUARD_INPUT_HIT,
        ReasonCode.INTENT_OUT_OF_SCOPE,
        ReasonCode.BUDGET_EXHAUSTED,
        ReasonCode.CONTRACT_MISMATCH,
    }
)

_TASK_FIELDS: Final[str] = "data"
_GROUP: Final[str] = "orchestrator"
_CONSUMER: Final[str] = "worker-1"
_FIELD_SESSION: Final[str] = "session_id"
_FIELD_RUN: Final[str] = "run_id"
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
"""重试计数（无下划线前缀 = 随 Stream 持久化，跨 XAUTOCLAIM 往返保持；review 复审 B2）。"""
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

_TERMINAL_SESSION_STATES: Final[frozenset[SessionState]] = frozenset(
    {SessionState.COMPLETED, SessionState.FAILED, SessionState.CANCELLED}
)
"""终态会话集合（与 sessions.service._TERMINAL_STATES 同口径；消费侧防御校验用）。"""


type TaskValue = str | list[str] | None
"""任务字段值：wire 上是 JSON 对象，附件 id 列表与可空规格都是合法形态。"""

type Task = dict[str, TaskValue]
"""任务载荷：session_id/user_id/run_id/description/grid + 内部重试/消息 id。"""


def _as_str(value: bytes | str | None) -> str:
    """把 redis-py 的 bytes/str 统一解码为 str（wire 契约用字符串）。

    Args:
        value: Redis 返回的 bytes 或 str 值（缺键时为 None）。
    """
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value if value is not None else ""


def _task_str(value: TaskValue) -> str:
    """把任务字段值收窄为 str（任务 JSON 边界仍可能含 list，沿用旧 str() 行为）。"""
    return str(value) if value is not None else ""


def _normalize_reason(raw: str, branch: str) -> str:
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
        _task_str(task.get(_FIELD_RESUME)) == "1"
        or _task_str(task.get(_FIELD_CLARIFICATION_REPLY)) == "1"
    )


def _task_attachments(task: Task) -> list[str]:
    """从任务载荷收窄附件 id 列表（B2：attachment_refs 透传给 run Input）。

    畸形标量输入按单元素列表包裹，保持与 _check_guardrail 旧归一逻辑等价。
    """
    raw = task.get(_FIELD_ATTACHMENTS, [])
    if isinstance(raw, list):
        return [str(item) for item in raw]
    return [str(raw)] if raw else []


def _read_fact_summary_with_index(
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


def _read_fact_summary(
    store: FactSummaryStorePort | None, session_id: str
) -> str:
    """只取渲染文本（装配用）；读失败为空串。"""
    return _read_fact_summary_with_index(store, session_id)[1]


def _decode_message(msg_id: str | bytes, fields: dict[bytes | str, bytes | str]) -> Task:
    """把一条 Stream 消息解码为 Task（兼容 bytes 键，附内部消息 id）。

    Args:
        msg_id: Stream 消息 id。
        fields: XREADGROUP/XAUTOCLAIM 返回的消息字段映射。

    Returns:
        含 _msg_id 的任务字典。
    """
    raw = next(
        (v for k, v in fields.items() if _as_str(k) == _TASK_FIELDS),
        "{}",
    )
    task: Task = json.loads(_as_str(raw))
    task[_FIELD_MSG_ID] = _as_str(msg_id)
    return task


class RedisTaskQueue:
    """Redis Streams 任务队列：XADD 入队 + XREADGROUP/XAUTOCLAIM 消费 + 成功 ACK。"""

    def __init__(
        self,
        redis_url: str,
        key: str,
        consumer: str = _CONSUMER,
    ) -> None:
        """注入 Redis URL、Stream key 与消费者标识。

        Args:
            redis_url: Redis 连接串。
            key: Stream 键名（按部署隔离）。
            consumer: consumer group 内的消费者名（多 worker 各不同）。
        """
        self._redis_url = redis_url
        self._key = key
        self._consumer = consumer
        self._client: redis.Redis | None = None

    def _conn(self) -> redis.Redis:
        """惰性创建同步 Redis 客户端。"""
        if self._client is None:
            self._client = redis.from_url(self._redis_url)
        return self._client

    def _ensure_group(self, client: redis.Redis) -> None:
        """确保 consumer group 存在（首次消费时建，已存在则忽略）。"""
        try:
            client.xgroup_create(self._key, _GROUP, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def enqueue(self, task: Task) -> str:
        """把任务写入 Stream（XADD）；清除上次投递的内部字段。

        Args:
            task: 任务载荷（session_id/user_id/run_id/description/grid）。

        Returns:
            Stream 消息 id。
        """
        wire = {k: v for k, v in task.items() if not k.startswith("_")}
        return str(self._conn().xadd(self._key, {_TASK_FIELDS: json.dumps(wire)}))

    def consume(self, batch: int = 1) -> list[Task]:
        """先重投本消费者超时 PEL，再读新消息（至少一次投递）。

        Args:
            batch: 单次最多读取条数。

        Returns:
            任务载荷列表；无待处理任务返回空列表。
        """
        client = self._conn()
        self._ensure_group(client)
        reclaimed = self._reclaim(client, batch)
        if reclaimed:
            return reclaimed
        streams = client.xreadgroup(
            _GROUP,
            self._consumer,
            {self._key: ">"},
            count=batch,
            block=_DEFAULT_BLOCK_MS,
        )
        if not streams:
            return []
        tasks: list[Task] = []
        # redis-py 类型桩把 xreadgroup 的返回收窄成 int，这里按 wire 契约显式断言：
        # [(stream, [(msg_id, fields), ...])]，字段再由 _decode_message 解码。
        groups = cast(
            list[
                tuple[
                    bytes | str,
                    list[tuple[str | bytes, dict[bytes | str, bytes | str]]],
                ]
            ],
            streams,
        )
        for _stream, messages in groups:
            for msg_id, fields in messages:
                tasks.append(_decode_message(msg_id, fields))
        return tasks

    def _reclaim(self, client: redis.Redis, batch: int) -> list[Task]:
        """XAUTOCLAIM 认领超时 PEL，带递增计数重新入队后 ACK 旧消息。

        Stream 消息不可变，重试计数必须随「新入队消息」持久化才能跨轮次累计
        （复审 B2：仅在内存 task 上递增会每轮从 0 重置，死信永不触发）。
        重新入队后返回空列表，由 consume 的正常 ``>`` 路径读到新消息。

        Args:
            client: Redis 客户端。
            batch: 最多认领条数。

        Returns:
            永远返回空列表（重投的消息已重新入队，走正常读取）。
        """
        try:
            _next, claimed, _deleted = client.xautoclaim(
                self._key,
                _GROUP,
                self._consumer,
                min_idle_time=_CLAIM_IDLE_MS,
                start_id="0-0",
                count=batch,
            )
        except redis.ResponseError:
            return []  # 老版本 Redis 无 XAUTOCLAIM：退化为只读新消息
        for msg_id, fields in claimed:
            task = _decode_message(msg_id, fields)
            retries = int(_task_str(task.get(_FIELD_RETRIES, "0")) or "0") + 1
            task[_FIELD_RETRIES] = str(retries)
            task.pop(_FIELD_MSG_ID, None)  # 新消息会分配新 msg_id
            self.enqueue(task)
            self._conn().xack(self._key, _GROUP, msg_id)  # ACK 旧消息，PEL 不残留
        return []

    def ack(self, task: Task) -> None:
        """确认任务成功处理（XACK）。

        Args:
            task: consume 返回的任务（含内部 _msg_id）。
        """
        msg_id = _task_str(task.get(_FIELD_MSG_ID)) or None
        if msg_id:
            self._conn().xack(self._key, _GROUP, msg_id)

    def dead_letter(self, task: Task) -> None:
        """重试用尽后写死信 Stream 并 ACK 原消息（人工介入入口）。

        Args:
            task: 失败任务。
        """
        self._conn().xadd(
            self._key + _DEAD_LETTER_SUFFIX,
            {
                _TASK_FIELDS: json.dumps(
                    {k: v for k, v in task.items() if not k.startswith("_")}
                )
            },
        )
        self.ack(task)

    def replay_expired(self, tasks: list[Task]) -> int:
        """把恢复扫描得到的完整任务重新入队（worker 反查 session 后调用）。

        Args:
            tasks: 每条含 session_id/user_id/run_id 的完整任务。

        Returns:
            重新入队条数。
        """
        for task in tasks:
            self.enqueue(task)
        return len(tasks)


class Dispatcher:
    """消费任务并驱动 agent loop，终态回写会话状态。"""

    def __init__(
        self,
        queue: RedisTaskQueue,
        deps: Deps,
        sessions: SessionService,
        validator: ValidatorFn,
        input_enricher: Callable[[Input], Input] | None = None,
        cost_sink: Callable[[State], None] | None = None,
        fact_summary_store: FactSummaryStorePort | None = None,
        *,
        task_store: TaskStorePort | None = None,
        plan_llm: PlanLLM | None = None,
        task_turn_store: TaskTurnStorePort | None = None,
        deterministic_runner: DeterministicRunnerFn | None = None,
        terminal_event_emitter: Callable[[State], None] | None = None,
        artifact_verifier: Callable[[str, str], bool] | None = None,
        occurrence_sink: OccurrenceSink | None = None,
        reasoning_sink_factory: Callable[[str, str], ReasoningSink] | None = None,
        llm_artifact_sink: LlmArtifactSinkFn | None = None,
    ) -> None:
        """注入任务队列、执行依赖、会话服务与校验链（状态回写入口）。

        Args:
            queue: 任务队列（消费 + ACK + 死信）。
            deps: M03 run() 的全部依赖（生产真实 / 测试 fake）。
            sessions: 会话状态机服务（终态回写）。
            validator: M06 校验链入口（A1）；生产注入真实装配，测试注入放行桩。
            input_enricher: v1.6 上下文端口注入回调（生产由 worker 绑定真实
                Preference/Procedure 端口）；None 时 Input 不带数据端口，装配省略对应槽。
            cost_sink: B7 终态成本落账回调（生产由 worker 绑定真实 PG）；
                None 时不落账（run 的注入点，非测试兼容桩）。
            fact_summary_store: ADR-009 会话事实摘要存储（生产 PgFactSummaryStore）；
                None 时不注入/不生成事实（无存储即无事实，非测试兼容桩）。
            task_store: ADR-006 generation_task 存储（生产 PgGenerationTaskStore）；
                多任务落库与 fan-in 查询。None 时多任务路径不可用（fail-fast）。
            plan_llm: ADR-006 约束式规划器真实端口；None 时多任务规划 fail-fast。
            task_turn_store: ADR-009 task_turn 存储（生产 PgTaskTurnStore）。
            deterministic_runner: P1 确定性通道钩子；None 或 WIDGETPILOT_DETERMINISTIC=off
                时为零注入，process_one 行为与历史逐字一致。
            terminal_event_emitter: #42 确定性命中分支的终态事件发射器（生产由
                worker 注入 TypedEventEmitter 闭包；测试注入记录器）。None 时命中
                分支不发终态事件（历史行为；llm_fallback 仍由 run() 内部发）。
            artifact_verifier: ADR-019 D4/D5：校验 (bundle_id, user_id) 对应真实
                产物（M09 widget_bundle 存在且属主；成包即已过三门禁）。生产由
                worker 注入 BundleService.get 闭包；None 时保留历史行为（仅空串
                拒绝），仅用于未接产物的单测。
            occurrence_sink: ADR-019 D3 分流决策留证回调（生产 worker 绑定 PG
                store）。None 时不留痕（历史行为）；用于统计全分支漏斗。
            reasoning_sink_factory: ADR-008 L2 确定性解释写入端口工厂，按
                (session_id, run_id) 绑定 emitter；None 时不产 L2（部署形态，非桩）。
            llm_artifact_sink: ADR-021 LLM 兜底路径产物物化工厂（模型 DONE 信封
                的 spec.tsx → 三门禁 → 真成包）。DONE 且 bundle_ref 为空但
                spec.tsx 非空时调用；成功用真实 bundle_id 走 verified/complete
                路径，失败保持 FAILED 不假绿。None 且 tsx 非空 → 维持 FAILED
                （不静默）。generation_path 保持 "llm-only"（由 _try_deterministic 设置）。
        子任务直接走 run() 单 agent 内核（ADR-011：角色层已移除）。
        """
        self._queue = queue
        self._deps = deps
        self._sessions = sessions
        self._validator = validator
        self._input_enricher = input_enricher
        self._cost_sink = cost_sink
        self._fact_summary_store = fact_summary_store
        self._task_store = task_store
        self._plan_llm = plan_llm
        self._task_turn_store = task_turn_store
        self._deterministic_runner = deterministic_runner
        self._terminal_event_emitter = terminal_event_emitter
        self._artifact_verifier = artifact_verifier
        self._occurrence_sink = occurrence_sink
        self._reasoning_sink_factory = reasoning_sink_factory
        self._llm_artifact_sink = llm_artifact_sink
        # question 事件化补漏（ADR-024 N1）：validate_chain 语义挂起与扇出子任务
        # 澄清此前只回写状态不发事件帧；生产由 worker 注入，缺省从 deps 装配
        # （deps 有 event_bus/seq_allocator 即可直发，测试形态同样生效）。
        from services.orchestrator.dispatcher_events import make_ask_user_event_emitter

        self._ask_user_emitter = make_ask_user_event_emitter(deps)
        # Coordinator fan-in 事件的原子 seq 分配器：统一 seq 域（2026-11-27）——
        # 优先复用 deps 注入的实例（与 run 内核/护栏同计数器）；deps 未注入时
        # 按队列 Redis URL 构造（同 key 同域），两者皆无则 fan-in fail-fast。
        from services.orchestrator.tasks.events import RedisSeqAllocator

        redis_url = getattr(queue, "_redis_url", "")
        self._seq_allocator = (
            deps.seq_allocator
            if deps.seq_allocator is not None
            else (RedisSeqAllocator(str(redis_url)) if redis_url else None)
        )

    def _write_fact(
        self, session_id: str, state: State, last_intent: str, widget_type: str
    ) -> None:
        """ADR-009：DONE 终态生成并落一条 FactSummary（零 LLM，幂等）。"""
        if self._fact_summary_store is None:
            return
        # 读上一轮 turn 也走容错（读失败按 turn 1 尽力写，不阻断已完成的会话）
        prev_turn, _ = _read_fact_summary_with_index(self._fact_summary_store, session_id)
        fact = build_fact_summary(
            session_id, state,
            turn_index=prev_turn + 1,
            last_intent=last_intent,
            widget_type=widget_type,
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
                    }
                    for t in fact.tasks
                ],
            },
            render_fact_summary(fact),
        )

    def _try_deterministic(
        self, session_id: str, run_id: str, run_input: Input
    ) -> tuple[State | None, JsonObject | None]:
        """意图识别信息准备通道分流（ADR-024 v2）。

        返回 ``(state, interp_context)``：
        - state 非 None：确定性命中（rejected/clarification），用其走完后置义务；
        - state None + interp_context 非 None：信息准备完成，调用方把它拼接进
          prompt 交主 LLM 生成（run()），物化时把 interp_context 传给 sink；
        - state None + interp_context None：走纯 run() 链路。

        只在 validation.ok 之后被调用；同一安全校验不重复（通道不跑进护栏）。
        开关 off / 未注入 runner / 通道异常 → (None, None)（fail-open，不吞任务、
        不造假绿）。命中分支的 ack/fan-in/task_store 更新由调用方 process_one 的
        公共后置路径承担，本方法不旁路丢义务。
        """
        from services.orchestrator.request_context import generation_path_var

        def record(path: str, branch: str) -> None:
            """设本请求 path（供 cost_sink 读）+ occurrence 留证（ADR-019 D2/D3）。"""
            generation_path_var.set(path)
            if self._occurrence_sink is not None:
                self._occurrence_sink(session_id, run_id, path, branch)

        if self._deterministic_runner is None:
            record("llm-only", "no-runner")
            return None, None
        if os.getenv(_ENV_DETERMINISTIC, "on").strip().lower() == "off":
            record("llm-only", "disabled")
            return None, None
        try:
            result = self._deterministic_runner(run_input, session_id, run_id)
            branch = str(result.get("branch", ""))
            base = State.initial(session_id, run_id, run_input.text, run_input.grid)
            path = str(result.get("generation_path", "deterministic"))
            logger.info("deterministic branch=%s path=%s session=%s run=%s",
                        branch, path, session_id, run_id)
            if branch == "rejected":
                record(path, branch)
                # 越界为确定性失败：显式 FAILED 终态，绝不静默回落云端。
                reason = _normalize_reason(str(result.get("reason") or ""), branch)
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
                # 由 _write_back 落到 mark_awaiting_input(evidence_ref=...)。
                from services.orchestrator.request_context import (
                    clarification_payload_var,
                )

                reason = str(result.get("reason") or "").strip() or "SPEC_MISSING"
                choices = result.get("target_choices")
                import json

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

    def _write_back(
        self,
        session_id: str, user_id: str,
        state: State,
        *,
        last_intent: str = "",
        widget_type: str = "custom",
        interp_context: JsonObject | None = None,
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
        """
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
            bundle_ref = state.terminal.bundle_ref
            # ADR-021：模型 DONE 信封自报 tsx 但没有真实产物时，由注入的
            # llm_artifact_sink 物化（最小 spec → 三门禁 → 真成包）。成功则用
            # 真实 bundle_id 走下方的 verified/complete 原路径；失败（None）或
            # 未注入 sink → bundle_ref 保持为空 → 走 FAILED，绝不假绿。
            # generation_path 保持 "llm-only"（已由 _try_deterministic 设置）。
            tsx = state.spec.tsx
            if not bundle_ref and tsx and self._llm_artifact_sink is not None:
                materialized = self._llm_artifact_sink(
                    session_id, state.run_id, user_id,
                    last_intent, state.spec.grid, tsx, interp_context,
                )
                if materialized:
                    bundle_ref, elapsed_ms = materialized
                    # ADR-013 §3.4：LLM 物化分支补同款沙箱真耗时回灌——run() 的
                    # 终态落账早于 sink 三门禁执行，成本账 sandbox_minutes 恒 0；
                    # 这里按 run_id 回灌真耗时（账本列级 UPDATE，无账行时静默）。
                    if elapsed_ms > 0 and self._deps.cost_ledger is not None:
                        self._deps.cost_ledger.update_sandbox_minutes(
                            state.run_id, elapsed_ms / 60_000.0
                        )
            # ADR-019 D4/D5/#38：DONE 的 bundle_ref 必须是真实产物。M09 成包
            # （BundleService.assemble）本身以三门禁全过为前提，故"bundle 存在且
            # 属主"等价于"该产物已过三门禁"——不必在此重跑 validate_and_test
            # （LLM 终态也无 spec/source_ref/manifest 三个入参）。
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
                    self._write_fact(session_id, state, last_intent, widget_type)
                except Exception as exc:  # noqa: BLE001 - 事实写失败只丢证据
                    logger.warning("fact summary write failed; continue: %s", exc)
        else:
            # FAILED / HANDOFF：原因码 + 证据引用缺一不可（A14）
            # 生成中取消（ADR-024 §4.2-B）：用户 cancel 已把会话置 CANCELLED，
            # run() 到边界的 USER_CANCELLED 终态不再覆盖（用户取消语义优先，
            # 不因回写顺序把 CANCELLED 改写成 FAILED）。
            row_now = self._sessions.get(session_id)
            if row_now.state is SessionState.CANCELLED:
                logger.info("session already cancelled by user; keep CANCELLED (run=%s)", state.run_id)
                return
            reason = state.terminal.reason_code or "HUMAN_REQUIRED"
            evidence = state.terminal.evidence_ref or (
                f"{_EVIDENCE_PREFIX}/{session_id}/{state.run_id}"
            )
            self._sessions.fail(session_id, reason, evidence)

    def _check_guardrail(
        self, session_id: str, run_id: str, user_id: str, task: Task
    ) -> ValidationResult | None:
        """A1：run() 前过 M06 校验链；返回放行结论或 None（未校验/恢复跳过）。

        把任务字段收敛成一个 dict 传给装配层绑定的 validator 闭包——dispatcher
        不感知 embedder/store 等重依赖（由 worker 装配时绑定）。命中/挂起在此
        直接回写会话状态并返回 ``ok=False`` 的结论（调用方跳过 run()）；
        放行返回 ``ok=True`` 结论（B2：供 process_one 把全字段传进 run()）；
        恢复任务或未注入 validator 返回 None。

        Args:
            session_id: 会话标识。
            run_id: 执行标识。
            user_id: 会话 owner（回写租户校验用）。
            task: 原始任务字段（校验入参来源）。

        Returns:
            ``None`` = 未校验/恢复跳过（直接 run）；``ok=False`` = 已回写终态须跳过；
            ``ok=True`` = 放行，携带 M06 全字段供下游消费。

        Raises:
            SessionError / ConflictError: 状态回写冲突（与 _write_back 同口径）。
        """
        # M5（v1.8）：恢复任务（worker 从过期租约扫描重建，description 为空）跳过
        # 校验链——首次提交已过护栏，恢复是 checkpoint 续跑而非新请求，
        # 否则空描述会被判 INPUT_INVALID 误挂起，跨实例恢复能力失效。
        if task.get(_FIELD_RESUME) == "1":
            return None
        # 任务字段来自 JSON 边界，逐项归一到 TaskFields 的确定形状；
        # attachment_ids 兼容畸形标量输入（旧装配层也做 list 包裹），保持行为等价。
        attachment_ids = _task_attachments(task)
        fields: TaskFields = {
            "session_id": session_id,
            "run_id": run_id,
            "description": _task_str(task.get(_FIELD_DESC, "")),
            "grid": _task_str(task.get(_FIELD_GRID)) or None,
            "attachment_ids": attachment_ids,
            "clarified_grid": _task_str(task.get(_FIELD_CLARIFIED_GRID)),
            "clarification_reply": _task_str(
                task.get(_FIELD_CLARIFICATION_REPLY, "")
            ),
            "user_id": user_id,  # B1：偏好读取租户键
            "child_task": "1" if _task_str(task.get(_FIELD_TASK_INDEX)) else "",
        }
        result = self._validator(str(task.get(_FIELD_DESC, "")), fields)
        if result.ok:
            return result  # B2：放行结论全字段交给 process_one 消费
        ref = result.evidence_ref or ""
        reason = result.reason_code.value if result.reason_code else ""
        if result.reason_code in _REJECT_CODES:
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

    def _plan_with_cost(
        self, session_id: str, user_id: str, run_id: str,
        facts: PlanningFacts, plan_llm: PlanLLM,
    ) -> FanoutResult | None:
        """P1：调规划器并落规划调用的成本账行；失败告警留证后返回 None（如实回落）。

        - 成功：cost_ledger 追加 generation_path="plan" 一行（run_id={parent}-plan，
          与 N=1 回落时 run() 的父 run_id 账行不撞唯一约束），token 取真实用量
          （GatewayPlanLLM.plan_tokens_used；mock 端口无该属性时按 0 如实落账）。
        - 异常：logger.warning + occurrence 留证（branch=plan-failed），返回 None
          由调用方回落单任务直路——回落是设计允许的 N=1 兜底，但必须留证。
        """
        from services.orchestrator.cost.ports import CostEntry
        from services.orchestrator.memory.repro import (
            ReproInputs,
            compute_repro_fingerprint,
        )
        from services.orchestrator.tasks.fanout import run_fanout_planning

        try:
            result = run_fanout_planning(facts, plan_llm)
        except Exception as exc:  # noqa: BLE001 - 规划失败如实回落 N=1（不静默、不假绿）
            logger.warning(
                "plan llm failed; honest fallback to single-task run(): "
                "session=%s run=%s err=%s", session_id, run_id, exc,
            )
            if self._occurrence_sink is not None:
                try:
                    self._occurrence_sink(session_id, run_id, "llm-only", "plan-failed")
                except Exception as sink_exc:  # noqa: BLE001 - 留证失败不影响回落主链
                    logger.warning("plan-failed occurrence sink error: %s", sink_exc)
            return None
        ledger = self._deps.cost_ledger
        if ledger is not None:
            from packages.contracts.enums import ModelTier

            ledger.append(CostEntry(
                run_id=f"{run_id}-plan",
                session_id=session_id,
                user_id=user_id,
                model_tier=ModelTier.STANDARD.value,
                tokens=int(getattr(plan_llm, "plan_tokens_used", 0) or 0),
                iterations=0,
                tool_calls=0,
                sandbox_minutes=0.0,
                repro_fingerprint=compute_repro_fingerprint(ReproInputs()),
                generation_path="plan",
                created_at=self._deps.clock.now(),
            ))
        return result

    def _plan_and_fanout(
        self, session_id: str, run_id: str, user_id: str, task: Task
    ) -> bool:
        """ADR-006 V1→规划→V2→fan-out；返回 True 表示已处理（调用方跳过 run()）。

        N=1 或单 widget 信号 → 走现有 run()（返回 False，零回归）；
        N>1 → 落 generation_task + 入队子任务；歧义/校验失败 → AWAITING_INPUT；
        规划调用失败 → logger.warning 留证后如实回落 N=1（返回 False，不静默）。
        生产无 plan_llm/task_store 时多任务请求 fail-fast（不静默降级规则规划）。
        """
        from services.orchestrator.tasks.fanout import needs_planning
        from services.orchestrator.tasks.planner import extract_facts

        description = _task_str(task.get(_FIELD_DESC))
        if not needs_planning(description):
            return False  # 单 widget 信号：走现有 run() 直路（§6.7 零回归）

        if self._plan_llm is None or self._task_store is None:
            raise RuntimeError(
                "multi-widget planning requires PlanLLM + GenerationTaskStore ports "
                "(production must inject real ports; no rule-based fallback)"
            )
        facts = extract_facts(
            session_id,
            run_id,
            description,
            attachments=(),  # 附件事实由 worker 的 enrichment/port 注入后可扩展
            confirmed_grid=None,
            budget_remaining=0.0,
            max_tasks=3,
            trace_id=run_id,
        )
        from packages.contracts.enums import GridSpec

        grid_raw = _task_str(task.get(_FIELD_GRID))
        if grid_raw:
            try:
                facts = extract_facts(
                    session_id, run_id, description,
                    confirmed_grid=GridSpec(grid_raw), trace_id=run_id,
                )
            except ValueError:
                pass
        result = self._plan_with_cost(session_id, user_id, run_id, facts, self._plan_llm)
        if result is None:
            # P1：规划调用失败不静默——logger.warning 留痕 + occurrence 留证后
            # 如实回落 N=1 直路（ADR-006 设计允许的兜底），绝不吞任务也不假绿。
            return False
        if result.errors or result.ambiguous_reason:
            reason = result.reason_code or ReasonCode.CLARIFICATION_REQUIRED.value
            # S5（review）：V2 硬拒绝码（幻觉附件 id / 注入 / 契约不符）与 V1 同口径
            # 走 fail（整份拒绝、不落 generation_task）；仅歧义/规格缺失挂起。
            hard_reject = {
                ReasonCode.CONTRACT_MISMATCH.value,
                ReasonCode.GUARD_INPUT_HIT.value,
                ReasonCode.BUDGET_EXHAUSTED.value,
            }
            if reason in hard_reject:
                self._sessions.fail(
                    session_id, reason, f"plan-v2/{session_id}/{run_id}"
                )
            else:
                self._sessions.mark_awaiting_input(session_id, user_id, reason, "")
            return True
        if len(result.tasks) == 1:
            return False  # N=1：沿用现有单任务链路，不启用角色层

        from uuid import uuid4

        from services.orchestrator.tasks.pg_stores import GenerationTaskData

        # B2（review）：每个子任务分配独立 run_id —— generation_task.run_id UNIQUE，
        # 共用父 run_id 会让第 2 个子任务撞约束；同时租约/checkpoint/cost_ledger
        # 都按 run_id 隔离，必须一任务一 run。
        child_runs: tuple[str, ...] = tuple(str(uuid4()) for _ in result.tasks)
        rows: tuple[GenerationTaskData, ...] = tuple(
            GenerationTaskData(
                id=t.task_id,
                session_id=session_id,
                parent_run_id=run_id,
                run_id=child_runs[i],
                original_description=description,
                description=t.description,
                task_index=t.task_index,
                task_total=t.task_total,
                state=TaskState.QUEUED.value,
                grid=t.grid.value if t.grid else None,
                attachment_ids=t.attachment_ids,
                plan_trace_ref=result.plan_trace_ref,
            )
            for i, t in enumerate(result.tasks)
        )
        self._task_store.create_many(rows)
        for t, child_run in zip(result.tasks, child_runs):
            self._queue.enqueue(
                {
                    _FIELD_SESSION: session_id,
                    _FIELD_USER: user_id,
                    _FIELD_RUN: child_run,
                    _FIELD_TASK_ID: t.task_id,
                    _FIELD_PARENT_RUN: run_id,
                    _FIELD_TASK_INDEX: str(t.task_index),
                    _FIELD_TASK_TOTAL: str(t.task_total),
                    _FIELD_DESC: t.description,
                    _FIELD_GRID: t.grid.value if t.grid else "",
                    _FIELD_ATTACHMENTS: list(t.attachment_ids),
                    _FIELD_PLANNING: "0",
                }
            )
        return True

    def _write_task_turn(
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
        branch_id = _task_str(task.get(_FIELD_BRANCH)) or "main"
        # 复审修复（BLOCKER）：fork 预置轮的 index 从 payload 复用；分支场景不再对 root
        # task 调 allocate_turn（否则污染 root last_turn_index，且与 fork 预置轮 index 不一致）。
        fork_index = _task_str(task.get(_FIELD_TURN_INDEX))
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

        parent_turn_id = _task_str(task.get(_FIELD_PARENT_TURN)) or None
        # 复审修复：单一事实源派生 id，与 pg_branch 预置轮同 key（不再内联两套规则）。
        turn_id_value = derive_turn_id(task_id, turn_index, branch_id)
        # ADR-012 B9/B13：事实摘要引用从任务载荷透传（分叉点快照），成本按 run_id 归因；
        # 载荷缺省（首轮）按本轮真实读取的快照编码（M6 修复：引用链不再恒空）。
        fact_ref = _task_str(task.get(_FIELD_FACT_REF)) or (
            encode_fact_ref(session_id, fact_index) if fact_index > 0 else None
        )
        cost_ref = run_id  # cost_ledger.run_id 唯一，按 run_id 归因到本轮（不虚构 evidence_ref 列）
        turn = TaskTurnData(
            task_id=task_id,
            turn_index=turn_index,
            parent_run_id=run_id,
            run_id=run_id,
            user_intent=_task_str(task.get(_FIELD_DESC)),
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

    def _fan_in_if_complete(
        self, session_id: str, user_id: str, parent_run_id: str
    ) -> bool:
        """ADR-006/007 Coordinator fan-in：全部子任务终态时幂等裁决会话终态。

        子任务不各自写会话终态（否则第 2 个 complete 撞 only-RUNNING 冲突）。
        这里查 generation_task 全量，未全终态返回 False；全终态调用确定性
        fan_in，单条会话级 done/error + 部分失败 notice，并回写一次会话状态。
        """
        store = self._task_store
        if store is None:
            return False
        rows = store.list_by_session(session_id)
        children = [r for r in rows if getattr(r, "parent_run_id", "") == parent_run_id]
        if not children:
            return False
        from services.orchestrator.tasks.coordinator import (
            TaskResult,
            emit_fan_in,
            fan_in,
        )
        from services.orchestrator.tasks.events import TypedEventEmitter

        results = tuple(
            TaskResult(
                task_id=str(getattr(r, "id", "")),
                state=TaskState(str(getattr(r, "state", "PENDING"))),
                result_ref=str(r.result_ref or ""),
                reason_code=str(r.reason_code or ""),
                task_index=int(getattr(r, "task_index", 0) or 0),
            )
            for r in children
        )
        verdict = fan_in(results, expected_total=len(children))
        if not verdict.terminal:
            return False
        # 幂等：只有 RUNNING 会话可写终态；重复 fan-in（重投）时 complete 抛
        # ConflictError，这里先读状态跳过，保证"唯一会话级 done"。
        row = self._sessions.get(session_id)
        if row.state not in (SessionState.RUNNING, SessionState.AWAITING_INPUT):
            return True
        if self._seq_allocator is None:
            raise RuntimeError(
                "Coordinator fan-in requires Redis seq allocator "
                "(queue must expose redis URL; no in-memory fallback)"
            )
        emitter = TypedEventEmitter(
            self._deps.event_bus,
            self._seq_allocator,
            session_id,
            parent_run_id,
        )
        emit_fan_in(emitter, verdict, session_id)
        if verdict.state == "COMPLETED":
            # 2026-11-27 场景矩阵 S11/S33 修复：子任务完成时 bundle_id 写在
            # current_bundle_ref（update_state），result_ref 列仅分支路径写——
            # 聚合读错列导致会话 bundle_ref 空串（违反 ADR-019 D4「DONE 必带
            # 真实产物」）。两列都取，非空优先；全空则不假绿，显式 FAILED。
            bundles = [
                b
                for b in (
                    str(
                        getattr(r, "current_bundle_ref", "")
                        or r.result_ref
                        or ""
                    )
                    for r in results
                    if r.state is TaskState.DONE
                )
                if b
            ]
            # sessions.complete 仅接受 RUNNING（§5.2）；AWAITING 会话（如子任务
            # 澄清挂起后用户尚未回答）不强行改写——子任务已全部终态，澄清重入
            # 的 write_back 负责收口，此处只留证避免重投时重复发事件。
            if row.state is SessionState.RUNNING:
                if bundles:
                    self._sessions.complete(session_id, bundles[0])
                else:
                    logger.warning(
                        "fan-in all DONE but no verified bundle; fail not fake-green: "
                        "session=%s parent=%s",
                        session_id, parent_run_id,
                    )
                    self._sessions.fail(
                        session_id,
                        _NO_BUNDLE_REASON,
                        f"coordinator/{session_id}/{parent_run_id}",
                    )
            else:
                logger.warning(
                    "fan-in all children terminal but session awaiting; "
                    "leave terminal write to clarification flow: session=%s parent=%s",
                    session_id, parent_run_id,
                )
        else:
            self._sessions.fail(
                session_id,
                verdict.reason_code or ReasonCode.RETRY_EXHAUSTED.value,
                f"coordinator/{session_id}/{parent_run_id}",
            )
        return True

    def _harness_reason(
        self, session_id: str, run_id: str, text: str, stage: ReasoningStage,
        *, task_id: str | None = None, branch_id: str | None = None,
    ) -> None:
        """ADR-008 L2：状态迁移的确定性解释（零 LLM）；无 sink 端口时省略。"""
        if self._reasoning_sink_factory is None:
            return
        sink = self._reasoning_sink_factory(session_id, run_id)
        sink.emit_harness(
            text, stage, task_id=task_id, branch_id=branch_id,
            session_id=session_id, run_id=run_id,
        )

    def process_one(self) -> int:
        """消费并处理一条任务；无任务返回 0。

        Returns:
            本次处理的任务数（0 或 1）。
        """
        tasks = self._queue.consume(batch=1)
        if not tasks:
            return 0
        task = tasks[0]
        session_id = _task_str(task.get(_FIELD_SESSION))
        run_id = _task_str(task.get(_FIELD_RUN))
        user_id = _task_str(task.get(_FIELD_USER))
        # P2 #36：per-request 上下文（user/session）set + finally reset。
        # run_forever 同线程复用、worker 线程池复用，裸 set 会跨任务串号。
        from services.orchestrator.request_context import (
            DEFAULT_GENERATION_PATH,
            clarification_payload_var,
            generation_path_var,
            session_id_var,
            user_id_var,
        )

        _tok_user = user_id_var.set(user_id)
        _tok_session = session_id_var.set(session_id)
        _tok_path = generation_path_var.set(DEFAULT_GENERATION_PATH)
        _tok_payload = clarification_payload_var.set("")
        # M17-M20 拷问修复（2026-11-26）：任务级全链路 trace——意图/护栏校验
        # （guard/routing 事件）与 run() 内 CALL_MODEL/TERMINAL span 共用同一
        # trace_id（run() 复用已设上下文），trace 平台才能聚合到意图阶段。
        from packages.agent_core.loop.run import run_trace_context

        _tok_trace = run_trace_context.set(
            (session_id, run_id, f"trace-{uuid4().hex[:12]}")
        )
        try:
            # 消费侧防御性校验（2026-11-27 S 矩阵 ERROR 根治）：残留/重投任务
            # 不得改写已终态或挂起中的会话——终态会话的任务（含子任务，fan-in
            # 已聚合）、AWAITING_INPUT 会话的非澄清重入普通任务一律 ACK 丢弃
            # （不 ACK 会被 XAUTOCLAIM 无限重投）。澄清重入（clarification_reply=1）、
            # 恢复（resume=1）与扇出子任务（带 task_index，ADR-006：子任务按
            # 自身语义执行，fan-in 在全部子任务终态后聚合）放行。
            session_row = self._sessions.get(session_id)
            is_child_task = _task_str(task.get(_FIELD_TASK_INDEX)) != ""
            if session_row.state in _TERMINAL_SESSION_STATES or (
                session_row.state is SessionState.AWAITING_INPUT
                and not is_child_task
                and not needs_clarification_answer(task)
            ):
                logger.warning(
                    "stale task dropped: session=%s state=%s run=%s desc=%.40s",
                    session_id, session_row.state.value, run_id,
                    _task_str(task.get(_FIELD_DESC)),
                )
                self._queue.ack(task)
                return 1
            # A1：校验链先过（ADR-006 V1 安全门禁：规划任务也先过，命中不进模型）。
            validation = self._check_guardrail(session_id, run_id, user_id, task)
            task_id_now = _task_str(task.get(_FIELD_TASK_ID)) or None
            branch_now = _task_str(task.get(_FIELD_BRANCH)) or None
            if validation is not None and not validation.ok:
                # ADR-008 L2：护栏拒绝/规格挂起的确定性解释（零 LLM）
                self._harness_reason(
                    session_id, run_id, "意图校验未通过，已按门禁处置",
                    ReasoningStage.INTENT, task_id=task_id_now, branch_id=branch_now,
                )
                # ACK 修复（2026-11-27）：try 内 return 会跳过 else 子句的 ack——
                # 任务残留 PEL 被 XAUTOCLAIM 重投后二次回写撞状态机
                # （"only RUNNING can await input" / "cannot fail terminal session"），
                # 须在此显式 ACK（下方 fanout 早退同理）。
                self._queue.ack(task)
                return 1  # 硬拒绝/挂起已回写，不进规划也不进模型
            self._harness_reason(
                session_id, run_id, "意图校验通过，开始执行",
                ReasoningStage.INTENT, task_id=task_id_now, branch_id=branch_now,
            )
            # ADR-006：planning 门。生产 HTTP 层（server.py）已按 needs_planning
            # 打标；P1（2026-11-27）：装配层/场景驱动入队不带该字段时，由
            # dispatcher 用同一确定性函数补判定——否则扇出链路在真实驱动下
            # 永不触发。子任务显式带 planning=0（fan-out 时写入），不会重判递归。
            planning_flag = _task_str(task.get(_FIELD_PLANNING))
            if planning_flag == "":
                from services.orchestrator.tasks.fanout import needs_planning

                planning_flag = (
                    "1" if needs_planning(_task_str(task.get(_FIELD_DESC))) else "0"
                )
            if planning_flag == "1" and self._plan_and_fanout(
                session_id, run_id, user_id, task
            ):
                self._queue.ack(task)  # 同上：try 内 return 跳过 else-ack，须显式 ACK
                return 1  # N>1 已扇出 / 歧义已挂起（父任务 ACK）

            if validation is None or validation.ok:
                # B2（v1.6）：把 M06 放行结论全字段传进 run()，不重复校验、不丢档位建议。
                # B3：从 SessionRow 读用户澄清回答，回注 State.clarification_answer
                # （M04 answer_clarification 已写 SessionRow，但 dispatcher 恢复时未传给 run）。
                clarification_answer: str | None = None
                # 复审修复（M04:383）：澄清重入只带 clarification_reply=1、不带 resume=1，
                # 原判定致 SessionRow.clarification_answer 读不到、纯文本澄清答案进不了 prompt。
                # 注意：绝不在 server payload 加 resume=1——那会跳过校验链放开门禁。
                if needs_clarification_answer(task):
                    session_row = self._sessions.get(session_id)
                    clarification_answer = session_row.clarification_answer
                # ADR-009/ADR-012：事实读取容错为空串（省略该段，不阻断任务）。
                # fork 任务带 fact_summary_ref → 读分叉点快照；否则读最新行。
                fact_index, fact_text = 0, ""
                fact_ref_raw = _task_str(task.get(_FIELD_FACT_REF))
                if fact_ref_raw:
                    from services.orchestrator.memory.fact_summary_store import (
                        decode_fact_ref,
                    )

                    decoded = decode_fact_ref(fact_ref_raw)
                    if decoded is not None and self._fact_summary_store is not None:
                        try:
                            fact_text = self._fact_summary_store.read_at(*decoded)
                            fact_index = decoded[1]
                        except Exception as exc:  # noqa: BLE001 - 事实读取失败只省略
                            logger.warning("fact snapshot read failed; omit segment: %s", exc)
                if not fact_text:
                    fact_index, fact_text = _read_fact_summary_with_index(
                        self._fact_summary_store, session_id
                    )
                run_input = Input(
                    text=_task_str(task.get(_FIELD_DESC)),
                    grid=_task_str(task.get(_FIELD_GRID)) or None,
                    capability_catalog=_l0_catalog(),  # ADR-003 / B1：L0 目录进上下文
                    model_tier=validation.model_tier if validation else None,
                    evidence_ref=validation.evidence_ref if validation else None,
                    widget_type=(
                        validation.widget_type.value if validation and validation.widget_type else None
                    ),
                    intent_normalized=(
                        validation.intent_normalized.value
                        if validation and validation.intent_normalized else None
                    ),
                    attachments=list(
                        validation.attachment_refs
                        if validation and validation.attachment_refs
                        else _task_attachments(task)
                    ),
                    clarification_answer=clarification_answer,
                    context_user_id=user_id,  # v1.6：记忆端口读取的租户键
                    fact_summary=fact_text,
                    # ADR-009/ADR-012 M6：fork 任务带分叉点快照引用 → 读历史行，
                    # 不读会话最新（从历史分支续跑的上下文回灌语义才成立）。
                )
                # v1.6：生产由 worker 注入真实记忆检索端口（B1/B6/B8），测试不注入则省略数据槽。
                if self._input_enricher is not None:
                    run_input = self._input_enricher(run_input)
                # ADR-006：子任务带 task_id → 更新 generation_task 为 RUNNING。
                task_id = _task_str(task.get(_FIELD_TASK_ID))
                if task_id and self._task_store is not None:
                    self._task_store.update_state(
                        task_id, TaskState.RUNNING.value, run_id=run_id
                    )
                # P1：意图识别信息准备通道优先（validation.ok 后一次分流，安全
                # 校验不重复）。命中 rejected/clarification → State 走同一后置
                # 义务链；prepared → interp_context 拼进 prompt 交主 LLM；
                # 纯 fallback / 开关 off / 通道异常 → (None, None) → 原 run() 链路。
                state, interp_context = self._try_deterministic(session_id, run_id, run_input)
                deterministic_hit = state is not None
                if state is None:
                    if interp_context is not None:
                        from services.deterministic.channel import render_interp_context

                        run_input = replace(
                            run_input,
                            interp_context=render_interp_context(interp_context),
                        )
                    # ADR-011：子任务直接走 run() 单 agent 内核（角色层已移除）。
                    state = run(
                        session_id, run_id, run_input, self._deps,
                        cost_sink=self._cost_sink,
                    )
                elif self._cost_sink is not None and state.terminal is not None:
                    # #37：命中确定性分支跳过 run()，但终态仍须落成本账（与
                    # run.py:419-420 一致：仅终态落账，clarification 挂起不落）。
                    # 只在命中分支调；llm_fallback 由 run() 内部落账，避免重复。
                    self._cost_sink(state)
                # ADR-008 L2：终态确定性解释（成功/失败结论，不含推理正文；
                # 确定性命中分支同样补发，保证前端推理通道可见）。
                terminal = state.terminal
                done_now = terminal is not None and terminal.kind is TerminalKind.DONE
                self._harness_reason(
                    session_id, run_id,
                    "本轮生成完成" if done_now else "本轮未通过校验，进入修正",
                    ReasoningStage.CODE if done_now else ReasoningStage.REPAIR,
                    task_id=task_id_now, branch_id=branch_now,
                )
                # ADR-009：迭代任务写 task_turn（每轮独立 run_id，旧版本不删）。
                target_task_id = _task_str(task.get(_FIELD_TARGET_TASK))
                if target_task_id and self._task_turn_store is not None:
                    self._write_task_turn(
                        target_task_id, session_id, run_id, task, state,
                        fact_index=fact_index,
                    )
                if task_id and self._task_store is not None:
                    terminal = state.terminal
                    done = terminal is not None and terminal.kind is TerminalKind.DONE
                    # #35：子任务澄清挂起（terminal=None + AWAITING_INPUT）必须落
                    # AWAITING_INPUT，不可落 FAILED——否则 fan_in 把挂起当终态，
                    # 误判整会话失败（is_terminal 不含 AWAITING_INPUT，fan_in 会
                    # 返回 terminal=False，等用户回答后重投）。
                    awaiting = (
                        terminal is None
                        and state.phase is SessionState.AWAITING_INPUT
                    )
                    if awaiting:
                        final = TaskState.AWAITING_INPUT.value
                    else:
                        final = TaskState.DONE.value if done else TaskState.FAILED.value
                    # ADR-021×ADR-006（2026-11-27 S11/S33）：子任务不走 _write_back
                    # （fan-in 接管会话终态），其 DONE 信封的 tsx 也必须物化——否则
                    # task 行无 bundle、fan-in 聚合必 NO_VERIFIED_BUNDLE。物化失败
                    # 或无 sink → 该子任务落 FAILED（ADR-019 D4：不假绿）。
                    child_bundle = (
                        terminal.bundle_ref if terminal is not None and done else None
                    )
                    child_no_bundle = False
                    if done and not child_bundle:
                        tsx = state.spec.tsx
                        if tsx and self._llm_artifact_sink is not None:
                            materialized = self._llm_artifact_sink(
                                session_id, state.run_id, user_id,
                                _task_str(task.get(_FIELD_DESC)) or state.spec.intent,
                                state.spec.grid, tsx, interp_context,
                            )
                            if materialized:
                                child_bundle, elapsed_ms = materialized
                                if elapsed_ms > 0 and self._deps.cost_ledger is not None:
                                    self._deps.cost_ledger.update_sandbox_minutes(
                                        state.run_id, elapsed_ms / 60_000.0
                                    )
                        if not child_bundle:
                            child_no_bundle = True
                            final = TaskState.FAILED.value
                    self._task_store.update_state(
                        task_id,
                        final,
                        result_ref=child_bundle or None,
                        reason_code=(
                            "NO_VERIFIED_BUNDLE"
                            if child_no_bundle
                            else (
                                terminal.reason_code
                                if terminal is not None and not done
                                else None
                            )
                        ),
                    )
                parent = _task_str(task.get(_FIELD_PARENT_RUN))
                if task_id and parent:
                    # B3（review）：子任务不各自写会话终态，交 Coordinator fan-in
                    # 在所有子任务终态后幂等裁决（唯一 done + 部分失败 notice）。
                    if terminal is None and state.phase is SessionState.AWAITING_INPUT:
                        # question 事件化（ADR-024 N1）：子任务澄清挂起此前不发
                        # 事件帧（S39 根源之一——前端看不到挂起中的反问）。
                        from services.orchestrator.request_context import (
                            clarification_payload_var,
                        )

                        payload = clarification_payload_var.get() or json.dumps({
                            "reason": state.spec.reason or "SPEC_MISSING",
                            "question": state.spec.question,
                            "choices": [],
                            "missing_slots": [],
                        }, ensure_ascii=False)
                        self._ask_user_emitter(session_id, state.run_id, json.loads(payload))
                    self._fan_in_if_complete(session_id, user_id, parent)
                else:
                    self._write_back(
                        session_id, user_id, state,
                        last_intent=_task_str(task.get(_FIELD_DESC)),
                        widget_type=(
                            validation.widget_type.value
                            if validation and validation.widget_type else "custom"
                        ),
                        interp_context=interp_context,
                    )
                    # #42：确定性命中跳过 run()（内部发 checkpoint/cost/done），
                    # 须补发终态/澄清事件，否则前端 SSE 收不到完成通知。仅非子任务
                    # 路径发（子任务由 fan_in 统一发会话级事件，避免重复）。
                    if deterministic_hit and self._terminal_event_emitter is not None:
                        self._terminal_event_emitter(state)
        except Exception:
            # review B2：失败不 ACK，留 PEL 由 xautoclaim 重投；超限写死信
            retries = int(_task_str(task.get(_FIELD_RETRIES, "0")) or "0")
            if retries >= _MAX_RETRY:
                self._queue.dead_letter(task)
            raise
        else:
            self._queue.ack(task)  # 仅成功后 ACK
        finally:
            # P2 #36 / P1 D2：四个 ContextVar 全部复位，防跨任务串号。
            clarification_payload_var.reset(_tok_payload)
            generation_path_var.reset(_tok_path)
            session_id_var.reset(_tok_session)
            run_trace_context.reset(_tok_trace)
            user_id_var.reset(_tok_user)
        return 1

    def run_forever(self, poll_s: float = 1.0) -> None:
        """worker 主循环：持续消费任务（阻塞读 + 短暂 sleep 让出）。

        Args:
            poll_s: 空轮询间隔秒（consume 自带 block，此处仅兜底）。
        """
        import time

        while True:
            try:
                processed = self.process_one()
            except Exception as exc:  # noqa: BLE001 - 单任务容错，主循环存活（复审 Major）
                print(f"[dispatcher] task failed (left in PEL): {exc}", flush=True)
                processed = 0
            if processed == 0:
                time.sleep(poll_s)
