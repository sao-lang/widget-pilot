"""统一 seq 域单一性 + ADR-031 key 生命周期回归（2026-11-27 根治 seq 双域冲突）。

根因回归锁定：run.py 旧实现对 cost/done 事件用本地 ``+1`` 预占 seq，而
allocator 每 iteration 只 INCR 一次——与其它 emit 端（护栏桥接/扇出/reasoning/
跨进程重投）的 INCR 撞号。真实 E2E 实测 cost=5 撞 guard=5、reasoning=18 撞
cost=18、guard=19 撞 done=19，PG 历史 ``ON CONFLICT DO NOTHING`` 静默吞掉
撞号事件致 agent_event_history 缺 kind。

本测试用生产等价最小装配（RedisSeqAllocator + 带 history 的 RedisEventBus，
fake 仅在 tests/support）模拟 dispatcher 全流程：
- 预校验事件（validator 形态，allocator 独立实例——生产 guardrail_adapter
  也各自构造，同 Redis key 即同域）；
- run() 内核多 iteration（checkpoint/cost/done）；
- 模型调用期间外部 emit（模拟护栏桥接/重投进程在 run 执行中发事件）；
- 终态 reasoning（TypedEventEmitter 形态）。

ADR-031 追加：计数器 TTL 过期/显式删除后从 PG 历史水位自愈不回退；并发取号
不撞号；Stream XTRIM/EXPIRE 生效；SSE Last-Event-ID 续传与去重语义不变。
"""
from __future__ import annotations

import itertools
import json
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import pytest

from packages.agent_core.injection import Deps, ModelGateway
from packages.agent_core.loop.run import run
from packages.agent_core.types import ModelOutput, Usage
from packages.contracts.enums import ModelTier
from services.control_plane.sessions.history import AgentEventHistory
from services.control_plane.sessions.sse import RedisEventSource
from services.orchestrator.adapters import RedisEventBus, make_event_decoder
from services.orchestrator.tasks.events import (
    DEFAULT_EVENT_KEY_TTL_SECONDS,
    SEQ_KEY_PREFIX,
    HistorySeqWatermark,
    RedisSeqAllocator,
    TypedEventEmitter,
    stream_key_for,
)
from tests.support.adr008 import FakeEventHistory
from tests.support.redis_events import FixedWatermark, SeqRedisFake

_SESSION = "s-seq-domain"
_RUN = "run-seq-domain"


class ConcurrentEmitModel:
    """模拟真实链路：complete() 执行期间另一 emit 端经同一域发事件。

    生产对应形态：模型流式调用期间护栏桥接/reasoning/重投进程各自经
    RedisSeqAllocator INCR 并经同一 bus emit——旧 run.py 本地 +1 预占的
    cost/done seq 与这些 INCR 撞号。
    """

    def __init__(
        self,
        allocator: RedisSeqAllocator,
        bus: RedisEventBus,
        per_call: int,
    ) -> None:
        self._allocator = allocator
        self._bus = bus
        self._per_call = per_call
        self.call_count = 0

    def complete(
        self, messages: list, tier: str = "standard", stream: bool = True
    ) -> ModelOutput:
        from datetime import UTC, datetime

        from packages.agent_core.types import AgentEvent

        # 模型调用窗口内，外部 emit 端各占一个 INCR（同域不撞号的前提）
        for i in range(self._per_call):
            seq = self._allocator.next(_SESSION)
            self._bus.emit(
                AgentEvent(
                    seq=seq,
                    session_id=_SESSION,
                    run_id=_RUN,
                    ts=datetime.now(UTC).isoformat(),
                    kind="guard",
                    phase="",
                    payload={"stage": "INPUT", "passed": True, "n": i},
                    trace_id="",
                )
            )
        self.call_count += 1
        signal = "DONE" if self.call_count >= 2 else "CALL_MODEL"
        content = json.dumps(
            {"signal": signal, "bundle_ref": "bundle-1"} if signal == "DONE"
            else {"signal": signal}
        )
        return ModelOutput(
            content=content,
            usage=Usage(input_tokens=10, output_tokens=5),
            tier=ModelTier.STANDARD,
        )


@pytest.fixture
def seq_env() -> tuple[SeqRedisFake, FakeEventHistory, RedisEventBus]:
    """生产等价最小装配：共享 Redis 计数器/Stream + 带 history 的 bus。"""
    shared = SeqRedisFake()
    history = FakeEventHistory()
    bus = RedisEventBus(
        "redis://unused", 500, make_event_decoder(),
        history=history,
        client=shared,  # type: ignore[arg-type]
    )
    return shared, history, bus


def _make_allocator(
    shared: SeqRedisFake,
    history: FakeEventHistory | None = None,
    ttl: int = DEFAULT_EVENT_KEY_TTL_SECONDS,
) -> RedisSeqAllocator:
    """构造注入共享 Redis 替身的 allocator（水位端口用 PG history 适配器）。"""
    allocator = RedisSeqAllocator(
        "redis://unused",
        watermark=HistorySeqWatermark(history) if history is not None else None,
        ttl_seconds=ttl,
    )
    allocator._client = shared
    return allocator


def _stream_frames(shared: SeqRedisFake, session_id: str) -> list[dict[str, object]]:
    """按流序解析 Stream data（与 E2E 观察口径一致）。"""
    return [
        cast(dict[str, object], json.loads(fields["data"]))
        for _sid, fields in shared.xrange(stream_key_for(session_id))
    ]


def test_seq_domain_single_counter_no_collision(seq_env) -> None:
    """同会话全部事件 seq 单一域：无撞号、无断裂、历史全量双写。"""
    shared, history, bus = seq_env
    # 两个独立 allocator 实例（生产 guardrail_adapter / worker 各自构造），
    # 共享同一 Redis 计数器 → 同域。
    allocator_run = _make_allocator(shared, history)
    allocator_ext = _make_allocator(shared, history)

    deps = Deps(
        # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个测试替身。
        model=cast(ModelGateway, ConcurrentEmitModel(allocator_ext, bus, per_call=3)),
        checkpoint_store=_checkpoint_store(),
        idempotency_store=_idem_store(),
        event_bus=bus,
        clock=_clock(),
        tracer=_tracer(),
        lease_provider=None,
        seq_allocator=allocator_run,
    )
    state = run(_SESSION, _RUN, "做一个日历", deps)
    assert state.terminal is not None and state.terminal.kind.value == "DONE"

    frames = _stream_frames(shared, _SESSION)
    stream_seqs = [int(frame["seq"]) for frame in frames]
    stream_kinds = [str(frame["kind"]) for frame in frames]

    # 1) 无撞号（seq 全局唯一）；2) 无断裂（从 0 起连续）。
    # 注意：xadd 物理顺序允许非单调——checkpoint 的 seq 在迭代开头预占（供
    # span 对齐，M18 align 依赖 span.seq 与事件 seq 同域），而外部 emit 端
    # （护栏桥接/重投）在模型调用窗口内 INCR+xadd，物理上先于 checkpoint
    # 发送；seq 是权威排序键（SSE 续传/前端按 seq 排序），物理顺序不是契约。
    assert len(stream_seqs) == len(set(stream_seqs)), f"seq 撞号: {stream_seqs}"
    assert sorted(stream_seqs) == list(range(len(stream_seqs))), (
        f"seq 断裂: {sorted(stream_seqs)}"
    )
    # 3) 关键 kind 齐全（内核 checkpoint/cost/done + 外部 guard + 各 emit 端）
    for kind in ("checkpoint", "cost", "done", "guard"):
        assert kind in stream_kinds, f"缺 kind={kind}: {stream_kinds}"

    # 4) 历史表全量收到（旧实现撞号事件被 ON CONFLICT DO NOTHING 吞掉）
    history_seqs = sorted(r.seq for r in history.rows if r.session_id == _SESSION)
    assert history_seqs == sorted(stream_seqs), (
        f"历史缺事件: 流={sorted(stream_seqs)} 历史={history_seqs}"
    )


def test_seq_allocator_counter_is_shared_per_session(seq_env) -> None:
    """wp:eventseq:{session} 是唯一计数器：跨 allocator 实例连续分配。"""
    shared, history, _bus = seq_env
    a1 = _make_allocator(shared, history)
    a2 = _make_allocator(shared, history)
    assert a1.next(_SESSION) == 0
    assert a2.next(_SESSION) == 1  # 不同实例同 key：同一计数器
    assert a1.next(_SESSION) == 2
    assert a2.next(_SESSION) == 3
    assert shared.strings[SEQ_KEY_PREFIX + _SESSION] == "4"


def test_run_tail_events_each_allocate_from_allocator(seq_env) -> None:
    """run() 尾部 checkpoint/cost/done 每条事件独立 INCR（旧实现本地 +1 的回归）。"""
    shared, history, bus = seq_env
    allocator = _make_allocator(shared, history)

    deps = Deps(
        # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个测试替身。
        model=cast(ModelGateway, ConcurrentEmitModel(allocator, bus, per_call=0)),
        checkpoint_store=_checkpoint_store(),
        idempotency_store=_idem_store(),
        event_bus=bus,
        clock=_clock(),
        tracer=_tracer(),
        lease_provider=None,
        seq_allocator=allocator,
    )
    run(_SESSION, _RUN, "做一个日历", deps)
    seqs = [int(frame["seq"]) for frame in _stream_frames(shared, _SESSION)]
    # 3 个 super-step（2×CALL_MODEL + 1×DONE）× (checkpoint+cost) + done = 7 条；
    # 计数器值 == 已分配事件数（每条事件独立 INCR，无本地预占）
    assert seqs == [0, 1, 2, 3, 4, 5, 6]
    assert shared.strings[SEQ_KEY_PREFIX + _SESSION] == "7"


def test_typed_emitter_reasoning_no_collision_after_run(seq_env) -> None:
    """run() 终态后 TypedEventEmitter（reasoning 形态）续接同域不撞号。

    旧实现：run 尾部 done 本地预占（计数器未推进），emitter INCR 与 done 撞号
    （E2E 实测 reasoning=18 撞 cost=18）。
    """
    shared, history, bus = seq_env
    allocator = _make_allocator(shared, history)

    deps = Deps(
        # cast 仅静态满足 ModelGateway 端口，运行时仍是同一个测试替身。
        model=cast(ModelGateway, ConcurrentEmitModel(allocator, bus, per_call=0)),
        checkpoint_store=_checkpoint_store(),
        idempotency_store=_idem_store(),
        event_bus=bus,
        clock=_clock(),
        tracer=_tracer(),
        lease_provider=None,
        seq_allocator=allocator,
    )
    run(_SESSION, _RUN, "做一个日历", deps)
    emitter = TypedEventEmitter(bus, allocator, _SESSION, _RUN)
    emitter.emit("reasoning", {"segment_id": "x"})
    seqs = [int(frame["seq"]) for frame in _stream_frames(shared, _SESSION)]
    assert all(b > a for a, b in itertools.pairwise(seqs)), f"reasoning 撞号: {seqs}"
    assert seqs[-1] == len(seqs) - 1  # 连续无断裂
    assert len([r for r in history.rows if r.session_id == _SESSION]) == len(seqs)


# ---- ADR-031：key 生命周期治理回归 ----


def test_counter_ttl_expiry_reseeds_from_pg_watermark(seq_env) -> None:
    """计数器 TTL 过期后从 PG 历史水位恢复，下一条 seq 严格大于历史最大。"""
    shared, history, bus = seq_env
    allocator = _make_allocator(shared, history)
    emitter = TypedEventEmitter(bus, allocator, _SESSION, _RUN)
    for i in range(4):
        emitter.emit("notice", {"n": i})

    counter_key = SEQ_KEY_PREFIX + _SESSION
    assert shared.strings[counter_key] == "4"
    shared.expire_key(counter_key)  # 模拟 TTL 到期
    recovered = allocator.next(_SESSION)
    assert recovered == 4
    assert shared.strings[counter_key] == "5"  # 抬高到 W+2 后已推进一次

    # 用恢复出的 seq 发一帧（保持流与计数器一致）
    from datetime import UTC, datetime

    from packages.agent_core.types import AgentEvent

    bus.emit(
        AgentEvent(
            seq=recovered, session_id=_SESSION, run_id=_RUN,
            ts=datetime.now(UTC).isoformat(), kind="notice", phase="RUNNING",
            payload={"n": "after-expiry"}, trace_id="",
        )
    )
    seqs = [int(frame["seq"]) for frame in _stream_frames(shared, _SESSION)]
    assert seqs == [0, 1, 2, 3, 4], f"seq 回退/撞号: {seqs}"
    assert len(seqs) == len(set(seqs))


def test_counter_delete_then_reseed_no_regression(seq_env) -> None:
    """显式删除计数器（运维 purge）后重新 seed 也不回退。"""
    shared, history, bus = seq_env
    allocator = _make_allocator(shared, history)
    emitter = TypedEventEmitter(bus, allocator, _SESSION, _RUN)
    emitter.emit("notice", {"n": 0})
    emitter.emit("notice", {"n": 1})

    allocator.purge(_SESSION)
    assert shared.get(SEQ_KEY_PREFIX + _SESSION) is None
    assert allocator.next(_SESSION) == 2
    assert shared.strings[SEQ_KEY_PREFIX + _SESSION] == "3"


def test_concurrent_next_no_collision(seq_env) -> None:
    """多进程/线程并发取号不撞号（Lua INCR + 条件 SET 原子）。"""
    shared, history, _bus = seq_env
    allocator = _make_allocator(shared, history)
    # 先制造水位，再让并发在「计数器存在」与「缺失后恢复」两条路径都跑到
    allocator.next(_SESSION)
    shared.expire_key(SEQ_KEY_PREFIX + _SESSION)

    with ThreadPoolExecutor(max_workers=8) as pool:
        seqs = list(pool.map(lambda _: allocator.next(_SESSION), range(80)))

    assert len(seqs) == len(set(seqs)), f"并发撞号: {sorted(seqs)}"
    assert sorted(seqs) == list(range(80)), f"并发 seq 断裂: {sorted(seqs)}"
    assert shared.strings[SEQ_KEY_PREFIX + _SESSION] == "80"


def test_missing_watermark_fails_fast_on_counter_loss(seq_env) -> None:
    """遗留风险1：无水位端口时计数器缺失必须 fail-fast，不静默从 0 重数。"""
    shared, _history, _bus = seq_env
    allocator = RedisSeqAllocator("redis://unused", ttl_seconds=60)
    allocator._client = shared  # type: ignore[assignment] - 测试注入共享替身

    with pytest.raises(RuntimeError, match="水位端口未注入"):
        allocator.next(_SESSION)


def test_explicit_fresh_watermark_starts_at_zero(seq_env) -> None:
    """有水位端口时 W=-1（全新会话）从 seq=0 起，不误判为回退。"""
    shared, _history, _bus = seq_env
    allocator = RedisSeqAllocator(
        "redis://unused", watermark=FixedWatermark(-1), ttl_seconds=60
    )
    allocator._client = shared  # type: ignore[assignment] - 测试注入共享替身

    assert allocator.next(_SESSION) == 0
    assert allocator.next(_SESSION) == 1


def test_emit_refreshes_counter_and_stream_ttl(seq_env) -> None:
    """每次 emit 都刷新计数器与 Stream 的 TTL（ADR-031 自动回收）。"""
    shared, history, _bus = seq_env
    allocator = _make_allocator(shared, history, ttl=1234)
    bus = RedisEventBus(
        "redis://unused", 500, make_event_decoder(),
        history=history, client=shared, ttl_seconds=1234,  # type: ignore[arg-type]
    )
    TypedEventEmitter(bus, allocator, _SESSION, _RUN).emit("notice", {"n": 0})

    assert shared.ttl(SEQ_KEY_PREFIX + _SESSION) == 1234
    assert shared.ttl(stream_key_for(_SESSION)) == 1234
    assert shared.xtrim_calls == [(stream_key_for(_SESSION), 500, True)]


def test_sse_resume_after_counter_recovery_keeps_seq_semantics(seq_env) -> None:
    """计数器恢复后 SSE 仍按 Last-Event-ID 续传/去重，不重发不漏发。"""
    shared, history, bus = seq_env
    allocator = _make_allocator(shared, history)
    emitter = TypedEventEmitter(bus, allocator, _SESSION, _RUN)
    for i in range(3):
        emitter.emit("notice", {"n": i})

    shared.expire_key(SEQ_KEY_PREFIX + _SESSION)
    emitter.emit("notice", {"n": 3})  # 水位恢复后 seq=3

    source = RedisEventSource(bus.window, 500)
    resumed = source.since(2, _SESSION)
    assert [int(e["seq"]) for e in resumed] == [3]
    # since 用严格 `seq > last_event_id`，-1 才是「从首帧开始」的回放游标。
    full = source.since(-1, _SESSION)
    assert [int(e["seq"]) for e in full] == [0, 1, 2, 3]


def test_sse_falls_back_to_pg_history_when_stream_expired(seq_env) -> None:
    """遗留风险3：Stream key TTL 过期后 SSE 续传改从 PG 历史回放，不静默断档。"""
    _shared, history, bus = seq_env
    for i in range(4):
        history.append(
            AgentEventHistory(
                seq=i, session_id=_SESSION, run_id=_RUN, kind="notice",
                phase="RUNNING", payload={"n": i}, trace_id="",
                created_at="2026-12-01T00:00:00+00:00",
            )
        )
    assert bus.window(_SESSION, 500) == []  # Stream 已过期（空窗口）

    source = RedisEventSource(bus.window, 500, history=history)
    assert [int(e["seq"]) for e in source.since(2, _SESSION)] == [3]
    assert [int(e["seq"]) for e in source.since(-1, _SESSION)] == [0, 1, 2, 3]
    assert source.since(3, _SESSION) == []

    # 历史超过回放上限时补 history_gap 帧（与窗口 gap 协议同语义）
    capped = RedisEventSource(lambda _sid, _n: [], 2, history=history)
    frames = capped.since(-1, _SESSION)
    assert frames[0]["kind"] == "history_gap"
    assert [int(e["seq"]) for e in frames[1:]] == [2, 3]


# ---- 最小 deps 组件（复用 conftest / 内核内存替身） ----


def _checkpoint_store():
    from tests.conftest import FakeObjectStore, InMemoryCheckpointStore

    return InMemoryCheckpointStore(FakeObjectStore())


def _idem_store():
    from tests.conftest import InMemoryIdempotencyStore

    return InMemoryIdempotencyStore()


def _clock():
    from tests.conftest import FakeClock

    return FakeClock()


def _tracer():
    from packages.agent_core.injection import NoOpTracer

    return NoOpTracer()
