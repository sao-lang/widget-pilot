"""M11 RetryPolicy（§3.4 D）：瞬时故障指数退避**有上限**，业务失败绝不 retry。

D-2 边界：生成不合规是自纠正回边（M07，≤2 次），不是基础设施重试；
本策略只判 429/5xx/网络抖动/沙箱启动失败等瞬时故障，回边恒不进重试计数。
纯代码确定性，无 IO、无框架。
"""
from __future__ import annotations

_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_BASE_MS = 200
_DEFAULT_CAP_MS = 2000

_BUSINESS_FAILURE_CODES = frozenset({
    "GUARD_INPUT_HIT", "GUARD_OUTPUT_HIT", "SPEC_CONFLICT", "CAPABILITY_DENIED",
    "CONTRACT_MISMATCH", "COMPILE_FAILED", "SANDBOX_TEST_FAILED", "INTENT_OUT_OF_SCOPE",
})
"""业务失败原因码（回边，不 retry；ReasonCode 单一事实来源见 contracts.enums）。"""


class RetryPolicy:
    """指数退避策略（参数版本化常量，无在线关闭开关）。"""

    def __init__(
        self,
        max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
        base_ms: int = _DEFAULT_BASE_MS,
        cap_ms: int = _DEFAULT_CAP_MS,
    ) -> None:
        """注入退避参数（影子期校准；§9.3 Q2）。"""
        self.max_attempts = max_attempts
        self.base_ms = base_ms
        self.cap_ms = cap_ms

    def backoff_ms(self, attempt: int) -> int:
        """第 attempt 次的退避毫秒数（base * 2^(attempt-1)，封顶 cap_ms）。"""
        if attempt < 1:
            return 0
        return min(self.base_ms * (2 ** (attempt - 1)), self.cap_ms)

    def should_retry(self, attempt: int) -> bool:
        """未达上限则重试（attempt 从 1 起，达 max_attempts 即停）。"""
        return attempt < self.max_attempts

    def is_business_failure(self, reason_code: str) -> bool:
        """是否业务失败（回边，非基础设施故障）。"""
        return reason_code in _BUSINESS_FAILURE_CODES

    def should_retry_for(self, reason_code: str, attempt: int) -> bool:
        """业务失败恒 False；瞬时故障按上限判定。"""
        if self.is_business_failure(reason_code):
            return False
        return self.should_retry(attempt)
