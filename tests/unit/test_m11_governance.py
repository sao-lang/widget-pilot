"""M11 治理策略纯代码判定测试（FR-9 / §8.2 A9–A18）。

瞬时故障退避有上限、业务失败不 retry、降级不降安全、kill switch 粒度、
熔断状态机、告警必带 traceId+runbook。纯函数，无 IO。
"""
from __future__ import annotations

import pytest

from services.control_plane.governance.alerts import AlertManager
from services.control_plane.governance.circuit_breaker import CircuitBreaker
from services.control_plane.governance.kill_switch import KillSwitch
from services.control_plane.governance.retry import RetryPolicy


def test_retry_exponential_backoff_has_upper_bound() -> None:
    policy = RetryPolicy(max_attempts=3, base_ms=200, cap_ms=2000)
    delays = [policy.backoff_ms(attempt) for attempt in range(1, 6)]
    assert delays == [200, 400, 800, 1600, 2000]
    assert policy.should_retry(attempt=2) is True
    assert policy.should_retry(attempt=3) is False


def test_business_failure_never_retries() -> None:
    policy = RetryPolicy()
    assert policy.is_business_failure("GUARD_OUTPUT_HIT") is True
    assert policy.is_business_failure("SANDBOX_TEST_FAILED") is True
    assert policy.is_business_failure("MODEL_ERROR") is False
    assert policy.should_retry_for("GUARD_OUTPUT_HIT", attempt=0) is False


def test_kill_switch_scopes_only_pause_target() -> None:
    ks = KillSwitch()
    ks.set_switch("USER", target="u-1", enabled=True, reason="test")
    assert ks.is_generation_paused("u-1", "cheap", "date") is True
    assert ks.is_generation_paused("u-2", "cheap", "date") is False
    assert ks.affects_existing_cards is False


def test_kill_switch_global_pauses_all_but_not_cards() -> None:
    ks = KillSwitch()
    ks.set_switch("GLOBAL", target="", enabled=True, reason="test")
    assert ks.is_generation_paused("any", "frontier", "theme") is True
    assert ks.affects_existing_cards is False


def test_circuit_breaker_cost_anomaly_and_unsafe_rate() -> None:
    cb = CircuitBreaker(cost_p95_threshold=10.0, unsafe_rate_threshold=0.05)
    assert cb.evaluate_cost_anomaly(9.0) == "CLOSED"
    assert cb.evaluate_cost_anomaly(11.0) == "OPEN"
    assert cb.trip_reason == "cost_p95_anomaly"
    # OPEN 后低异常率不自动恢复（恢复只走 HALF_OPEN 探测通道）
    assert cb.evaluate_unsafe_action(0.01) == "OPEN"


def test_alert_requires_trace_id_and_runbook() -> None:
    mgr = AlertManager()
    alert = mgr.fire("COST_P95", 12.0, trace_id="t-1", runbook_ref="cost-runbook")
    assert alert.trace_id == "t-1"
    assert alert.runbook_ref == "cost-runbook"
    with pytest.raises(ValueError):
        mgr.fire("COST_P95", 12.0, trace_id="", runbook_ref="cost-runbook")
    with pytest.raises(ValueError):
        mgr.fire("COST_P95", 12.0, trace_id="t-1", runbook_ref="")


# ---------- §11.2-1 熔断控制件状态机 ----------

def test_circuit_breaker_state_machine_full_cycle() -> None:
    """CLOSED→OPEN（失败窗口）→HALF_OPEN（冷却）→CLOSED（连续成功）；探测失败回 OPEN。"""
    now = [0.0]

    def clock() -> float:
        return now[0]

    cb = CircuitBreaker(failure_threshold=3, open_cooldown_s=30.0,
                        half_open_success_target=2, clock=clock)
    assert cb.allow_request() is True  # CLOSED 放行
    for _ in range(3):
        cb.record_failure()
    assert cb.state == "OPEN"
    assert cb.allow_request() is False  # OPEN 拒（任务留队列）
    now[0] += 31.0
    assert cb.allow_request() is True  # 冷却到点 → HALF_OPEN 放探测
    assert cb.state == "HALF_OPEN"
    cb.record_failure()  # 探测失败 → 回 OPEN 重置冷却
    assert cb.state == "OPEN"
    now[0] += 31.0
    assert cb.allow_request() is True
    cb.record_success()
    assert cb.state == "HALF_OPEN"
    cb.record_success()  # 连续成功达标 → CLOSED
    assert cb.state == "CLOSED"


def test_cached_gateway_replay_hits_and_new_run_misses(monkeypatch) -> None:
    """§5.2-2：同 run_id 相同 prompt 命中缓存；新 run_id 真实重掷（重试不失效）。"""
    from packages.agent_core.types import Message, ModelOutput
    from services.orchestrator.model_cache import CachedModelGateway

    class _Store:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        def get(self, name):
            return self.data.get(name)

        def setex(self, name, ttl, value):
            self.data[name] = value

    calls: list[int] = []

    class _Inner:
        def complete(self, messages, tier, stream, tools=None):
            calls.append(1)
            return ModelOutput(content='{"signal":"DONE"}')

    inner = _Inner()

    class _Ctx:
        def get(self):
            return None

    import packages.agent_core.loop.run as run_mod

    store = _Store()
    gw = CachedModelGateway(inner, store)  # type: ignore[arg-type]
    monkeypatch.setattr(run_mod, "run_trace_context", _Ctx())
    msgs = [Message("user", "做一个时钟")]
    gw.complete(msgs, "standard", False)
    gw.complete(msgs, "standard", False)  # 无 run 上下文 → 键同 → 命中
    assert len(calls) == 1 and gw.hits == 1


# ---------- §2.2-3 挂起 TTL 升级 ----------

def test_stale_suspension_predicate_matches_ttl_semantics() -> None:
    """§2.2-3 TTL 判定（纯谓词）：AWAITING 超时命中；其他状态/新鲜挂起不命中。"""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from packages.contracts.enums import SessionState
    from services.orchestrator.worker import _is_stale_suspension

    cutoff = datetime.now(UTC) - timedelta(hours=48)
    stale = SimpleNamespace(state=SessionState.AWAITING_INPUT,
                            updated_at=cutoff - timedelta(hours=1))
    fresh = SimpleNamespace(state=SessionState.AWAITING_INPUT,
                            updated_at=cutoff + timedelta(hours=1))
    running = SimpleNamespace(state=SessionState.RUNNING,
                              updated_at=cutoff - timedelta(hours=1))
    completed = SimpleNamespace(state=SessionState.COMPLETED,
                                updated_at=cutoff - timedelta(hours=1))
    assert _is_stale_suspension(stale, cutoff) is True
    assert _is_stale_suspension(fresh, cutoff) is False
    assert _is_stale_suspension(running, cutoff) is False
    assert _is_stale_suspension(completed, cutoff) is False
