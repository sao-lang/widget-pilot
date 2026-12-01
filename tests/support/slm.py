"""SLM 后端显式测试替身（ADR-032；tests/support 注入口径，生产源码零 fake）。

按 grammar 参数区分解析/judge 两类调用，脚本化返回受约束输出；
``available=False`` 形态模拟权重缺失（诚实降级断言用）。
"""
from __future__ import annotations


class FakeSlmBackend:
    """脚本化 SLM 后端替身：parse_script / judge_script 按调用顺序弹出。"""

    def __init__(
        self,
        parse_script: list[str] | None = None,
        judge_script: list[str] | None = None,
        *,
        available: bool = True,
        unavailable_reason: str = "LAYER_UNAVAILABLE: fake",
    ) -> None:
        self._parse = list(parse_script or [])
        self._judge = list(judge_script or [])
        self._available = available
        self._reason = unavailable_reason
        self.parse_calls = 0
        self.judge_calls = 0
        self.last_temperatures: list[float] = []

    @property
    def available(self) -> bool:
        return self._available

    @property
    def unavailable_reason(self) -> str:
        return self._reason

    def last_latency_ms(self) -> int:
        return 12

    def complete(self, messages: list, grammar: str, *, max_tokens: int,
                 temperature: float) -> str | None:
        self.last_temperatures.append(temperature)
        if "intent_ok" in grammar:  # judge rubric grammar
            self.judge_calls += 1
            return self._judge.pop(0) if self._judge else None
        self.parse_calls += 1
        return self._parse.pop(0) if self._parse else None


def judge_payload(intent_ok: float, slot_coverage: float,
                  target_resolvable: float, ambiguity: float) -> str:
    """构造 judge rubric JSON（受约束形态）。"""
    return (
        '{"intent_ok":' + repr(intent_ok) + ',"slot_coverage":' + repr(slot_coverage)
        + ',"target_resolvable":' + repr(target_resolvable)
        + ',"ambiguity":' + repr(ambiguity) + '}'
    )

