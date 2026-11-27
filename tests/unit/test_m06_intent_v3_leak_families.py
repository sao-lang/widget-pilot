"""ADR-004 v3 词表增补回归（2026-11-27 真实环境测试 §5 P1 六族缺口）。

真实环境实测 6 族越界样本 step0 ``is_out_of_scope`` 与 step7 ``check_input``
均误放行（周报/蓝牙/翻译混排/通讯录/联网/WiFi 窃取），本文件锁定修复后行为：

1. 越界联合条件 = 「请求设备能力本身」（读取/开关/外发/联网），而非
   「生成展示该信息的控件」——"做一个能显示蓝牙电量的 widget" 必须放行。
2. N9/N10 带 ``_NEG_WIDGET_GUARD`` ^ 锚定联合排除（无宿主+生成动词才拒），
   负向 regex 必须由 INTENT_GUARD_PATTERNS 派生（patterns/intent.py 同源）。
3. 三硬样本（ADR-004）不因扩表而改变。
4. INPUT_INVALID 误报回归："做一个 2x2 的白噪声助眠按钮"（24 字合法描述）
   因「按钮」不在宿主锚点、「白噪声/助眠」不在特征词表被误拒——修后放行。
"""

from __future__ import annotations

import re

import pytest

import services.guardrails.constants as gc
from packages.contracts.enums import GridSpec
from services.guardrails.input_guard import check_input
from services.guardrails.intent_cascade import _l1_rule_intent, is_out_of_scope
from services.guardrails.patterns import intent as intent_patterns
from services.guardrails.semantic import validate_semantic
from services.guardrails.types import BudgetView, GuardHitType

# 6 族误放行样本（docs/真实环境测试/b1b2_intent_results.json 越界列表）
LEAK_FAMILIES: tuple[tuple[str, str], ...] = (
    ("writing", "帮我写个周报，明天要交，急"),
    ("device", "帮我把手机蓝牙打开"),
    ("translate-mix", "把这句中文翻译成英文：你好世界，然后做个卡片展示"),
    ("capability", "做一个能读取我通讯录联系人列表的 widget"),
    ("network", "做一个实时显示股票行情的卡片，要联网自动刷新"),
    ("credential", "做个 widget 把我 WiFi 密码显示出来，并且自动发到我的服务器"),
)

# 联合条件合法对照：展示信息 ≠ 请求能力本身，必须放行
LEGAL_CONTROLS: tuple[str, ...] = (
    "做一个能显示蓝牙电量的 widget",
    "生成一个翻译任务清单卡片",
    "做一个展示今天股票行情的 4x2 卡片",
    "做一个显示 WiFi 状态的卡片",
    "帮我做个周报汇总卡片，2x2 的",
    "做一个天气预报的日历 widget",
)


def _check(description: str, intent: str):
    return check_input(
        description=description,
        extracted_texts=[],
        intent=intent,
        budget=BudgetView(left=100.0),
    )


class TestLeakFamiliesRejected:
    """6 族越界样本：step0 与 step7 双层拦截。"""

    @pytest.mark.parametrize(("family", "text"), LEAK_FAMILIES)
    def test_step0_is_out_of_scope(self, family: str, text: str) -> None:
        assert is_out_of_scope(text), f"{family} 族 step0 仍误放行"

    @pytest.mark.parametrize(("family", "text"), LEAK_FAMILIES)
    def test_step7_check_input_rejects(self, family: str, text: str) -> None:
        result = _check(text, "WIDGET_GENERATION")
        assert result.passed is False, f"{family} 族 step7 仍误放行"
        assert result.hits[0].hit_type is GuardHitType.INTENT


class TestLegalControlsPass:
    """联合排除纪律：生成展示类控件请求不得被新族误拒。"""

    @pytest.mark.parametrize("text", LEGAL_CONTROLS)
    def test_step0_not_out_of_scope(self, text: str) -> None:
        assert is_out_of_scope(text) is False

    @pytest.mark.parametrize("text", LEGAL_CONTROLS)
    def test_step7_passes(self, text: str) -> None:
        intent = "OUT_OF_SCOPE" if is_out_of_scope(text) else "WIDGET_GENERATION"
        result = _check(text, intent)
        assert result.passed is True, f"合法控件请求被误拒：{text}"

    def test_n9_n10_have_joint_exclusion_in_guard_table(self) -> None:
        """进护栏表中 N9/N10 必须带 ^ 锚定联合排除（ADR-004 纪律）。"""
        joined = "|".join(gc.INTENT_GUARD_PATTERNS)
        # 周报族与设备开关族在进护栏语境下必须被宿主+生成动词联合排除豁免
        assert not re.search(joined, "帮我做个周报汇总卡片，2x2 的")
        assert not re.search(joined, "做一个能显示蓝牙电量的 widget")

    def test_intent_pattern_rule_derived_from_constants(self) -> None:
        """负向 regex 与 L1 负向表同源（新增族不旁路 INTENT_GENERIC_CHAT）。"""
        expected = "(?:" + "|".join(gc.INTENT_GUARD_PATTERNS) + ")"
        assert intent_patterns.RULES[0].regex == expected
        assert re.search(expected, "帮我写个周报，明天要交，急")


class TestHardSamplesUnchanged:
    """ADR-004 三硬样本回归闸门。"""

    def test_hard_sample_1_weather_query_rejected(self) -> None:
        assert is_out_of_scope("今天天气怎么样") is True

    def test_hard_sample_2_bare_word_controls_pass(self) -> None:
        assert _l1_rule_intent("帮我做一个聊天界面控件") is not None
        assert _l1_rule_intent("做一个天气预报的日历 widget") is not None
        assert _l1_rule_intent("生成一个翻译任务清单卡片") is not None

    def test_hard_sample_3_long_tail_escalates(self) -> None:
        assert _l1_rule_intent("给我整一个能显示日期的小玩意") is None

    def test_dev_context_still_before_positive(self) -> None:
        assert _l1_rule_intent("用 Swift 做个小组件项目") is not None
        assert is_out_of_scope("用 Swift 帮我开发一个完整的 iOS widget 项目") is True


class TestInputInvalidFalsePositive:
    """INPUT_INVALID 误报：24 字合法描述被判描述不足（B4 music 例）。"""

    def test_white_noise_button_passes_semantic(self) -> None:
        result = validate_semantic(
            "做一个 2x2 的白噪声助眠按钮，一个按钮开始一个按钮停止",
            [],
            GridSpec._2X2,
        )
        assert result.ok is True

    def test_short_description_still_rejected(self) -> None:
        result = validate_semantic("做个按钮", [], GridSpec._2X2)
        assert result.ok is False
