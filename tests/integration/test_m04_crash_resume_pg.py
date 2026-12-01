"""worker 崩溃恢复语义集成测试（ADR-006 有界重投 / M03 checkpoint 续跑）。

纯确定性验证（FakeModel 脚本化，**不花钱**）：模型第一次调用成功产出
REPAIR 回边（落 checkpoint rev 1）、第二次调用抛 retryable infra 错误 →
CoreError 原样上抛（run.py 契约：retryable 不吞）、任务不 ACK 留 PEL；
此时 checkpoint rev 已落（第一 super-step 尾部 _persist）→ 模拟有界重投
（resume=1 重入）→ 从 checkpoint 恢复续跑（iteration>0）→ DONE 终态。

对齐 tests/integration/test_m04_dispatcher.py 契约口径
（test_dispatch_failure_does_not_ack：PEL 留存即「不静默丢」）。
前置：podman wp-m09-pg / wp-m09-redis 已起（docs/runbook/local-full-stack.md），
本机无容器时整文件 skip。
"""

from __future__ import annotations

from typing import cast

import pytest
import redis

from packages.agent_core.injection import ModelGateway
from packages.agent_core.types import ModelOutput, Usage
from services.control_plane.accounts.pg_stores import PgUserStore
from services.control_plane.accounts.stores import UserRow
from services.control_plane.audit.pg_ledger import PgAuditLedger
from services.control_plane.sessions.pg_history import PgEventHistoryStore
from services.control_plane.sessions.pg_stores import PgSessionStore
from services.control_plane.sessions.service import SessionService
from services.orchestrator.deps import build_checkpoint_store
from services.orchestrator.dispatcher import Dispatcher, RedisTaskQueue
from services.orchestrator.tasks.events import HistorySeqWatermark, RedisSeqAllocator
from tests.support import pass_through_validator
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"
REDIS_URL = "redis://127.0.0.1:6379/0"
QUEUE_KEY = "orchestrator:tasks:test-crash-resume"


def _infra_available() -> bool:
    if not pg_available(PG_DSN):
        return False
    try:
        redis.from_url(REDIS_URL, socket_connect_timeout=2).ping()
    except Exception:  # noqa: BLE001 - 连通性探测吞掉任意连接错误以决定 skip
        return False
    return True


pytestmark = pytest.mark.skipif(
    not _infra_available(),
    reason="PG/Redis 未就绪（需 podman wp-m09-pg / wp-m09-redis）",
)


@pytest.fixture(autouse=True)
def clean_infra() -> None:
    """每例前清空会话/checkpoint 表与任务队列（集成测试隔离）。"""
    with pg_connection(PG_DSN) as conn:
        pg_execute(conn, "TRUNCATE TABLE users, sessions, checkpoint, audit_event CASCADE")
    client = redis.from_url(REDIS_URL)
    client.delete(QUEUE_KEY)


class TestCrashResume:
    """worker 崩溃 → 不 ACK → checkpoint 已落 → resume=1 续跑成功。"""

    def test_coreerror_no_ack_then_checkpoint_resume(self) -> None:
        from packages.agent_core.errors import CoreError
        from packages.agent_core.injection import Deps
        from services.orchestrator.adapters import PgLeaseProvider
        from tests.conftest import (
            FakeClock,
            FakeModel,
            InMemoryEventBus,
            InMemoryIdempotencyStore,
        )

        svc = SessionService(PgSessionStore(PG_DSN), audit=PgAuditLedger(PG_DSN))
        PgUserStore(PG_DSN).insert(
            UserRow(id="u1", email="crash@x.com", password_hash="x")
        )
        sid = svc.create("u1", "崩溃恢复", "4x4").id
        row = svc.submit_message(sid, "u1", "做一个日历", [])
        run_id = row.run_id
        assert run_id is not None, "submit_message 未分配 run_id"

        queue = RedisTaskQueue(REDIS_URL, QUEUE_KEY, consumer="crash-consumer")
        queue.enqueue(
            {
                "session_id": sid,
                "user_id": "u1",
                "run_id": run_id,
                "trace_id": "trace-integ",
                "description": "做一个日历",
                "grid": "4x4",
            }
        )
        model = FakeModel()
        model.set_script(
            [
                # 第 1 调：REPAIR 回边（非终态 → super-step 尾部 _persist 落 checkpoint rev 1）
                ModelOutput(
                    content='{"signal":"REPAIR","reason":"COMPILE_FAILED"}',
                    usage=Usage(1, 1),
                ),
                # 第 2 调：retryable infra 错误 → run() 原样上抛、dispatcher 不 ACK
                CoreError.infra("MODEL_ERROR", "simulated crash"),
                # 第 3 调（重投后）：DONE 信封（bundle_ref 由 verifier=None 直接过）
                ModelOutput(
                    content='{"signal":"DONE","bundle_ref":"bundle-crash-resume","reason":"OK"}',
                    usage=Usage(1, 1),
                ),
            ]
        )
        deps = Deps(
            model=cast(ModelGateway, model),  # cast 仅静态满足端口，运行时替身不变
            checkpoint_store=build_checkpoint_store(PG_DSN, REDIS_URL),
            idempotency_store=InMemoryIdempotencyStore(),
            event_bus=InMemoryEventBus(),
            clock=FakeClock(),
            lease_provider=PgLeaseProvider(PG_DSN),
            owner="crash-worker",
        seq_allocator=RedisSeqAllocator(
            REDIS_URL,
            watermark=HistorySeqWatermark(PgEventHistoryStore(PG_DSN)),
        ),
        )
        dispatcher = Dispatcher(
            queue=queue,
            deps=deps,
            sessions=svc,
            validator=pass_through_validator,
        )

        # 崩溃：CoreError 原样上抛（retryable 语义），不转 FAILED、不吞
        with pytest.raises(CoreError):
            dispatcher.process_one()
        # 不 ACK：消息留在 PEL（对齐 test_m04_dispatcher 契约）
        pending = redis.from_url(REDIS_URL).xpending(QUEUE_KEY, "orchestrator")
        assert pending["pending"] > 0, "崩溃后消息被 ACK（违反不静默丢契约）"
        # checkpoint rev 已落：第一 super-step（REPAIR 回边）尾部 _persist
        checkpoint = build_checkpoint_store(PG_DSN, REDIS_URL)
        rev_after_crash = checkpoint.latest_rev(run_id)
        assert rev_after_crash >= 1, "崩溃前无 checkpoint 落盘，重投只能从零重跑"
        crashed_state = checkpoint.load(run_id)
        assert crashed_state is not None
        assert crashed_state.iteration >= 1

        # 模拟有界重投：resume=1 重入（恢复是 checkpoint 续跑而非新请求）
        queue.enqueue(
            {
                "session_id": sid,
                "user_id": "u1",
                "run_id": run_id,
                "trace_id": "trace-integ",
                "description": "做一个日历",
                "grid": "4x4",
                "resume": "1",
            }
        )
        assert dispatcher.process_one() == 1

        # 终态确定性：从 checkpoint 续跑到 DONE → COMPLETED
        assert svc.get(sid).state.value == "COMPLETED"
        state = checkpoint.load(run_id)
        assert state is not None
        assert state.iteration > rev_after_crash, "续跑未从 checkpoint 恢复（iteration 未递增）"
        assert checkpoint.latest_rev(run_id) > rev_after_crash, "续跑后 checkpoint rev 未单调递增"
        assert model.call_count == 3, f"模型调用次数异常：{model.call_count}"
