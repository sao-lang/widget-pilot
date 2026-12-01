"""前置校验（ADR-032 决策2）：check_safety + check_scope → REJECT。

前置校验只有两部分，先于复杂度路由器与一切解析：
- ``check_safety()``：注入/PII（规则注册表）/敏感词/危险调用/预算——安全红线，
  命中即 REJECT，不进任何模型（I1/I14）。
- ``check_scope()``：越界能力边界（``is_out_of_scope_text`` 单一事实源）——
  拒绝类恒出自零模型前置，绝不进任何模型（I14）。

除此之外**不前置任何语义结论**：混排/教程/否定/条件/比较不再有专用校验
（旧 ``classify_intent_mix`` 与 INTENT 白名单/正向豁免分支按 ADR-032 删除，
不迁移）；混排、教程等自然导致复杂度路由器三维中至少一维不满足，走
LOCAL_MODEL_PATH 由通用意图+槽位解析自然产出 CLARIFY/OUT_OF_SCOPE/意图族。
"""

from __future__ import annotations

from services.guardrails.dangerous_call import detect_dangerous_calls
from services.guardrails.rule_registry import default_registry, scan
from services.guardrails.sensitive import (
    SensitiveWordDetector,
    default_sensitive_detector,
)
from services.guardrails.types import (
    BudgetView,
    GuardHitType,
    GuardResult,
    HitDecision,
    InputGuardHit,
)

_BUDGET_RULE_ID = "BUDGET_EXHAUSTED"
_SCOPE_RULE_ID = "INTENT_OUT_OF_SCOPE"


def check_safety(
    description: str,
    extracted_texts: list[str],
    budget: BudgetView,
    sensitive_detector: SensitiveWordDetector | None = None,
) -> GuardResult:
    """安全红线前置（ADR-032 决策2）：注入/PII → 敏感词 → 危险调用 → 预算。

    Args:
        description: 用户描述。
        extracted_texts: 附件 / 检索片段的提取文本（按不可信数据扫描）。
        budget: M11 预算余量视图。
        sensitive_detector: 敏感词检测器；None 用进程级默认实现。

    Returns:
        GuardResult；任一命中即 passed=False 且 short_circuit=True。
        注册表 INTENT 类命中（N 族词表）不在此判定——越界语义统一由
        ``check_scope`` 与解析路径产出，本函数只看安全四类 + 预算。
    """
    joined = "\n".join([description, *extracted_texts])
    # 注入/PII 走规则注册表（INTENT 类命中属越界语义，不属安全红线，跳过）
    rule_hits = [
        h for h in scan(joined, default_registry())
        if h.hit_type is not GuardHitType.INTENT
    ]
    if rule_hits:
        return GuardResult(passed=False, hits=tuple(rule_hits), short_circuit=True)

    detector = sensitive_detector or default_sensitive_detector()
    sensitive = detector.scan(joined)
    if sensitive is not None:
        return GuardResult(
            passed=False,
            hits=(detector.to_guard_hit(sensitive),),
            short_circuit=True,
        )

    # ADR-010 §3：危险接口 / 高危设备 API / 危险动作（词表 + 形状层，零模型）。
    # 命中按 INJECTION 类型留证（未授权调用指令语义），不新增 ReasonCode。
    danger = detect_dangerous_calls(description, extracted_texts=tuple(extracted_texts))
    if danger.hit:
        hit = InputGuardHit(
            hit_type=GuardHitType.INJECTION,
            rule_id="DANGEROUS_CALL",
            judgement="危险接口/高危设备 API/危险动作：" + ";".join(danger.violations),
            excerpt=description[:80],
            decision=HitDecision.REJECT,
        )
        return GuardResult(passed=False, hits=(hit,), short_circuit=True)

    # 预算前置：余量 ≤ 0 确定性中断（不进模型、不自动重试）
    if budget.left <= 0:
        hit = InputGuardHit(
            hit_type=GuardHitType.BUDGET,
            rule_id=_BUDGET_RULE_ID,
            judgement="预算余量触顶，提交时确定性中断",
            excerpt="",
            decision=HitDecision.REJECT,
        )
        return GuardResult(passed=False, hits=(hit,), short_circuit=True)

    return GuardResult(passed=True)


def check_scope(description: str) -> GuardResult:
    """越界能力边界前置（ADR-032 决策2/决策7）：L1 词表单一事实源。

    ``intent_cascade.is_out_of_scope``（正向优先 + 能力否决族一票否决）：
    拒绝类恒出自零模型前置（I14）；教程/混排等"简易解析不出来"的形态不在此
    前置拒绝（正向优先放行），语义由解析路径自然产出——教程尾不误伤硬样本。
    """
    from services.guardrails.intent_cascade import is_out_of_scope

    if not is_out_of_scope(description):
        return GuardResult(passed=True)
    hit = InputGuardHit(
        hit_type=GuardHitType.INTENT,
        rule_id=_SCOPE_RULE_ID,
        judgement="非控件生成意图，越界能力边界前置拒绝（check_scope）",
        excerpt=description[:80],
        decision=HitDecision.REJECT,
    )
    return GuardResult(passed=False, hits=(hit,), short_circuit=True)
