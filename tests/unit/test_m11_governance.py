"""M11 治理策略纯代码判定测试（FR-9 / §8.2 A9–A18）。

瞬时故障退避有上限、业务失败不 retry、降级不降安全、kill switch 粒度、
熔断状态机、告警必带 traceId+runbook。纯函数，无 IO。
"""
from __future__ import annotations

import pytest

from services.control_plane.governance.alerts import AlertManager
from services.control_plane.governance.circuit_breaker import CircuitBreaker
from services.control_plane.governance.degradation import DegradationController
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


@pytest.mark.parametrize(
    ("signal", "action"),
    [
        ("SANDBOX_START_FAILED", "STATIC_CHECK_READONLY"),
        ("MODEL_5XX", "CHEAP_MODEL"),
        ("BUDGET_EXHAUSTED_SIGNAL", "DETERMINISTIC_HALT"),
    ],
)
def test_degradation_never_lowers_security(signal: str, action: str) -> None:
    directive = DegradationController().decide(signal)
    assert directive.action == action
    assert directive.security_level_unchanged is True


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
    assert cb.evaluate_unsafe_action(0.06) == "OPEN"
    assert cb.evaluate_unsafe_action(0.01) == "CLOSED"


def test_alert_requires_trace_id_and_runbook() -> None:
    mgr = AlertManager()
    alert = mgr.fire("COST_P95", 12.0, trace_id="t-1", runbook_ref="cost-runbook")
    assert alert.trace_id == "t-1"
    assert alert.runbook_ref == "cost-runbook"
    with pytest.raises(ValueError):
        mgr.fire("COST_P95", 12.0, trace_id="", runbook_ref="cost-runbook")
    with pytest.raises(ValueError):
        mgr.fire("COST_P95", 12.0, trace_id="t-1", runbook_ref="")
