"""ADR-032 决策8：解析管线追踪节点 span 发射断言（unit，FakeTracer 注入）。

覆盖：COMPLEXITY_ROUTE / KEYWORD_PARSE / DB_ENRICH / CLARIFY / LOCAL_PARSE /
LOCAL_JUDGE / RETRY / MAIN_LLM_FALLBACK 全部节点在对应路径下必须落 span；
失败/降级也有终态 span 与 reason_code。
"""
from __future__ import annotations

from typing import Self, cast

from packages.agent_core.types import JsonObject, JsonValue
from services.deterministic.channel import TargetStore
from services.guardrails.interpreter.local_slm import LocalSlmInterpreter
from services.guardrails.interpreter.router import InterpreterRouter
from services.guardrails.interpreter.rule import RuleInterpreter


class _FakeSpan:
    def __init__(self, sink: list[tuple[str, JsonObject]], name: str,
                 attrs: JsonObject) -> None:
        self._sink, self._name, self._attrs = sink, name, attrs

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._sink.append((self._name, dict(self._attrs)))

    def set_attribute(self, key: str, value: object) -> None:
        self._attrs[key] = cast(JsonValue, value)


def make_fake_tracer(sink: list[tuple[str, JsonObject]]):
    """span 工厂替身：记录 (node, attrs)。"""
    def factory(node: str, session_id: str = "", **attrs: object):
        return _FakeSpan(sink, node, cast(JsonObject, dict(attrs)))
    return factory


def test_router_emits_complexity_and_keyword_spans() -> None:
    """SIMPLE 路径：COMPLEXITY_ROUTE + KEYWORD_PARSE 双 span 必落。"""
    sink: list[tuple[str, JsonObject]] = []
    router = InterpreterRouter(
        rule=RuleInterpreter(), slm=None, span_factory=make_fake_tracer(sink),
    )
    router.interpret("桌面上加个 2x2 显示今天日期的卡片", (), {"session_id": "s1"})
    nodes = [name for name, _ in sink]
    assert "COMPLEXITY_ROUTE" in nodes
    assert "KEYWORD_PARSE" in nodes
    cr = next(attrs for name, attrs in sink if name == "COMPLEXITY_ROUTE")
    assert cr["route"] == "SIMPLE_PATH"
    kp = next(attrs for name, attrs in sink if name == "KEYWORD_PARSE")
    assert kp["hit"] is True and kp["intent"] == "WIDGET_GENERATION"


def test_router_emits_local_judge_and_retry_spans() -> None:
    """LOCAL 路径：LOCAL_PARSE + LOCAL_JUDGE 必落；重试路径 RETRY span 必落。"""
    from tests.support.slm import FakeSlmBackend, judge_payload

    good = ('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"content":"日期"},'
            '"missing_slots":["grid"]}],"slots":{"content":"日期"},'
            '"missing_slots":["grid"]}')
    sink: list[tuple[str, JsonObject]] = []
    router = InterpreterRouter(
        rule=RuleInterpreter(),
        slm=LocalSlmInterpreter(backend=FakeSlmBackend(
            parse_script=[good, good],
            judge_script=[judge_payload(0.6, 0.6, 0.7, 0.3),
                          judge_payload(1.0, 0.9, 1.0, 0.0)],
        )),
        span_factory=make_fake_tracer(sink),
    )
    router.interpret("帮我在桌面做个显示日期的小组件", (), {"session_id": "s1"})
    nodes = [name for name, _ in sink]
    assert "LOCAL_PARSE" in nodes
    assert "LOCAL_JUDGE" in nodes
    assert "RETRY" in nodes
    retry = next(attrs for name, attrs in sink if name == "RETRY")
    assert retry["attempt"] == 1
    assert retry["prev_score"] is not None and retry["new_score"] is not None
    judge = next(attrs for name, attrs in sink if name == "LOCAL_JUDGE")
    assert "score" in judge and "dims" in judge


def test_router_unavailable_emits_terminal_local_parse_span() -> None:
    """SLM 不可用：LOCAL_PARSE 终态 span（status=unavailable + reason）必落。"""
    from tests.support.slm import FakeSlmBackend

    sink: list[tuple[str, JsonObject]] = []
    router = InterpreterRouter(
        rule=RuleInterpreter(),
        slm=LocalSlmInterpreter(backend=FakeSlmBackend(available=False)),
        span_factory=make_fake_tracer(sink),
    )
    result = router.interpret("帮我在桌面做个显示日期的小组件", (), {"session_id": "s1"})
    nodes = [name for name, _ in sink]
    assert "LOCAL_PARSE" in nodes
    lp = next(attrs for name, attrs in sink if name == "LOCAL_PARSE")
    assert lp["status"] == "unavailable" and lp["reason"]
    assert result.kind == "fallback" and "parse_degraded" in result.evidence


def test_channel_emits_clarify_db_enrich_and_fallback_spans() -> None:
    """通道：CLARIFY（取消/缺槽）/DB_ENRICH（目标定位）/MAIN_LLM_FALLBACK 必落。"""
    from services.deterministic.channel import run_deterministic

    sink: list[tuple[str, JsonObject]] = []

    class _EmptyStore:
        def list_by_session(self, user_id: str, session_id: str, grid, limit: int):
            return []

    # 取消 → CLARIFY
    run_deterministic(
        "把桌面上的旧卡片取消掉", user_id="u1", session_id="s1",
        trace_span=make_fake_tracer(sink),
    )
    assert "CLARIFY" in [name for name, _ in sink]

    # 两路失败 → MAIN_LLM_FALLBACK（终态 + reason_code）
    run_deterministic(
        "随便说点什么吧", user_id="u1", session_id="s1",
        trace_span=make_fake_tracer(sink),
    )
    fallback = [attrs for name, attrs in sink if name == "MAIN_LLM_FALLBACK"]
    assert fallback and fallback[-1]["failure_category"]

    # 修改族 + 空 bundle store → DB_ENRICH + CLARIFY
    run_deterministic(
        "把那个日历改一下", user_id="u1", session_id="s1",
        target_store=cast(TargetStore, _EmptyStore()),
        trace_span=make_fake_tracer(sink),
    )
    nodes = [name for name, _ in sink]
    assert "DB_ENRICH" in nodes
    db = [attrs for name, attrs in sink if name == "DB_ENRICH"]
    assert any(a.get("source") == "bundle_list" for a in db)
