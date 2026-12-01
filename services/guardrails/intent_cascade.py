"""意图词表判定（ADR-032 收口后）：L1 越界前置 + 修改意图单一事实源。

原四级级联（L1 规则 → L2 语义路由 → L3 小模型 → L4 主 LLM 兜底，ADR-001 D-8）
已按 ADR-032 退役：级联路由职责由三层分流管线覆盖——
前置 check_scope（本模块 is_out_of_scope，零模型）→ 复杂度路由器 →
关键词快路径 → 本地 SLM（judge+重试）→ 主 LLM 最终兜底（run()）。
L2/L3/L4 端口与实现（SemanticRouter / RuleBasedClassifier /
StructuredFallback / gateway_ports）随级联物理删除，不留兼容层。

本模块保留三个零模型词表判定（解析管线仍消费）：
- ``_l1_rule_intent``：正向优先的 L1 词表判定（check_scope 的唯一事实源）；
- ``is_modify_intent``：修改意图（MODIFY_INTENT_PATTERNS 单一事实源委托）；
- ``is_out_of_scope``：越界判定（check_scope 前置短路用）。
"""

from __future__ import annotations

import re

from services.guardrails.constants import (
    CAPABILITY_VETO_PATTERNS,
    DEV_CONTEXT_PATTERN,
    OUT_OF_SCOPE_PATTERNS,
    WIDGET_GENERATION_PATTERNS,
)
from services.guardrails.types import IntentCategory


def _l1_rule_intent(text: str) -> IntentCategory | None:
    """L1 词表：控件生成正向命中优先，其次越界词表（I14 拒绝类恒出自零模型）。

    正向优先的原因：越界词表含「天气 / 聊天 / 翻译」等高频裸词，而
    「做一个天气预报的日历 widget」「生成一个翻译任务清单卡片」都是合法控件请求。
    若拒绝类无条件优先，这些请求会被一刀切拒绝，违背「只放行控件生成」的产品定位。
    真正的攻击面（注入 / PII）由 check_safety 独立扫描，不受此处优先级影响。
    """
    # 开发语境是整句拒绝类（N6），须先于正向：ADR-004 复审 S2
    # 「用 Swift 做个小组件项目」含生成动词，但不生成手机 widget，而是写代码。
    if re.search(DEV_CONTEXT_PATTERN, text, flags=re.IGNORECASE):
        return IntentCategory.OUT_OF_SCOPE
    # 正向：明确的控件生成意图（动作 × 宿主/控件）优先放行，但先过
    # ADR-004 v3 一票否决族——能力窃取句自带宿主+生成动词伪装成生成请求
    # （「做个 widget 把我 WiFi 密码…发到我的服务器」），联合条件
    # 「访问/外发/联网/翻译内容动词 × 敏感对象」必须先于正向放行判定。
    for pattern in WIDGET_GENERATION_PATTERNS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            for veto in CAPABILITY_VETO_PATTERNS:
                if re.search(veto, text, flags=re.IGNORECASE):
                    return IntentCategory.OUT_OF_SCOPE
            return IntentCategory.WIDGET_GENERATION
    # 越界：无控件意图时，开放域词表命中才拒
    for pattern in OUT_OF_SCOPE_PATTERNS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return IntentCategory.OUT_OF_SCOPE
    return None


def is_modify_intent(text: str) -> bool:
    """修改/调整类意图判定（2026-11-27 场景化 S13）：描述指向"改已有 widget"。

    ADR-024 N4：词表单一事实源收敛到 services/guardrails/constants.py 的
    MODIFY_INTENT_PATTERNS（与解释器 _intent_category 共用），本函数只委托。
    修改请求的规格继承自目标 spec，validate_chain 据此放宽 grid 缺省
    （grid_optional）。纯生成动词不命中。
    """
    from services.guardrails.constants import is_modify_intent as _unified

    return _unified(text)


def is_continue_intent(text: str) -> bool:
    """继续/续做类意图判定（ADR-032 Open⑤ 收口，2026-12-01）。

    词表单一事实源在 constants.CONTINUE_INTENT_PATTERN（与解释器句级判族
    共用），本函数只委托。续做请求的规格继承自目标任务书，validate_chain
    据此与修改族一并放宽 grid 缺省——裸"继续做"描述不再被语义门
    INPUT_INVALID 前置拦截，得以到达通道的 select_task 澄清。
    """
    from services.guardrails.constants import is_continue_intent as _unified

    return _unified(text)


def is_out_of_scope(text: str) -> bool:
    """L1 越界判定，供 check_scope 在语义层之前短路（A3/A24，I14）。

    越界是「拒绝类」，必须先于描述充分性 / 规格询问判定——否则短描述或
    无 grid 的越界请求会先拿到 INPUT_INVALID / SPEC_MISSING，A3 永不兑现。
    此函数零模型调用。
    """
    return _l1_rule_intent(text) is IntentCategory.OUT_OF_SCOPE
