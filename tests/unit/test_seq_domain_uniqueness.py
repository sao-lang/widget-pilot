"""统一 seq 域单一性回归（2026-11-27 根治 seq 双域冲突）。

根因回归锁定：run.py 旧实现对 cost/done 事件用本地 ``+1`` 预占 seq，而
allocator 每 iteration 只 INCR 一次——与其它 emit 端（护栏桥接/扇出/reasoning/
跨进程重投）的 INCR 撞号。真实 E2E 实测 cost=5 撞 guard=5、reasoning=18 撞
cost=18、guard=19 撞 done=19，PG 历史 ``ON CONFLICT DO NOTHING`` 静默吞掉
撞号事件致 agent_event_history 缺 kind。

本测试用生产等价最小装配（RedisSeqAllocator + 带 history 的 RedisEventBus，
fake 仅限测试替身）模拟 dispatcher 全流程：
- 预校验事件（validator 形态，allocator 独立实例——生产 guardrail_adapter
  也各自构造，同 Redis key 即同域）；
- run() 内核多 iteration（checkpoint/cost/done）；
- 模型调用期间外部 emit（模拟护栏桥接/重投进程在 run 执行中发事件——
  旧实现必然撞号的窗口）；
- 终态 reasoning（TypedEventEmitter 形态）。

断言：流中 seq 无撞号、无断裂；历史表全量收到（无 ON CONFLICT 吞事件）。
"""
from __future__ import annotations

import itertools
import json
from typing import cast

import pytest

from packages.agent_core.injection import Deps, ModelGateway
from packages.agent_core.loop.run import run
from packages.agent_core.types import ModelOutput, Usage
from packages.contracts.enums import ModelTier
from services.control_plane.sessions.history import AgentEventHistory
from services.orchestrator.adapters import RedisEventBus, make_event_decoder
from services.orchestrator.tasks.events import (
    SEQ_KEY_PREFIX,
    RedisSeqAllocator,
    TypedEventEmitter,
)

_SESSION = "s-seq-domain"
_RUN = "run-seq-domain"


class SharedFakeRedis:
    """最小 Redis 计数器替身：incr/get/setnx；多实例共享同一实例=同一 Redis。"""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}

    def get(self, key: str) -> bytes | None:
        value = self.strings.get(key)
        return value.encode() if value is not None else None

    def setnx(self, key: str, value: int) -> bool:
        if key in self.strings:
            return False
        self.strings[key] = str(int(value))
        return True

    def incr(self, key: str) -> int:
        current = int(self.strings.get(key, "0")) + 1
        self.strings[key] = str(current)
        return current


class RecordingStreamClient:
    """StreamWriter 替身：记录 xadd 帧供 seq 断言（含 xrange 供回读）。"""

    def __init__(self) -> None:
        self.frames: list[tuple[str, dict[str, str]]] = []

    def xadd(self, key: str, fields: dict[str, str]) -> str:
        self.frames.append((key, dict(fields)))
        return f"{len(self.frames)}-0"

    def xtrim(self, key: str, maxlen: int, approximate: bool) -> int:
        return 0

    def xrevrange(self, key: str, count: int) -> list[tuple[str, dict[str, str]]]:
        return []

    def xrange(self, key: str) -> list[tuple[str, dict[str, str]]]:
        return []

    def scan_iter(self, match: str) -> list[str]:
        return []


class HistorySpy:
    """AgentEventHistoryPort 替身：记录全部双写行（历史全量断言）。"""

    def __init__(self) -> None:
        self.rows: list[AgentEventHistory] = []

    def append(self, row: AgentEventHistory) -> None:
        self.rows.append(row)

    def query(
        self,
        session_id: str,
        before_seq: int | None,
        limit: int,
        kind: str | None = None,
    ) -> list[AgentEventHistory]:
        rows = [r for r in self.rows if r.session_id == session_id]
        if before_seq is not None:
            rows = [r for r in rows if r.seq < before_seq]
        if kind is not None:
            rows = [r for r in rows if r.kind == kind]
        rows.sort(key=lambda r: r.seq, reverse=True)
        return rows[:limit]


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
def seq_env() -> tuple:
    """生产等价最小装配：共享 Redis 计数器 + 带 history 的 bus。"""
    shared = SharedFakeRedis()
    history = HistorySpy()
    client = RecordingStreamClient()
    bus = RedisEventBus(
        "redis://unused", 500, make_event_decoder(),
        history=history,
        client=client,  # type: ignore[arg-type]
    )
    return shared, history, bus, client


def _make_allocator(shared: SharedFakeRedis) -> RedisSeqAllocator:
    """构造注入 fake 计数器的 allocator（测试钩子，替换惰性真实客户端）。"""
    allocator = RedisSeqAllocator("redis://unused")
    _client_attr = "_client"
    setattr(allocator, _client_attr, shared)
    return allocator


def test_seq_domain_single_counter_no_collision(seq_env) -> None:
    """同会话全部事件 seq 单一域：无撞号、无断裂、历史全量双写。"""
    shared, history, bus, client = seq_env
    # 两个独立 allocator 实例（生产 guardrail_adapter / worker 各自构造），
    # 共享同一 Redis 计数器 → 同域。
    allocator_run = _make_allocator(shared)
    allocator_ext = _make_allocator(shared)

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

    # 从 xadd 帧提取流中全部 seq（与 E2E 观察口径一致）
    stream_seqs: list[int] = []
    stream_kinds: list[str] = []
    for _key, fields in client.frames:
        data = json.loads(fields["data"])
        stream_seqs.append(int(data["seq"]))
        stream_kinds.append(str(data["kind"]))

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
    shared, _history, _bus, _client = seq_env
    a1 = _make_allocator(shared)
    a2 = _make_allocator(shared)
    assert a1.next(_SESSION) == 0
    assert a2.next(_SESSION) == 1  # 不同实例同 key：同一计数器
    assert a1.next(_SESSION) == 2
    assert a2.next(_SESSION) == 3
    assert shared.strings[SEQ_KEY_PREFIX + _SESSION] == "4"


def test_run_tail_events_each_allocate_from_allocator(seq_env) -> None:
    """run() 尾部 checkpoint/cost/done 每条事件独立 INCR（旧实现本地 +1 的回归）。"""
    shared, _history, bus, client = seq_env
    allocator = _make_allocator(shared)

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
    seqs = [json.loads(f["data"])["seq"] for _k, f in client.frames]
    # 3 个 super-step（2×CALL_MODEL + 1×DONE）× (checkpoint+cost) + done = 7 条；
    # 计数器值 == 已分配事件数（每条事件独立 INCR，无本地预占）
    assert seqs == [0, 1, 2, 3, 4, 5, 6]
    assert shared.strings[SEQ_KEY_PREFIX + _SESSION] == "7"


def test_typed_emitter_reasoning_no_collision_after_run(seq_env) -> None:
    """run() 终态后 TypedEventEmitter（reasoning 形态）续接同域不撞号。

    旧实现：run 尾部 done 本地预占（计数器未推进），emitter INCR 与 done 撞号
    （E2E 实测 reasoning=18 撞 cost=18）。
    """
    shared, history, bus, client = seq_env
    allocator = _make_allocator(shared)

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
    seqs = [json.loads(f["data"])["seq"] for _k, f in client.frames]
    assert all(b > a for a, b in itertools.pairwise(seqs)), f"reasoning 撞号: {seqs}"
    assert seqs[-1] == len(seqs) - 1  # 连续无断裂
    assert len([r for r in history.rows if r.session_id == _SESSION]) == len(seqs)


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
