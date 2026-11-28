"""ADR-023 §D 设备性能/续航影响检测（D 阶段判定，纯函数零副作用）。

阈值单一事实来源 packages/contracts/device-apis.json 的 ``impact_thresholds``
（与 device_sim telemetry.ts 读同一份；可选 ``WIDGETPILOT_IMPACT_THRESHOLDS``
env 注入 JSON 覆盖，供运维调参）。沙箱 runner 只上报原始指标
（report["device_impact"]），本模块把指标收窄为 device_impact 类 evidence
cases——不改 ValidateResult 契约形状，失败复用 SANDBOX_TEST_FAILED。

判定语义（ADR-023）：
- widget 行为超阈值 = 判失败（case passed=False → SANDBOX_TEST_FAILED）；
- 遥测自身异常（指标缺失/形状非法）= 环境降级，记
  ``device_impact_telemetry_degraded`` case（passed=True）不判 widget 失败。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from packages.agent_core.types import JsonValue
from packages.contracts.enums import CELL_PX

__all__ = [
    "FALLBACK_THRESHOLDS",
    "TELEMETRY_DEGRADED_CASE",
    "device_impact_enabled",
    "evaluate_device_impact",
    "load_impact_thresholds",
    "parse_device_impact_metrics",
]

_CONTRACT = (
    Path(__file__).resolve().parents[2] / "packages" / "contracts" / "device-apis.json"
)
_ENV_GATE = "WIDGETPILOT_DEVICE_IMPACT"
_ENV_THRESHOLDS = "WIDGETPILOT_IMPACT_THRESHOLDS"

# 阈值兜底常量（与 device-apis.json impact_thresholds 同值；真值以契约为准）。
# 依据见 ADR-023：sim 60s 覆盖契约每分钟窗口；cpu 5s = 沙箱硬超时 15s 的 1/3；
# 单帧 200ms 对齐 Android 输入分发预算量级；interval≤3/tick≤6 允许时钟类 widget。
FALLBACK_THRESHOLDS: dict[str, int] = {
    "sim_seconds": 60,
    "frame_ms": 1000,
    "raf_frame_ms": 16,
    "mount_budget_wall_ms": 1000,
    "cpu_budget_wall_ms": 5000,
    "frame_budget_wall_ms": 200,
    "max_active_intervals": 3,
    "max_ticks_per_second": 6,
    "max_timers_total": 32,
    "max_listener_duplicates": 0,
    "max_device_api_calls_per_second": 5,
}

# 必需指标键（缺失/类型不符 → 遥测降级，不判 widget 失败）。
_REQUIRED_METRIC_INTS: tuple[str, ...] = (
    "sim_seconds",
    "mount_wall_ms",
    "frames_run",
    "frame_wall_ms_total",
    "frame_wall_ms_max",
    "timers_total",
    "active_intervals",
    "max_ticks_per_second",
    "listener_duplicates",
    "device_calls_max_per_second",
    "root_children",
    "root_text_chars",
    "max_child_width_px",
    "max_child_height_px",
)
_REQUIRED_METRIC_BOOLS: tuple[str, ...] = ("cpu_overrun", "react_depth_error")

TELEMETRY_DEGRADED_CASE = "device_impact_telemetry_degraded"


def device_impact_enabled() -> bool:
    """D 阶段门控：``WIDGETPILOT_DEVICE_IMPACT`` 默认 on；off/0/false 关闭。"""
    return os.getenv(_ENV_GATE, "on").strip().lower() not in {"off", "0", "false"}


def load_impact_thresholds(path: Path | None = None) -> dict[str, int]:
    """加载阈值：契约 impact_thresholds 为准，env JSON 覆盖，兜底常量补缺。

    env ``WIDGETPILOT_IMPACT_THRESHOLDS`` 是 JSON object（键名同契约）；
    非法 JSON/非 object/非正整数键 fail-closed 抛 ValueError。
    """
    thresholds = dict(FALLBACK_THRESHOLDS)
    try:
        raw = json.loads((Path(path) if path else _CONTRACT).read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("impact_thresholds"), dict):
            for key, value in cast("dict[str, JsonValue]", raw["impact_thresholds"]).items():
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    thresholds[key] = value
    except (OSError, ValueError) as exc:
        raise ValueError("device-apis.json impact_thresholds unreadable") from exc

    override = os.getenv(_ENV_THRESHOLDS, "").strip()
    if override:
        parsed = json.loads(override)
        if not isinstance(parsed, dict):
            raise ValueError(f"{_ENV_THRESHOLDS} must be a JSON object")
        for key, value in parsed.items():
            if key not in thresholds:
                raise ValueError(f"{_ENV_THRESHOLDS} unknown threshold key: {key}")
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{_ENV_THRESHOLDS}.{key} must be a positive int")
            thresholds[key] = value
    return thresholds


SANDBOX_RUNNER_VERSION = "1"
"""D 阶段版本握手常量：与 infra/sandbox/runner.js 的 RUNNER_VERSION 同源。
runner 上报不匹配的版本/阈值 hash → Python fail-closed 判失败（非遥测降级），
防止旧镜像让 DEVICE_IMPACT 阶段静默形同虚设（ADR-023 §6.2-4）。"""


def expected_thresholds_hash(thresholds: Mapping[str, int]) -> str:
    """注入阈值的 sha256（与 runner.js 对 JSON.stringify 后的 hash 同口径）。"""
    import hashlib
    import json as _json

    return hashlib.sha256(
        _json.dumps(dict(thresholds), sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def runner_handshake_failed(
    report: Mapping[str, JsonValue], thresholds: Mapping[str, int]
) -> bool:
    """True = 版本/阈值握手失败（缺字段、版本不符、hash 不符）。"""
    return (
        report.get("runner_version") != SANDBOX_RUNNER_VERSION
        or report.get("thresholds_hash") != expected_thresholds_hash(thresholds)
    )


def parse_device_impact_metrics(raw: object) -> dict[str, JsonValue] | None:
    """收窄 runner 上报的原始指标；形状非法返回 None（遥测降级，不判失败）。"""
    if not isinstance(raw, dict):
        return None
    metrics = cast("dict[str, JsonValue]", raw)
    if metrics.get("enabled") is not True:
        return None
    for key in _REQUIRED_METRIC_INTS:
        if not _is_int(metrics.get(key)):
            return None
    for key in _REQUIRED_METRIC_BOOLS:
        if not isinstance(metrics.get(key), bool):
            return None
    keys = metrics.get("duplicate_listener_keys")
    if not isinstance(keys, list):
        return None
    return metrics


def evaluate_device_impact(
    metrics: Mapping[str, JsonValue],
    thresholds: Mapping[str, int],
    device_calls: Sequence[Mapping[str, JsonValue]],
    grid: str,
) -> tuple[tuple[str, bool], ...]:
    """把原始指标判为 device_impact 类 cases（顺序稳定，供 evidence 留证）。

    device_calls 是 runner 上报的完整调用序列（含被限流的 attempts），
    用于 device API 频率峰值判定；其余维度全部来自遥测指标。
    """
    cases: list[tuple[str, bool]] = []

    # 1. 白屏：根节点无子元素且无文本（-1=未采集，不误判）。
    root_children = _as_int(metrics.get("root_children"))
    root_text = _as_int(metrics.get("root_text_chars"))
    cases.append((
        "device_impact_white_screen",
        not (root_children == 0 and root_text == 0),
    ))

    # 2. 布局超界：帧推进后子元素超 grid 规格（grid 非法时不判）。
    max_w = _as_int(metrics.get("max_child_width_px"))
    max_h = _as_int(metrics.get("max_child_height_px"))
    grid_px = _grid_px(grid)
    overflow = (
        grid_px is not None
        and max_w >= 0 and max_h >= 0
        and (max_w > grid_px[0] or max_h > grid_px[1])
    )
    cases.append(("device_impact_layout_overflow", not overflow))

    # 3. 无限重渲染：React 更新深度超限（setState 死循环）。
    cases.append((
        "device_impact_render_depth",
        metrics.get("react_depth_error") is not True,
    ))

    # 4. 定时器密度：并发 interval 数 / 每 sim 秒 tick 峰值 / 总注册数。
    cases.append((
        "device_impact_timer_density",
        _as_int(metrics.get("active_intervals")) <= thresholds["max_active_intervals"]
        and _as_int(metrics.get("max_ticks_per_second")) <= thresholds["max_ticks_per_second"]
        and _as_int(metrics.get("timers_total")) <= thresholds["max_timers_total"],
    ))

    # 5. 忙循环/CPU 侵占：挂载超预算 / 单帧超预算 / 总量超预算 / 提前熔断。
    cases.append((
        "device_impact_cpu_budget",
        metrics.get("cpu_overrun") is not True
        and _as_int(metrics.get("mount_wall_ms")) <= thresholds["mount_budget_wall_ms"]
        and _as_int(metrics.get("frame_wall_ms_total")) <= thresholds["cpu_budget_wall_ms"]
        and _as_int(metrics.get("frame_wall_ms_max")) <= thresholds["frame_budget_wall_ms"],
    ))

    # 6. 事件监听器泄漏：同一 (type,fn) 重复注册未清理。
    cases.append((
        "device_impact_listener_leak",
        _as_int(metrics.get("listener_duplicates")) <= thresholds["max_listener_duplicates"],
    ))

    # 7. device API 调用频率：任意 1s sim 窗口 attempts 峰值（含被限流的）。
    cases.append((
        "device_impact_device_api_frequency",
        _device_calls_peak_per_second(device_calls) <= thresholds["max_device_api_calls_per_second"],
    ))

    return tuple(cases)


def _device_calls_peak_per_second(calls: Sequence[Mapping[str, JsonValue]]) -> int:
    """任意 1s 窗口内的调用 attempts 峰值（按 t_ms 升序滑窗）。"""
    times = sorted(t for call in calls if _is_int(call.get("t_ms")) for t in [_as_int(call.get("t_ms"))])
    peak = 0
    left = 0
    for right in range(len(times)):
        while times[right] - times[left] >= 1000:
            left += 1
        peak = max(peak, right - left + 1)
    return peak


def _grid_px(grid: str) -> tuple[int, int] | None:
    """grid 规格换算像素（cell=80px）；非法规格返回 None（不判）。"""
    cols, _, rows = grid.partition("x")
    if not cols.isdigit() or not rows.isdigit():
        return None
    return int(cols) * CELL_PX, int(rows) * CELL_PX


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _as_int(value: object) -> int:
    """JSON 值安全收窄为 int（bool 不是 int；非 int 返回 -1 未采集哨兵）。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return -1
