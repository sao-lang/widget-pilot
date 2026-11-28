"""规则词表金样本回归（ADR-025 词表优化护航）：语料族判准确率下限锁定。

词表是最高频被改的文件——每次增删动词必须跑本文件，防止泛动词误判
（ADR-022 教训）或漏判回潮。基线：102/103（J07「撤销刚才的修改」语义
歧义，双允许）。
"""
from __future__ import annotations

import json
from pathlib import Path

from services.guardrails.interpreter.rule import _intent_category

CORPUS = Path(__file__).resolve().parents[2] / "docs/samples/widget-description-corpus.json"
INTENT_MAP = {
    "create": "WIDGET_GENERATION",
    "modify": "WIDGET_MODIFY",
    "delete": "WIDGET_CANCEL",
}
# 语义歧义样本：任一族判都可接受（人工裁定登记）
AMBIGUOUS_ALLOW = {"J07": {"WIDGET_MODIFY", "WIDGET_CANCEL"}}
ACCURACY_FLOOR = 0.95


def test_corpus_intent_family_accuracy_floor() -> None:
    """族判准确率 ≥ 95%（当前基线 102/103=99%）；误判样本逐条列出。"""
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    total, ok, wrong = 0, 0, []
    for s in corpus["samples"]:
        expected = INTENT_MAP.get(s["components"]["intent"])
        if expected is None:
            continue  # clarify_answer / out_of_scope 不在 rule 意图族
        total += 1
        got = _intent_category(s["text"])
        sid = s["id"]
        if got == expected or got in AMBIGUOUS_ALLOW.get(sid, set()):
            ok += 1
        else:
            wrong.append(f"{sid}: {s['text'][:30]} 期望 {expected} 实得 {got}")
    rate = ok / total
    assert rate >= ACCURACY_FLOOR, (
        f"族判准确率 {rate:.0%} 低于下限 {ACCURACY_FLOOR:.0%}；误判:\n" + "\n".join(wrong)
    )


def test_golden_modify_and_cancel_families_stable() -> None:
    """关键长尾句式族判逐条锁定（词表优化的直接验收面）。"""
    golden = [
        ("把那个时钟的整体风格调得更清新好看些", "WIDGET_MODIFY"),
        ("给天气卡片换一个清爽的背景色调，别太大", "WIDGET_MODIFY"),
        ("把日程卡片做得更精美一些，配色走高级灰", "WIDGET_MODIFY"),
        ("在刚才的卡片里再加个显示电量的小格", "WIDGET_MODIFY"),
        ("显示天气的那个卡片改用这个 CSV 数据源", "WIDGET_MODIFY"),
        ("先别做了，改天再说", "WIDGET_CANCEL"),
        ("撤销刚才的修改", "WIDGET_CANCEL"),
        ("取消，不要这个天气卡片了", "WIDGET_CANCEL"),
        ("先不做了，暂时不需要这个待办清单", "WIDGET_CANCEL"),
        ("桌面上放一个 4x2 的世界时钟", "WIDGET_GENERATION"),
        ("做一个 2x2 时钟控件，显示真实当前时间到秒", "WIDGET_GENERATION"),
    ]
    for desc, expected in golden:
        assert _intent_category(desc) == expected, desc
