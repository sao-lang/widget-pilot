"""ADR-023 D 阶段设备影响检测单测：阈值加载 / 指标收窄 / 逐维判定 / run_sandbox 接线。

全部走测试桩（FakeDockerRunner + sandbox_report），真容器冒烟见
tests/integration/test_device_impact_podman.py。
"""

from __future__ import annotations

import json

import pytest

from packages.agent_core.types import JsonObject, JsonValue
from packages.contracts.enums import ReasonCode
from services.guardrails.output_ports import SandboxResult
from services.sandbox_runner.entry import run_sandbox
from services.sandbox_runner.impact import (
    FALLBACK_THRESHOLDS,
    TELEMETRY_DEGRADED_CASE,
    device_impact_enabled,
    evaluate_device_impact,
    load_impact_thresholds,
    parse_device_impact_metrics,
)
from services.sandbox_runner.ports import CommandResult
from tests.support.m08 import (
    FakeDockerRunner,
    FakeSourceStore,
    MemoryEvidenceStore,
    sandbox_report,
)

_SRC = "export default function Widget() { return <div>ok</div>; }"
_REF = "code/sess/run-impact/widget.tsx"
_MANIFEST = {"grid": "2x2", "capabilities": []}
_LIMITS = {"sandbox_hard_timeout_ms": 15000, "render_timeout_ms": 5000}

# 合法遥测指标（默认全过：有内容、不超界、无泄漏、低频、低 CPU）。
_HEALTHY_METRICS: JsonObject = {
    "enabled": True,
    "sim_seconds": 60,
    "mount_wall_ms": 50,
    "frames_run": 60,
    "frame_wall_ms_total": 40,
    "frame_wall_ms_max": 2,
    "cpu_overrun": False,
    "timers_total": 1,
    "active_intervals": 1,
    "max_ticks_per_second": 1,
    "listener_duplicates": 0,
    "duplicate_listener_keys": [],
    "device_calls_max_per_second": 0,
    "react_depth_error": False,
    "root_children": 2,
    "root_text_chars": 2,
    "max_child_width_px": 150,
    "max_child_height_px": 150,
    "thresholds": dict(FALLBACK_THRESHOLDS),
}

_CASE_NAMES = (
    "device_impact_white_screen",
    "device_impact_layout_overflow",
    "device_impact_render_depth",
    "device_impact_timer_density",
    "device_impact_cpu_budget",
    "device_impact_listener_leak",
    "device_impact_device_api_frequency",
)


def _metrics(**overrides: JsonValue) -> JsonObject:
    merged = dict(_HEALTHY_METRICS)
    merged.update(overrides)
    return merged


def _report_with_impact(metrics: JsonObject) -> dict:
    """构造带 D 阶段指标的 runner 报告（含版本握手字段，同 runner.js 口径）。"""
    from services.sandbox_runner.impact import (
        expected_thresholds_hash,
        load_impact_thresholds,
    )

    report = sandbox_report(bridge_events=[])
    report["device_impact"] = metrics
    report["runner_version"] = "1"
    report["thresholds_hash"] = expected_thresholds_hash(load_impact_thresholds())
    return report


def _run(report: dict) -> SandboxResult:
    evidence = MemoryEvidenceStore()
    return run_sandbox(
        run_id="run-impact",
        source_ref=_REF,
        manifest=_MANIFEST,
        limits=_LIMITS,
        source_store=FakeSourceStore({_REF: _SRC.encode()}),
        evidence_store=evidence,
        docker_runner=FakeDockerRunner(
            result=CommandResult(stdout=json.dumps(report), stderr="", exit_code=0),
        ),
        prefix="evidence/sess/run-impact",
    )


# ---------------------------------------------------------------------------
# 门控与阈值加载
# ---------------------------------------------------------------------------

def test_gate_defaults_on_and_off_values() -> None:
    """默认 on；off/0/false 关闭；其余值视为 on（门禁生效）。"""
    import os

    old = os.environ.get("WIDGETPILOT_DEVICE_IMPACT")
    try:
        for value in ("off", "0", "false"):
            os.environ["WIDGETPILOT_DEVICE_IMPACT"] = value
            assert device_impact_enabled() is False
        for value in ("on", "1", "true", ""):
            os.environ["WIDGETPILOT_DEVICE_IMPACT"] = value
            assert device_impact_enabled() is True
        os.environ.pop("WIDGETPILOT_DEVICE_IMPACT")
        assert device_impact_enabled() is True
    finally:
        if old is None:
            os.environ.pop("WIDGETPILOT_DEVICE_IMPACT", None)
        else:
            os.environ["WIDGETPILOT_DEVICE_IMPACT"] = old


def test_load_thresholds_from_contract() -> None:
    """阈值来自 device-apis.json impact_thresholds（单一事实来源）。"""
    thresholds = load_impact_thresholds()
    assert thresholds["sim_seconds"] == 60
    assert thresholds["cpu_budget_wall_ms"] == 5000
    assert thresholds["frame_budget_wall_ms"] == 200
    assert thresholds["max_active_intervals"] == 3
    assert thresholds["max_ticks_per_second"] == 6
    assert thresholds["max_device_api_calls_per_second"] == 5
    assert thresholds["max_listener_duplicates"] == 0


def test_load_thresholds_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """env JSON 覆盖具名阈值（运维调参通道）；未知键/非法值 fail-closed。"""
    monkeypatch.setenv(
        "WIDGETPILOT_IMPACT_THRESHOLDS",
        json.dumps({"max_active_intervals": 8, "cpu_budget_wall_ms": 9000}),
    )
    thresholds = load_impact_thresholds()
    assert thresholds["max_active_intervals"] == 8
    assert thresholds["cpu_budget_wall_ms"] == 9000
    assert thresholds["max_ticks_per_second"] == 6  # 未覆盖键回落契约值

    monkeypatch.setenv("WIDGETPILOT_IMPACT_THRESHOLDS", json.dumps({"unknown_key": 1}))
    with pytest.raises(ValueError, match="unknown threshold key"):
        load_impact_thresholds()

    monkeypatch.setenv("WIDGETPILOT_IMPACT_THRESHOLDS", json.dumps({"sim_seconds": -1}))
    with pytest.raises(ValueError, match="positive int"):
        load_impact_thresholds()

    monkeypatch.setenv("WIDGETPILOT_IMPACT_THRESHOLDS", "not-json")
    with pytest.raises(ValueError):
        load_impact_thresholds()


# ---------------------------------------------------------------------------
# 指标收窄（遥测降级语义）
# ---------------------------------------------------------------------------

def test_parse_metrics_accepts_valid_shape() -> None:
    assert parse_device_impact_metrics(_metrics()) is not None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.pop("mount_wall_ms"),
        lambda m: m.__setitem__("enabled", False),
        lambda m: m.__setitem__("mount_wall_ms", "50"),
        lambda m: m.__setitem__("cpu_overrun", 1),
        lambda m: m.__setitem__("duplicate_listener_keys", "x"),
        lambda m: m.__setitem__("timers_total", True),
    ],
)
def test_parse_metrics_rejects_malformed_shape(mutate) -> None:
    """必需键缺失/类型不符 → 遥测降级（None），不判 widget 失败。"""
    metrics = _metrics()
    mutate(metrics)
    assert parse_device_impact_metrics(metrics) is None


def test_parse_metrics_rejects_non_dict() -> None:
    assert parse_device_impact_metrics(None) is None
    assert parse_device_impact_metrics([]) is None
    assert parse_device_impact_metrics("x") is None


# ---------------------------------------------------------------------------
# 逐维判定
# ---------------------------------------------------------------------------

def test_evaluate_all_pass_on_healthy_metrics() -> None:
    thresholds = load_impact_thresholds()
    cases = evaluate_device_impact(_metrics(), thresholds, [], "2x2")
    assert [name for name, _ in cases] == list(_CASE_NAMES)
    assert all(ok for _, ok in cases)


def test_evaluate_white_screen() -> None:
    thresholds = load_impact_thresholds()
    cases = dict(evaluate_device_impact(_metrics(root_children=0, root_text_chars=0), thresholds, [], "2x2"))
    assert cases["device_impact_white_screen"] is False
    # -1（未采集）不误判
    cases = dict(evaluate_device_impact(_metrics(root_children=-1, root_text_chars=-1), thresholds, [], "2x2"))
    assert cases["device_impact_white_screen"] is True


def test_evaluate_layout_overflow() -> None:
    thresholds = load_impact_thresholds()
    # 2x2 → 160x160px；子元素 200px 宽超界
    cases = dict(evaluate_device_impact(_metrics(max_child_width_px=200), thresholds, [], "2x2"))
    assert cases["device_impact_layout_overflow"] is False
    cases = dict(evaluate_device_impact(_metrics(max_child_width_px=160, max_child_height_px=160), thresholds, [], "2x2"))
    assert cases["device_impact_layout_overflow"] is True
    # grid 非法 → 不判
    cases = dict(evaluate_device_impact(_metrics(max_child_width_px=999), thresholds, [], "bogus"))
    assert cases["device_impact_layout_overflow"] is True


def test_evaluate_render_depth() -> None:
    thresholds = load_impact_thresholds()
    cases = dict(evaluate_device_impact(_metrics(react_depth_error=True), thresholds, [], "2x2"))
    assert cases["device_impact_render_depth"] is False


def test_evaluate_timer_density() -> None:
    thresholds = load_impact_thresholds()
    cases = dict(evaluate_device_impact(_metrics(active_intervals=4), thresholds, [], "2x2"))
    assert cases["device_impact_timer_density"] is False
    cases = dict(evaluate_device_impact(_metrics(max_ticks_per_second=7), thresholds, [], "2x2"))
    assert cases["device_impact_timer_density"] is False
    cases = dict(evaluate_device_impact(_metrics(timers_total=33), thresholds, [], "2x2"))
    assert cases["device_impact_timer_density"] is False
    cases = dict(evaluate_device_impact(_metrics(active_intervals=3, max_ticks_per_second=6, timers_total=32), thresholds, [], "2x2"))
    assert cases["device_impact_timer_density"] is True


def test_evaluate_cpu_budget() -> None:
    thresholds = load_impact_thresholds()
    cases = dict(evaluate_device_impact(_metrics(cpu_overrun=True), thresholds, [], "2x2"))
    assert cases["device_impact_cpu_budget"] is False
    cases = dict(evaluate_device_impact(_metrics(mount_wall_ms=1001), thresholds, [], "2x2"))
    assert cases["device_impact_cpu_budget"] is False
    cases = dict(evaluate_device_impact(_metrics(frame_wall_ms_total=5001), thresholds, [], "2x2"))
    assert cases["device_impact_cpu_budget"] is False
    cases = dict(evaluate_device_impact(_metrics(frame_wall_ms_max=201), thresholds, [], "2x2"))
    assert cases["device_impact_cpu_budget"] is False


def test_evaluate_listener_leak() -> None:
    thresholds = load_impact_thresholds()
    cases = dict(evaluate_device_impact(
        _metrics(listener_duplicates=1, duplicate_listener_keys=["resize\\u0000#1"]),
        thresholds, [], "2x2",
    ))
    assert cases["device_impact_listener_leak"] is False


def test_evaluate_device_api_frequency_from_calls() -> None:
    """频率判定来自 device_calls 序列（任意 1s 窗口 attempts 峰值，含被限流的）。"""
    thresholds = load_impact_thresholds()
    calls = [
        {"api": "device.getLocation", "t_ms": t, "code": "RATE_LIMITED", "duration_ms": 0}
        for t in (0, 100, 200, 300, 400, 500)  # 600ms 内 6 次 attempts > 5
    ]
    cases = dict(evaluate_device_impact(_metrics(), thresholds, calls, "2x2"))
    assert cases["device_impact_device_api_frequency"] is False

    spread = [
        {"api": "device.getBattery", "t_ms": t, "code": "OK", "duration_ms": 0}
        for t in (0, 1500, 3000, 4500, 6000)
    ]
    cases = dict(evaluate_device_impact(_metrics(), thresholds, spread, "2x2"))
    assert cases["device_impact_device_api_frequency"] is True


# ---------------------------------------------------------------------------
# run_sandbox D 阶段接线（FakeDockerRunner）
# ---------------------------------------------------------------------------

def test_run_sandbox_healthy_impact_passes_with_impact_cases() -> None:
    result = _run(_report_with_impact(_metrics()))
    assert result.passed is True
    names = {c.name: c.passed for c in result.cases}
    for name in _CASE_NAMES:
        assert names[name] is True, name
    assert "DEVICE_IMPACT" in result.stages


def test_run_sandbox_busy_loop_metrics_fail() -> None:
    """widget 忙循环（cpu_overrun）→ SANDBOX_TEST_FAILED + cpu case 失败。"""
    report = _report_with_impact(_metrics(cpu_overrun=True, frame_wall_ms_total=6000, frames_run=12))
    result = _run(report)
    assert result.passed is False
    assert result.reason_code == ReasonCode.SANDBOX_TEST_FAILED
    names = {c.name: c.passed for c in result.cases}
    assert names["device_impact_cpu_budget"] is False
    assert names["device_impact_white_screen"] is True  # 其他维度不受连坐


def test_run_sandbox_worker_deadline_metrics_fail() -> None:
    """worker deadline 形态（-1 未采集 + cpu_overrun）→ 只判 cpu 失败，其余不误伤。"""
    report = _report_with_impact(_metrics(
        cpu_overrun=True, frames_run=0, mount_wall_ms=-1,
        frame_wall_ms_total=-1, frame_wall_ms_max=-1,
        timers_total=-1, active_intervals=-1, max_ticks_per_second=-1,
        root_children=-1, root_text_chars=-1, max_child_width_px=-1, max_child_height_px=-1,
    ))
    result = _run(report)
    assert result.passed is False
    names = {c.name: c.passed for c in result.cases}
    assert names["device_impact_cpu_budget"] is False
    assert names["device_impact_white_screen"] is True
    assert names["device_impact_timer_density"] is True


def test_run_sandbox_white_screen_fails() -> None:
    """白屏（根节点无输出）→ device_impact_white_screen 失败。"""
    report = _report_with_impact(_metrics(root_children=0, root_text_chars=0))
    result = _run(report)
    assert result.passed is False
    names = {c.name: c.passed for c in result.cases}
    assert names["device_impact_white_screen"] is False


def test_run_sandbox_missing_telemetry_degrades_not_fails() -> None:
    """遥测缺失（旧镜像/worker fatal）→ 记降级 case 不判 widget 失败（ADR-023）。"""
    result = _run(sandbox_report(bridge_events=[]))  # 无 device_impact 段
    assert result.passed is True
    names = {c.name: c.passed for c in result.cases}
    assert names.get(TELEMETRY_DEGRADED_CASE) is True
    assert not any(name.startswith("device_impact_") and name != TELEMETRY_DEGRADED_CASE for name in names)


def test_run_sandbox_malformed_telemetry_degrades_not_fails() -> None:
    result = _run(_report_with_impact({"enabled": True, "mount_wall_ms": "garbage"}))
    assert result.passed is True
    names = {c.name: c.passed for c in result.cases}
    assert names.get(TELEMETRY_DEGRADED_CASE) is True


def test_run_sandbox_gate_off_skips_impact_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """WIDGETPILOT_DEVICE_IMPACT=off → 不采集不判定（零 impact case，D 阶段 no-op）。"""
    monkeypatch.setenv("WIDGETPILOT_DEVICE_IMPACT", "off")
    result = _run(sandbox_report(bridge_events=[]))
    assert result.passed is True
    names = [c.name for c in result.cases]
    assert not any(name.startswith("device_impact_") for name in names)


# ---------- §6.2-4 版本握手：镜像过期 fail-closed ----------

def test_runner_handshake_ok_with_matching_version_and_hash() -> None:
    """runner 上报正确版本 + 注入阈值 hash → 握手通过。"""
    from services.sandbox_runner.impact import (
        expected_thresholds_hash,
        load_impact_thresholds,
        runner_handshake_failed,
    )

    thresholds = load_impact_thresholds()
    report = {"runner_version": "1", "thresholds_hash": expected_thresholds_hash(thresholds)}
    assert runner_handshake_failed(report, thresholds) is False


def test_runner_handshake_fails_on_old_image_or_drifted_thresholds() -> None:
    """旧镜像（缺字段/旧版本）或阈值 hash 不符 → 握手失败（fail-closed）。"""
    from services.sandbox_runner.impact import (
        expected_thresholds_hash,
        load_impact_thresholds,
        runner_handshake_failed,
    )

    thresholds = load_impact_thresholds()
    assert runner_handshake_failed({}, thresholds) is True  # 旧镜像：无握手字段
    assert runner_handshake_failed(
        {"runner_version": "0", "thresholds_hash": expected_thresholds_hash(thresholds)},
        thresholds,
    ) is True
    assert runner_handshake_failed(
        {"runner_version": "1", "thresholds_hash": "0" * 64}, thresholds,
    ) is True


def test_expected_thresholds_hash_matches_runner_json_stringify() -> None:
    """Python hash 口径与 runner.js JSON.stringify 一致（sorted keys + 紧凑分隔）。"""
    import hashlib
    import json

    from services.sandbox_runner.impact import expected_thresholds_hash

    thresholds = {"max_ticks_per_second": 6, "cpu_budget_wall_ms": 5000, "z": 1}
    expected = hashlib.sha256(
        json.dumps(thresholds, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert expected_thresholds_hash(thresholds) == expected
