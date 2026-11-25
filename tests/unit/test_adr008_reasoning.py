"""ADR-008 S1 模型层测试：Delta 两通道 / ReasoningPolicy 过滤限长 / L0 剥离 / L2 emit。"""
from __future__ import annotations

from packages.agent_core.types import Delta, ModelOutput
from services.orchestrator.reasoning import (
    ReasoningPolicy,
    ReasoningSource,
    ReasoningStage,
    strip_raw_reasoning,
)


def test_delta_two_channels():
    """ADR §5.1：Delta 扩 channel/reasoning_final，默认值保持旧语义。"""
    assert Delta(text="hello").channel == "content"
    assert Delta(text="hello").reasoning_final is False
    r = Delta(text="摘要", channel="reasoning", reasoning_final=True)
    assert r.channel == "reasoning"
    assert r.reasoning_final is True


def test_l1_summary_becomes_reasoning_event():
    """C03：provider summary delta 归一成 L1 reasoning 事件。"""
    policy = ReasoningPolicy()
    events = policy.normalize(
        Delta(text="模型判断这是日历控件", channel="reasoning", reasoning_final=True),
        stage=ReasoningStage.INTENT, run_id="r", session_id="s", seq=1,
    )
    assert len(events) == 1
    e = events[0]
    assert e.source is ReasoningSource.PROVIDER_SUMMARY
    assert e.text == "模型判断这是日历控件"
    assert e.final is True


def test_c04_raw_reasoning_content_never_becomes_l1():
    """raw reasoning_content 只来自 raw 字段，normalize 不产 L1（adapter 边界已丢弃）。"""
    policy = ReasoningPolicy()
    # content 通道永不动，即便文本里含 "reasoning" 字样
    events = policy.normalize(
        Delta(text="thinking about it", channel="content"),
        stage=ReasoningStage.CODE, run_id="r", session_id="s", seq=1,
    )
    assert events == []


def test_c05_pii_in_summary_is_redacted():
    """C05：摘要含手机号 → <redacted:REASONING>，redacted=true。"""
    policy = ReasoningPolicy()
    events = policy.normalize(
        Delta(text="用户手机号是 13812345678", channel="reasoning"),
        stage=ReasoningStage.INTENT, run_id="r", session_id="s", seq=1,
    )
    assert len(events) == 1
    assert events[0].redacted is True
    assert "13812345678" not in events[0].text
    assert events[0].text == "<redacted:REASONING>"


def test_summary_length_cap_truncated():
    """单条 ≤280 截断并置 truncated=true；超限后停止该 run 后续 L1。"""
    policy = ReasoningPolicy()
    events = policy.normalize(
        Delta(text="x" * 300, channel="reasoning"),
        stage=ReasoningStage.SPEC, run_id="r", session_id="s", seq=1,
    )
    assert events[0].truncated is True
    assert len(events[0].text) <= 280
    # 后续再发被抑制
    more = policy.normalize(
        Delta(text="still more", channel="reasoning"),
        stage=ReasoningStage.SPEC, run_id="r", session_id="s", seq=2,
    )
    assert more == []


def test_segment_chars_cap():
    """单段累计 ≤2000 字符。"""
    policy = ReasoningPolicy()
    total = 0
    for i in range(10):
        evs = policy.normalize(
            Delta(text="a" * 250, channel="reasoning"),
            stage=ReasoningStage.CODE, run_id="r2", session_id="s", seq=i,
        )
        if evs:
            total += len(evs[0].text)
    assert total <= 2000


def test_l2_harness_deterministic_event():
    """L2 由 harness 产出（零 LLM），source=HARNESS_DETERMINISTIC。"""
    policy = ReasoningPolicy()
    e = policy.harness(
        text="规格冲突，已询问用户", stage=ReasoningStage.SPEC,
        run_id="r", session_id="s", seq=1,
    )
    assert e.source is ReasoningSource.HARNESS_DETERMINISTIC
    assert e.text == "规格冲突，已询问用户"


def test_strip_raw_reasoning_from_model_output():
    """L0：从 ModelOutput.raw 递归删除 reasoning 字段，不污染落库/成本/trace。"""
    out = ModelOutput(
        content="ok",
        raw={  # type: ignore[arg-type]
            "choices": [{"message": {"content": "ok", "reasoning_content": "SECRET", "reasoning": "SECRET2"}}],
            "reasoning_tokens": 12,
            "nested": {"reasoning_content": "SECRET3", "keep": "yes"},
        },
    )
    clean = strip_raw_reasoning(out)
    raw_str = json_dumps(clean.raw)
    assert "SECRET" not in raw_str
    assert "reasoning" not in raw_str.lower()
    nested = dict(clean.raw)["nested"]
    assert isinstance(nested, dict) and nested["keep"] == "yes"
    original_nested = dict(out.raw)["nested"]
    assert isinstance(original_nested, dict) and original_nested["keep"] == "yes"  # 原对象不改


def json_dumps(value: object) -> str:
    import json
    return json.dumps(value, ensure_ascii=False)
