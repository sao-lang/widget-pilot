"""M11 CircuitBreaker 控制件（§11.2-1 最小闭环）。

纸面件→控制件改造：滑动窗口失败率 + OPEN/HALF_OPEN/CLOSED 状态机 +
冷却半开探测 + 连续成功自动恢复。消费路径（worker 主循环）前置检查
``allow_request``——OPEN 时任务留队列不消费（+ degraded notice 事件），
探测失败回 OPEN，连续成功 N 次自动恢复。成本 P95 / unsafe-action 超阈
（影子期校准阈值，§9.3 Q3）作为外部触发源经 ``trip`` 置 OPEN。
纯内存状态判定，无 IO。
"""
from __future__ import annotations

import time as _time
from collections import deque
from collections.abc import Callable

STATE_CLOSED: str = "CLOSED"
STATE_OPEN: str = "OPEN"
STATE_HALF_OPEN: str = "HALF_OPEN"

_DEFAULT_COST_P95_THRESHOLD = 10.0
_DEFAULT_UNSAFE_RATE_THRESHOLD = 0.05
_DEFAULT_FAILURE_THRESHOLD = 5
"""滑动窗口内失败数阈值（连续快速失败即熔断，雪崩防护）。"""
_DEFAULT_WINDOW_S = 60.0
"""滑动窗口长度（秒）。"""
_DEFAULT_OPEN_COOLDOWN_S = 30.0
"""OPEN 冷却时长（§11.2-1：每 30s 放行 1 个探测任务）。"""
_DEFAULT_HALF_OPEN_SUCCESS_TARGET = 2
"""HALF_OPEN 连续成功 N 次自动恢复 CLOSED（探测确认可用性）。"""


class CircuitBreaker:
    """熔断状态机：CLOSED →（失败超阈/外部 trip）→ OPEN →（冷却）→ HALF_OPEN →
    （连续成功）→ CLOSED；探测失败回 OPEN 重置冷却。"""

    def __init__(
        self,
        *,
        cost_p95_threshold: float = _DEFAULT_COST_P95_THRESHOLD,
        unsafe_rate_threshold: float = _DEFAULT_UNSAFE_RATE_THRESHOLD,
        failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
        window_s: float = _DEFAULT_WINDOW_S,
        open_cooldown_s: float = _DEFAULT_OPEN_COOLDOWN_S,
        half_open_success_target: int = _DEFAULT_HALF_OPEN_SUCCESS_TARGET,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """注入影子期校准阈值（§9.3 Q3）与状态机参数；clock 可注入冻结时钟（测试）。"""
        self.cost_p95_threshold = cost_p95_threshold
        self.unsafe_rate_threshold = unsafe_rate_threshold
        self.failure_threshold = failure_threshold
        self.window_s = window_s
        self.open_cooldown_s = open_cooldown_s
        self.half_open_success_target = half_open_success_target
        self._clock = clock or _time.monotonic
        self._state = STATE_CLOSED
        self._failures: deque[float] = deque()
        self._opened_at: float = 0.0
        self._half_open_successes: int = 0
        self.trip_reason: str = ""
        """最近一次 trip 的原因（notice 事件/日志消费）。"""

    @property
    def state(self) -> str:
        """当前状态（CLOSED/OPEN/HALF_OPEN；不带冷却推进副作用）。"""
        return self._state

    def trip(self, reason: str, now: float | None = None) -> None:
        """外部触发熔断（成本 P95 异常 / unsafe-rate 超阈），置 OPEN。"""
        self._state = STATE_OPEN
        self._opened_at = self._clock() if now is None else now
        self._failures.clear()
        self._half_open_successes = 0
        self.trip_reason = reason

    def evaluate_cost_anomaly(self, p95: float) -> str:
        """成本 P95 超阈值即 OPEN（触发器：runtime.on_terminal 调 trip）。"""
        if p95 > self.cost_p95_threshold:
            self.trip("cost_p95_anomaly")
            return STATE_OPEN
        return self._state

    def evaluate_unsafe_action(self, rate: float) -> str:
        """unsafe-action rate 超阈值即 OPEN（触发器同上）。"""
        if rate > self.unsafe_rate_threshold:
            self.trip("unsafe_action_rate")
            return STATE_OPEN
        return self._state

    def _prune_window(self, now: float) -> None:
        """淘汰滑动窗口外的失败记录。"""
        while self._failures and now - self._failures[0] > self.window_s:
            self._failures.popleft()

    def record_failure(self, now: float | None = None) -> None:
        """记录一次任务处理失败：滑动窗口超阈 → OPEN；HALF_OPEN 探测失败 → 回 OPEN。"""
        now = self._clock() if now is None else now
        if self._state == STATE_HALF_OPEN:
            self._state = STATE_OPEN
            self._opened_at = now
            self._half_open_successes = 0
            self.trip_reason = "half_open_probe_failed"
            return
        self._prune_window(now)
        self._failures.append(now)
        if len(self._failures) >= self.failure_threshold:
            self.trip("failure_window_exceeded", now)

    def record_success(self, now: float | None = None) -> None:
        """记录一次任务处理成功：HALF_OPEN 连续成功达标 → CLOSED。"""
        now = self._clock() if now is None else now
        if self._state == STATE_HALF_OPEN:
            self._half_open_successes += 1
            if self._half_open_successes >= self.half_open_success_target:
                self._state = STATE_CLOSED
                self._failures.clear()
                self._half_open_successes = 0
                self.trip_reason = ""
        else:
            # CLOSED 下成功顺带收缩失败窗口（偶发失败不积少成多）
            self._prune_window(now)

    def allow_request(self, now: float | None = None) -> bool:
        """消费前置检查：CLOSED 放行；OPEN 冷却未到拒（任务留队列）；冷却到
        点转 HALF_OPEN 放行探测。HALF_OPEN 正常放行（结果由 record_* 定夺）。"""
        now = self._clock() if now is None else now
        if self._state == STATE_CLOSED:
            return True
        if self._state == STATE_OPEN:
            if now - self._opened_at >= self.open_cooldown_s:
                self._state = STATE_HALF_OPEN
                self._half_open_successes = 0
                return True
            return False
        return True  # HALF_OPEN：放行探测/正常处理
