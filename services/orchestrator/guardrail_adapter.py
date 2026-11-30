"""M06 校验链生产装配（A1，v1.8 接线）。

把 M04 dispatcher 的轻量 ``ValidatorFn(str, dict) -> ValidationResult`` 接到
M06 ``validate_chain`` 的完整入参上：装配层负责把任务字段里的附件 id 解析成
``AttachmentView``、把事件 payload 桥接到 Redis 事件总线，dispatcher 不感知
embedder/store 等重依赖（默认零依赖实现由 validate_chain 内部兜底）。

L2/L3/L4 真实模型端口（embedder/classifier/gateway）由 M20/M07 提供，属
「需真实模型」排除项：本装配显式不注入，走 validate_chain 的默认结构化兜底，
并在降级时经 ``on_fallback`` 告警（接 M11 属范围外，本模块仅日志）。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from enum import Enum
from time import monotonic
from typing import Final

import redis
from sqlalchemy.exc import SQLAlchemyError

from packages.agent_core.loop.run import run_trace_context
from packages.agent_core.types import AgentEvent
from packages.contracts.enums import GridSpec, ReasonCode
from packages.contracts.types import TaskFields
from services.control_plane.attachments.stores import AttachmentRow
from services.control_plane.sessions.history import (
    AgentEventHistory,
    AgentEventHistoryPort,
)
from services.guardrails.ports import Embedder, IntentClassifier, IntentGateway
from services.guardrails.types import AttachmentView, EventPayload, ValidationResult
from services.orchestrator.op_timing import slow_redis_op
from services.orchestrator.tasks.events import RedisSeqAllocator
from services.orchestrator.validate_chain import validate_chain

_KEY_CHECKPOINT: Final[str] = "checkpoint"
_DEFAULT_BUDGET_LEFT: Final[float] = float("inf")

logger = logging.getLogger(__name__)


def _attachment_view(row: AttachmentRow, extracted_text: str = "") -> AttachmentView:
    """把 M05 的 AttachmentRow 映射成 M06 视图（C1：role_confidence 正名）。

    Args:
        row: M05 产出的附件行（含 role / role_confidence / insight_ref）。
        extracted_text: 已提取文本（不可信数据，供 M06 不可信扫描；默认空）。

    Returns:
        M06 校验链可用的附件视图；role_confidence 取自 M05 正名字段，
        绝不取 insight_quality（双 confidence 隔离，C4）。
    """
    role = row.role.value if isinstance(row.role, Enum) else row.role
    return AttachmentView(
        attachment_id=row.id,
        role=str(role) if role is not None else None,
        role_confidence=float(row.role_confidence),
        insight_ref=row.insight_ref,
        extracted_text=extracted_text,
    )


def reresolve_role_with_message(
    view: AttachmentView, row: AttachmentRow, description: str
) -> AttachmentView:
    """低置信/未判定附件用本轮用户描述重新解析 role（2026-11-27 S01-S07 根因修复）。

    role 此前只在上传时判定（输入=上传 description），用户消息里的用途描述
    （"当底图/做数据源/取第 2 秒画面"）从未参与——低置信附件被 semantic
    step4 硬拒 INPUT_INVALID。对齐图 10「用户描述驱动 role」口径：消息描述
    解析命中且置信不降即覆盖；仍不达标交由 semantic step4 按既定语义拒。
    """
    from services.control_plane.attachments.role_resolver import resolve_role
    from services.guardrails.constants import ROLE_CLARIFY_THRESHOLD

    if view.role is not None and view.role_confidence >= ROLE_CLARIFY_THRESHOLD:
        return view
    kind = row.kind.value if isinstance(row.kind, Enum) else str(row.kind)
    decision = resolve_role(description, kind)
    if decision.role is not None and decision.role_confidence >= view.role_confidence:
        return AttachmentView(
            attachment_id=view.attachment_id,
            role=decision.role,
            role_confidence=decision.role_confidence,
            insight_ref=view.insight_ref,
            extracted_text=view.extracted_text,
        )
    return view


def _make_event_sink(
    client: redis.Redis,
    session_id: str,
    allocator: RedisSeqAllocator,
    history: AgentEventHistoryPort | None = None,
) -> Callable[[EventPayload], None]:
    """构造事件桥接：把 M06 EventPayload 写入 M04 事件流（XADD + 历史双写）。

    session_id 由装配闭包按当前校验任务的会话绑定——M06 的 EventPayload 本身
    不含 session_id（判定逻辑与归属解耦），若从 payload 取会落到空 key 丢事件。
    seq 经共享 ``RedisSeqAllocator``（``wp:eventseq:{session_id}`` 域，0-based）
    分配——与主链 TypedEventEmitter / Coordinator fan-in 同域，杜绝旧独立前缀
    ``wp:guardrail:eventseq:``（1-based）与主链同流撞号的问题（前端按 seq 去重
    会静默丢弃 guard 事件、SSE Last-Event-ID 续传丢/重）；
    kind 直接透传（guard/routing/plan/notice/error 均属 AgentEventKind；skill 事件已删除）。

    M17-M20 拷问修复（2026-11-26，"链路追踪必须覆盖意图识别"）：
    - run() 内执行的校验经 ``run_trace_context`` 取 (session, run, trace)——
      guard/routing 事件挂上真实 trace_id，否则 trace 平台聚合不到意图阶段；
    - 经 ``history`` 端口双写 agent_event_history（与 RedisEventBus.emit 同语义，
      on_conflict 幂等）——否则历史分页/trace 聚合永远看不到 guard/routing。

    Args:
        client: 复用的 Redis 客户端（m3：build_validator 外层建一次，避免每任务新建连接池）。
        session_id: 当前校验任务的会话标识（事件归属）。
        allocator: 共享 seq 分配器（build_validator 构造一次，与主链同域）。
        history: 历史双写端口（生产 PgEventHistoryStore；None 为未启用形态）。

    Returns:
        接收 EventPayload 的 sink 闭包。
    """

    def sink(payload: EventPayload) -> None:
        """把一条 M06 payload 转换为 AgentEvent 写入事件流 + 历史表。"""
        seq = allocator.next(session_id)
        # run() 内执行时归属真实 trace（意图/护栏阶段进全链路 trace）；run 外留空
        ctx = run_trace_context.get()
        if ctx is not None:
            ctx_session, ctx_run, ctx_trace = ctx
            if ctx_session == session_id:
                eff_run, eff_trace = ctx_run, ctx_trace
            else:  # contextvar 跨任务残留（并发 executor 复用线程）→ 不误挂
                eff_run, eff_trace = "", ""
        else:
            eff_run, eff_trace = "", ""
        event = AgentEvent(
            seq=seq,
            session_id=session_id,
            run_id=eff_run,
            ts=datetime.now(UTC).isoformat(),
            kind=payload.kind,
            phase="",
            payload=payload.payload,
            trace_id=eff_trace,
        )
        if history is not None:
            history.append(
                AgentEventHistory(
                    seq=event.seq,
                    session_id=event.session_id,
                    run_id=event.run_id,
                    kind=event.kind,
                    phase=event.phase,
                    payload=event.payload,
                    trace_id=event.trace_id,
                    created_at=event.ts,
                )
            )
        key = f"{_KEY_CHECKPOINT}:events:{session_id}"
        with slow_redis_op("guardrail.emit", session_id=session_id, kind=payload.kind):
            client.xadd(
                key,
                {
                    "data": json.dumps(
                        {
                            "seq": event.seq,
                            "kind": event.kind,
                            "payload": event.payload,
                        },
                        default=str,
                    )
                },
            )

    return sink


def build_validator(
    attachment_get: Callable[[str], AttachmentRow | None],
    redis_url: str,
    dsn: str,
    embedder: Embedder | None = None,
    classifier: IntentClassifier | None = None,
    gateway: IntentGateway | None = None,
    preferred_grids_get: Callable[[str], list[str]] | None = None,
    history: AgentEventHistoryPort | None = None,
    role_patch_port: Callable[[str, str, str, str], object] | None = None,
) -> Callable[[str, TaskFields], ValidationResult]:
    """装配生产校验链入口，供 Dispatcher 注入（A1）。

    Args:
        attachment_get: 按 id 取附件行的回调（生产为 AttachmentStore.get）。
        redis_url: Redis 连接串（事件桥接用）。
        dsn: PG 连接串（A3）；注入五处生产留证（guard_hit + 三张日志表 +
            输入快照审计，复用 M04 AuditEvent 表），进程重启可复算。
            guard_hit PG 不可用时保守拒绝放行（M06 §2.3）。
        embedder: L2 端口（M20 提供；None 走默认零依赖实现）。
        classifier: L3 端口（M20/M07 提供；None 走默认兜底）。
        gateway: L4 端口（M07 提供；None 走默认结构化兜底）。
        preferred_grids_get: M07 偏好读取回调（B1）：按 user_id 返回高置信
            ``preferred_grids``；None 时不注入偏好（部署形态，无内存降级）。
        role_patch_port: 消息描述重解析命中后的 role 纠偏端口（A8/A9）：
            ``(user_id, session_id, attachment_id, role)``。附件上传时 role
            歧义不产洞察（B2 定稿），若用户消息里说清了用途（如「当底图」），
            须回写 role 并重跑处理器补产 insight——否则附件信息永远进不了
            生成上下文（S01-S09 全灭根因，2026-11-27）。None 时不纠偏。

    Returns:
        符合 ValidatorFn 签名的闭包：``(description, fields) -> ValidationResult``。
    """
    # m3（v1.8）：Redis 客户端建一次，所有校验任务复用（长驻 worker 避免每任务
    # 新建连接池导致 FD 堆积）。
    redis_client = redis.from_url(redis_url)
    # 统一 seq 域（Bug2 修复）：护栏事件与主链共用 RedisSeqAllocator（wp:eventseq:），
    # 构造一次复用（惰性连接，与 redis_client 同纪律）。
    seq_allocator = RedisSeqAllocator(redis_url)
    # A3（v1.8）：生产留证统一由 PG 注入，源码不再保留内存兜底。
    # 能力请求审计走 capability_audit_adapter（loop 内），不在此链。
    from services.guardrails.audit_pg import PgGuardrailAuditStore
    from services.guardrails.guard_hit_pg import PgGuardHitStore
    from services.guardrails.pg_stores import PgIntentRouteLogStore

    route_log = PgIntentRouteLogStore(dsn)
    hit_store = PgGuardHitStore(dsn)
    audit_store = PgGuardrailAuditStore(dsn)

    def validator(description: str, fields: TaskFields) -> ValidationResult:
        """把 dispatcher 的扁平字段映射成 validate_chain 入参并执行校验。"""
        session_id = str(fields.get("session_id", ""))
        run_id = str(fields.get("run_id", ""))
        # 事件 sink 按当前会话绑定（M06 payload 不含 session_id，避免落到空 key）。
        event_sink = _make_event_sink(redis_client, session_id, seq_allocator, history)
        # grid 保持原始字符串交给 validate_chain 强制转换：它内部对非法枚举返回
        # INPUT_INVALID 确定性拒绝；装配层若先行 GridSpec() 抛 ValueError 会绕过该
        # 守卫，导致 dispatcher 走 except 不 ACK 无限重试（ conduct 铁律：确定性失败
        # 须返回结论而非异常）。clarified_grid 同理。
        grid_raw = fields.get("grid")
        grid = str(grid_raw) if grid_raw else None
        # clarified_grid 直接进 validate_semantic→resolve_grid，后者要求 GridSpec
        # 枚举且非法值抛 ValueError；装配层在此转换，非法值降级 None（让 M06 从
        # 描述重新解析），避免异常击穿「校验链恒返回 ValidationResult」契约。
        clarified_raw = fields.get("clarified_grid")
        clarified_grid: GridSpec | None = None
        if clarified_raw:
            try:
                clarified_grid = GridSpec(str(clarified_raw))
            except ValueError:
                clarified_grid = None

        attachments: list[AttachmentView] = []
        raw_att_ids = fields.get("attachment_ids")
        att_ids = (
            raw_att_ids
            if isinstance(raw_att_ids, (list, tuple))
            else ([raw_att_ids] if raw_att_ids else [])
        )
        for att_id in att_ids:
            row = attachment_get(str(att_id))
            if row is not None:
                view = reresolve_role_with_message(
                    _attachment_view(row), row, description
                )
                # role 纠偏回写（S01-S09 根因修复）：上传时 role 歧义 → 无洞察；
                # 消息描述解析出明确 role 且行上没有 insight 时，补跑处理器
                # 产洞察，否则附件洞察槽永远为空、模型看不到附件（复现证据：
                # S06 模型反问「请上传一张图片」）。纠偏失败不阻断放行——
                # validation 语义不受影响，洞察缺失由下游诚实降级。
                if (
                    role_patch_port is not None
                    and view.role is not None
                    and not row.insight_ref
                ):
                    try:
                        role_patch_port(
                            str(fields.get("user_id", "")),
                            session_id,
                            str(row.id),
                            str(view.role),
                        )
                    except Exception as exc:  # noqa: BLE001 - 纠偏是补数据，非门禁
                        logger.warning(
                            "attachment role patch failed (%s): %s", row.id, exc
                        )
                attachments.append(view)

        # L1 意图分类：check_input 的 intent 白名单只放行 WIDGET_GENERATION；
        # validate_chain step0 已用 is_out_of_scope 短路越界，能走到此处即放行方向。
        # 传空串会被 check_input 误判为越界（INTENT_OUT_OF_SCOPE），必须给实际分类。
        from services.guardrails.intent_cascade import _l1_rule_intent
        from services.guardrails.types import IntentCategory

        # routing 留证 latency 实测（2026-11-29 收口，原写死 0）：本次 0-LLM
        # 意图归一的真实耗时，随 validate_chain 进 routing 事件与 route_log。
        _t0 = monotonic()
        l1_intent = _l1_rule_intent(description) or IntentCategory.WIDGET_GENERATION
        intent_latency_ms = int((monotonic() - _t0) * 1000)
        # R2（复审）：澄清重入标记透传——grid_confirmed 由此决定，不依赖 grid 解析成功。
        clarification_reply = str(fields.get("clarification_reply", "")) == "1"
        # ADR-006：扇出子任务标记透传（子任务描述是规划片段，跳过充分性复检）。
        child_task = str(fields.get("child_task", "")) == "1"

        # B1（v1.6）：从 M07 偏好 Store 读高置信 preferred_grids 注入校验链，
        # 使 D-12「记忆读了就用」在生产生效。回调未注入则不传（无内存降级）。
        # 读取失败按"无偏好"降级仅丢建议，不影响放行（偏好是建议非门禁）。
        preferred_grids: list[str] | None = None
        if preferred_grids_get is not None:
            try:
                grids = preferred_grids_get(str(fields.get("user_id", "")))
                preferred_grids = grids or None
            except Exception:  # noqa: BLE001 - 偏好只读建议，失败不阻断护栏主链
                logger.warning("preferred_grids lookup failed; continue without preference")
                preferred_grids = None

        try:
            return validate_chain(
                session_id=session_id,
                run_id=run_id,
                description=description,
                grid=grid,
                attachments=attachments,
                intent=l1_intent.value,
                intent_latency_ms=intent_latency_ms,
                budget_left=_DEFAULT_BUDGET_LEFT,  # M11 未接：宽裕默认，不误拒
                clarified_grid=clarified_grid,
                clarification_reply=clarification_reply,
                child_task=child_task,
                preferred_grids=preferred_grids,
                event_sink=event_sink,
                on_fallback=lambda reason: logger.warning(
                    "guardrail fallback: %s", reason
                ),
                hit_store=hit_store,
                audit_store=audit_store,
                embedder=embedder,
                classifier=classifier,
                gateway=gateway,
                route_log=route_log,
            )
        except SQLAlchemyError:
            # M06 §2.3 + runbook §2：任一留证表写入失败 → 保守拒绝放行，
            # 绝不降级内存（无证据放行）。所有留证表统一走 SQLAlchemy ORM。
            # m2/R2-1（v1.8）：evidence_ref 用项目 canonical 快照哈希生成，
            # 与 validate_chain 同口径（M11 verify_snapshot 可回放）。
            from services.guardrails.audit import (
                build_snapshot,
                evidence_ref,
                snapshot_hash,
            )

            canonical_ref = evidence_ref(
                session_id, run_id, snapshot_hash(build_snapshot(description, grid, attachments))
            )
            return ValidationResult(
                ok=False,
                reason_code=ReasonCode.GUARD_INPUT_HIT,
                trace_id=f"{session_id}:{run_id}",
                evidence_ref=canonical_ref,
            )

    return validator
