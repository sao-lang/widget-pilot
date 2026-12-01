"""M04 生产依赖装配（B1a：把 M03 内核接到真实 PG/Redis）。

M03 run() 通过 Deps 注入全部基础设施；本模块提供生产实现：
- RedisObjectStore：checkpoint state 大对象的通用存储（put/get + sha256 校验）；
  checkpoint 只存引用，字节落 Redis（复用已就绪的 Redis 依赖，不新增设施）。
- ProdCheckpointStore：包装 PgCheckpointStore，补齐 M03 save_checkpoint/chain_valid
  依赖的 objects/states/rows 便利属性，元数据行仍落 PG（rev/hash 链/租约）。
- RealClock：生产时钟（单测用 FakeClock）。
- build_deps：一次性装配完整 Deps；真实 ModelGateway 从 env 构造，缺 key
  明确 fail-fast，不静默降级为 fake（conductor 铁律 8）。
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast

if TYPE_CHECKING:
    from packages.agent_core.model.providers.registry import NoticeSink
    from services.orchestrator.cost.ports import CostLedgerPort

import redis
from sqlalchemy import select

from packages.agent_core.errors import CoreError
from packages.agent_core.injection import Deps, EventBus, SeqAllocator
from packages.agent_core.model import provider as model_provider
from packages.agent_core.types import (
    CheckpointNode,
    Message,
    ModelOutput,
    State,
)

# JsonObject 由 packages.contracts.types 统一 re-export（与 agent_core 同一类型），此处单一来源。
from packages.contracts.types import JsonObject
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import Checkpoint
from services.orchestrator.adapters import (
    PgCheckpointStore,
    PgLeaseProvider,
    RedisEventBus,
    RedisIdempotencyStore,
    make_event_decoder,
)

_ENV_MODEL_ENDPOINT: Final[str] = "MODEL_ENDPOINT"
_ENV_MODEL_KEY: Final[str] = "MODEL_API_KEY"
_ENV_MODEL_NAME: Final[str] = "MODEL_NAME"
_ENV_MODEL_PROVIDERS: Final[str] = "WIDGETPILOT_MODEL_PROVIDERS"
_ENV_REDIS_URL: Final[str] = "REDIS_URL"
_ENV_SSE_WINDOW: Final[str] = "SSE_WINDOW_N"
_HASH_PREFIX: Final[str] = "#sha256:"
_KEY_PREFIX: Final[str] = "checkpoint:object:"  # purity-exempt: checkpoint key 格式字面量，非类型注解
_DEFAULT_SSE_WINDOW: Final[int] = 500


class RedisObjectStore:
    """通用对象存储（Redis 承载字节），实现 M03 ObjectStore Protocol。"""

    def __init__(self, redis_url: str) -> None:
        """注入 Redis URL；客户端惰性创建（连接复用）。

        Args:
            redis_url: Redis 连接串。
        """
        self._redis_url = redis_url
        self._client: redis.Redis | None = None

    def _conn(self) -> redis.Redis:
        """惰性创建同步 Redis 客户端。"""
        if self._client is None:
            self._client = redis.from_url(self._redis_url)
        return self._client

    def put(self, key: str, data: bytes) -> str:
        """写字节并返回带 sha256 的引用；同 key 覆盖（幂等，便于恢复重放）。

        Args:
            key: 逻辑对象键（如 checkpoint/run/0.json）。
            data: 原始字节。

        Returns:
            形如 checkpoint:object:<key>#sha256:<hex> 的引用（purity-exempt: key 格式说明非类型注解）。
        """
        digest = hashlib.sha256(data).hexdigest()
        ref = f"{_KEY_PREFIX}{key}{_HASH_PREFIX}{digest}"
        self._conn().set(f"{_KEY_PREFIX}{key}", data)
        return ref

    def get(self, ref: str) -> bytes:
        """按 ref 取字节并校验 sha256；不匹配或缺键抛 CoreError（fail-closed）。

        Args:
            ref: put 返回的带 hash 引用。

        Returns:
            校验通过的原始字节。

        Raises:
            CoreError: 引用无 hash 段、缺键、或内容与 hash 不符。
        """
        logical, sep, tagged = ref.partition(_HASH_PREFIX)
        if not sep or not tagged:
            raise CoreError.business(
                "CONTRACT_MISMATCH", "object ref missing hash", ref
            )
        data = self._conn().get(logical)
        if data is None:
            raise CoreError.business("CONTRACT_MISMATCH", "object missing", ref)
        # redis 的类型桩把 get() 标成 bytes | str；本存储契约只接受原始字节，
        # 显式收窄以 fail-closed（误开 decode_responses 时不能把 str 当 bytes 用）。
        if not isinstance(data, bytes):
            raise CoreError.business("CONTRACT_MISMATCH", "object not bytes", ref)
        if hashlib.sha256(data).hexdigest() != tagged:
            raise CoreError.business("CONTRACT_MISMATCH", "object hash mismatch", ref)
        return data


class ProdCheckpointStore:
    """生产 checkpoint 存储：PG 存元数据行 + Redis 存 state 字节。

    同时满足 M03 CheckpointStore Protocol（save/load/latest_rev/hashes）与
    save_checkpoint/chain_valid 需要的便利属性（objects/states/rows）。
    """

    def __init__(self, dsn: str, objects: RedisObjectStore) -> None:
        """注入 PG DSN 与对象存储。

        Args:
            dsn: PostgreSQL 连接串。
            objects: checkpoint state 字节存储（同时作为 load 的 object_get 源；
                object_get 走 decode_state_bytes——delta 行透明重放出全量字节，
                load/chain_valid 契约不变）。
        """
        from packages.agent_core.state.checkpoint import decode_state_bytes

        self._pg = PgCheckpointStore(
            dsn, object_get=lambda ref: decode_state_bytes(objects, ref)
        )
        self._objects: RedisObjectStore = objects
        self.states: dict[str, State] = {}
        """run_id → 最近一次 save/load 的 State（内存便利，跨实例不依赖）。"""
        self._factory = make_session_factory(dsn)

    @property
    def objects(self) -> RedisObjectStore:
        """暴露对象存储给 save_checkpoint（写 state_ref）与 chain_valid（回读校验）。"""
        return self._objects

    def rows_for(self, run_id: str) -> list[JsonObject]:
        """按 run_id 过滤的行视图（§3.2：单 run WHERE，不再全库加载）。

        Returns:
            [{rev, node, state_ref, prev_hash}, ...]（按 rev 升序；值均为 JSON 标量）。
        """
        with session_scope(self._factory) as session:
            rows = session.scalars(
                select(Checkpoint)
                .where(Checkpoint.run_id == run_id)
                .order_by(Checkpoint.rev)
            ).all()
        return [
            {
                "rev": int(row.rev),
                "node": row.node,
                "state_ref": str(row.state_ref),
                "prev_hash": str(row.prev_hash),
            }
            for row in rows
        ]

    def save(
        self,
        run_id: str,
        rev: int,
        node: CheckpointNode,
        state_ref: str,
        prev_hash: str,
    ) -> None:
        """委托 PG 存一行 checkpoint（主键 (run_id, rev) 唯一，I1）。"""
        self._pg.save(run_id, rev, node, state_ref, prev_hash)

    def load(self, run_id: str) -> State | None:
        """从 PG 取最新 state_ref → 对象存储回读 → 反序列化为 State。"""
        state = self._pg.load(run_id)
        if state is not None:
            self.states[run_id] = state
        return state

    def latest_rev(self, run_id: str) -> int:
        """PG 内该 run 的最大 rev；无记录返回 -1。"""
        return self._pg.latest_rev(run_id)

    def hashes(self, run_id: str) -> list[str]:
        """按 rev 升序返回 prev_hash 列（供 save_checkpoint 续链）。"""
        return self._pg.hashes(run_id)


class RealClock:
    """生产时钟：返回当前 UTC 时间（单测用 FakeClock 冻结）。"""

    def now(self) -> datetime:
        """返回当前 UTC 时间。"""
        return datetime.now(UTC)


class _EnvModelGateway:
    """生产模型网关（单 provider 兼容入口）：把 M03 provider.complete 包装成
    ModelGateway Protocol。

    M20（2026-11-26）起 `WIDGETPILOT_MODEL_PROVIDERS` 指向 model_providers.yaml
    时走分档 ProviderRegistryGateway（resolve(tier) → fallback 链）；本类保留为
    env 三件套（MODEL_ENDPOINT/MODEL_API_KEY/MODEL_NAME）的**单 provider 等价
    展开**兼容入口——三档共用同一端点，内部语义与 yaml 单 provider 配置一致，
    非第二条 adapter 轨道。真实 LLM 调用只在 env 配齐时发出；无配置由
    build_deps fail-fast，绝不静默降级（conductor 铁律 8）。
    """

    def __init__(self, endpoint: str, api_key: str, model: str) -> None:
        """注入 chat-completions 端点、密钥与模型名。

        Args:
            endpoint: 兼容 chat-completions 的 HTTP 端点。
            api_key: 供应商密钥（仅内存持有，不落日志）。
            model: 模型名/档位标识。
        """
        self._endpoint = endpoint
        self._api_key = api_key
        self._model = model

    def complete(
        self,
        messages: list[Message],
        tier: str,
        stream: bool,
        tools: list[JsonObject] | None = None,
    ) -> ModelOutput:
        """调用真实模型端点；签名与 ModelGateway Protocol 逐字对齐。

        Args:
            messages: 对话消息列表。
            tier: 模型档位（契约字符串）。
            stream: 是否流式（透传 provider）。
            tools: 原生 function calling 工具表（ADR-030，透传 provider）。

        Returns:
            归一化后的 ModelOutput（usage 跨供应商对齐）。
            B3（contract f76a7264-breakpoint-fixes）：回填 provider/latency_ms——
            分档 RegistryGateway 已回填，本兼容入口此前漏改导致 CALL_MODEL span
            的 provider=""、latency_ms=0（可观测收口半截）。
        """
        import time as _time
        from dataclasses import replace as _dc_replace

        started = _time.monotonic()
        out = model_provider.complete(
            messages,
            tier=tier,
            stream=stream,
            endpoint=self._endpoint,
            api_key=self._api_key,
            model=self._model,
            tools=tools,
        )
        latency_ms = int((_time.monotonic() - started) * 1000)
        return _dc_replace(out, provider=self._model, latency_ms=latency_ms)


def build_checkpoint_store(dsn: str, redis_url: str) -> ProdCheckpointStore:
    """构造生产 checkpoint 存储（PG 元数据 + Redis state 字节）。

    Args:
        dsn: PostgreSQL 连接串。
        redis_url: Redis 连接串（state 字节与事件流共用）。

    Returns:
        满足 M03 全部约定的生产 checkpoint 存储。
    """
    return ProdCheckpointStore(dsn, RedisObjectStore(redis_url))


def make_provider_fallback_notice_sink(
    bus: EventBus,
    seq_allocator: SeqAllocator,
) -> NoticeSink:
    """降级 notice 事件通道生产绑定（2026-11-29 缺口收口，原 deps.py 登记）。

    会话上下文来自 ``request_context.session_id_var``（dispatcher.process_one
    入口 set、finally reset——网关在 run() 内被调用，与任务同线程同上下文树）。
    无会话上下文（启动期探测/链外调用）时只依赖网关自身日志，不发事件。

    notice 发射 fail-open：发射失败只记日志，绝不影响降级决策与任务主流程
    （与 worker._emit_breaker_notice 同口径）。

    Args:
        bus: 生产事件总线（PG history 双写 + Redis Stream，build_deps 已装配）。
        seq_allocator: 统一 seq 域分配器（与 run 内核同一实例，防 seq 分叉）。

    Returns:
        registry.NoticeSink 形态的回调 ``(message, code, from_provider, to_provider)``。
    """
    import logging

    logger = logging.getLogger(__name__)

    def sink(message: str, code: str, from_provider: str, to_provider: str) -> None:
        from services.orchestrator.request_context import session_id_var

        session_id = session_id_var.get()
        if not session_id:
            logger.warning(
                "provider fallback (no session context, log only): %s -> %s (%s)",
                from_provider, to_provider, code,
            )
            return
        try:
            from services.orchestrator.tasks.events import TypedEventEmitter

            TypedEventEmitter(bus, seq_allocator, session_id, "").emit(
                "notice",
                {
                    "notice": code,
                    "message": message,
                    "from_provider": from_provider,
                    "to_provider": to_provider,
                },
            )
        except Exception as exc:  # noqa: BLE001 - notice 失败不影响降级决策
            logger.warning(
                "provider fallback notice emit failed: session=%s err=%s",
                session_id, exc,
            )

    return sink


def build_deps(
    dsn: str,
    redis_url: str,
    owner: str = "orchestrator-1",
    cost_ledger: CostLedgerPort | None = None,
) -> Deps:
    """装配一次 run() 所需的全部生产依赖。

    Args:
        dsn: PostgreSQL 连接串。
        redis_url: Redis 连接串。
        owner: 持锁 worker 标识（多实例各不同，避免抢同一租约）。
        cost_ledger: 成本账本端口（B7）；None 时不注入（worker 稍后接线真实 PG）。

    Returns:
        完整 Deps：真实 checkpoint/lease/幂等/事件/模型/时钟全部就位。

    Raises:
        RuntimeError: 模型网关配置未配齐（禁止静默降级为 fake）。
    """
    window = int(os.getenv(_ENV_SSE_WINDOW, str(_DEFAULT_SSE_WINDOW)))
    # 复审修复（ADR-008 BLOCKER）：worker 的 event bus 原未注入 history，
    # 致 reasoning/业务事件永不落 PG、GET /events/history 永远空。与 control-plane
    # main.py:70-73 同一装配形态：注入真 PG store，emit 先写 PG 再 xadd（fail-closed）。
    from services.control_plane.sessions.pg_history import PgEventHistoryStore

    history_store = PgEventHistoryStore(dsn)
    bus = RedisEventBus(
        redis_url, window, make_event_decoder(), history=history_store
    )
    checkpoint_store = build_checkpoint_store(dsn, redis_url)
    # 统一 seq 域（2026-11-27）+ 水位自愈（ADR-031）：run 内核与护栏桥接/扇出
    # 共用同一 Redis 计数器；计数器丢失时从 PG 历史恢复水位，seq 不回退。
    from services.orchestrator.tasks.events import (
        HistorySeqWatermark,
    )
    from services.orchestrator.tasks.events import (
        RedisSeqAllocator as _Alloc,
    )

    seq_allocator = _Alloc(redis_url, watermark=HistorySeqWatermark(history_store))
    # M20 分档网关（2026-11-26）：优先 model_providers.yaml（resolve(tier) →
    # fallback 链）；未配置回落 env 三件套单 provider 兼容入口；两者皆无 fail-fast。
    # notice_sink 生产绑定（2026-11-29 缺口收口）：降级 notice 经会话事件通道
    # 下发（session_id 从 request_context 读；无会话上下文只记日志，fail-open）。
    providers_path = os.getenv(_ENV_MODEL_PROVIDERS, "")
    if providers_path:
        from packages.agent_core.model.providers.registry import build_registry_gateway

        gateway = build_registry_gateway(
            providers_path,
            notice_sink=make_provider_fallback_notice_sink(bus, seq_allocator),
        )
    else:
        endpoint = os.getenv(_ENV_MODEL_ENDPOINT, "")
        api_key = os.getenv(_ENV_MODEL_KEY, "")
        model = os.getenv(_ENV_MODEL_NAME, "")
        if not (endpoint and api_key and model):
            raise RuntimeError(
                f"模型网关未配置：需 {_ENV_MODEL_PROVIDERS}（分档 yaml）或 "
                f"{_ENV_MODEL_ENDPOINT}/{_ENV_MODEL_KEY}/{_ENV_MODEL_NAME}；"
                "拒绝静默降级为 fake（生产必须真实调用 LLM）"
            )
        gateway = _EnvModelGateway(endpoint, api_key, model)
    # B1（contract f76a7264-breakpoint-fixes）：此处不再全量包 CachedModelGateway。
    # ADR-025 口径"只包规划端口（plan/意图级联）"——缓存视图由 worker._cached_model()
    # 单层提供（WIDGETPILOT_PLAN_CACHE=off 门控在该处生效）；此前 deps 无条件
    # 全量包装 = 双层冗余 + 门控失效 + 生成主循环靠 stream=True 侥幸旁路。
    # ADR-003 / Q2 + ADR-014：composition root 单次注册全部能力（首批 + 14 个
    # 媒体工具）并冻结；视觉理解复用同一 ModelGateway（Q9）。已冻结时跳过。
    from packages.agent_core.tools.registry import is_frozen
    from services.control_plane.attachments.s3_store import S3ObjectStore
    from services.orchestrator.capabilities import (
        make_s3_blob_reader,
        register_capabilities,
    )

    if not is_frozen():
        # 附件能力用 S3 原文读取（带 sha256 校验），派生件写独立 derived/ 前缀。
        attachment_store = S3ObjectStore()
        # P2 #36：会话查询能力生产注入。user_id 不在此绑定（进程级单例），
        # 由 handler 从请求 ContextVar 读取后传入端口；无 user 上下文时 fail-closed。
        from services.control_plane.attachments.pg_stores import PgAttachmentStore
        from services.control_plane.bundles.pg_store import PgBundleStore
        from services.orchestrator.session_query import BundleSessionQuery

        session_query = BundleSessionQuery(
            bundles=PgBundleStore(dsn),
            attachments=PgAttachmentStore(dsn),
        )
        register_capabilities(
            blob_reader=make_s3_blob_reader(attachment_store),
            derived_writer=attachment_store,
            session_query=session_query,
        )
    # ADR-024 §4.2-B 生成中取消：run() 每 super-step 边界查取消标记
    import redis as _redis

    from services.control_plane.traces.span_sink import PgSpanTracer
    from services.orchestrator.cancel import CancelStore, is_cancelled
    from services.orchestrator.capability_audit_adapter import ProductionCapabilityAudit
    from services.orchestrator.capability_guard_adapter import ProductionCapabilityGuard

    _cancel_client = _redis.from_url(redis_url)

    def _cancel_check(run_id: str) -> bool:
        return is_cancelled(cast(CancelStore, _cancel_client), run_id)

    return Deps(
        tracer=PgSpanTracer(dsn),  # M18：真实 span 采集（run_trace_context 打归属）
        model=gateway,
        checkpoint_store=checkpoint_store,
        idempotency_store=RedisIdempotencyStore(redis_url),
        event_bus=bus,
        clock=RealClock(),
        lease_provider=PgLeaseProvider(dsn),
        owner=owner,
        capability_guard=ProductionCapabilityGuard(),  # ADR-003 / B2：全五项闸门
        object_store=RedisObjectStore(redis_url),  # ADR-003 / B5：能力结果落 ref
        capability_audit=ProductionCapabilityAudit(dsn),  # ADR-003 未完成项3：能力请求留证
        cost_ledger=cost_ledger,
        seq_allocator=seq_allocator,  # B7：成本账本端口（worker 注入真实 PG 实现）
        cancel_check=_cancel_check,  # §4.2-B：生成中取消检查端口
    )
