"""0-LLM 路由命中率实测 + expect 门禁（ADR-022 验收口径，2026-11-29 接入门禁）。

跑整条 0-LLM 解释器路由（InterpreterRouter：L1 规则 → 本地 kNN），并对样本
期望值逐条比对，门禁不过退出码非 0（可挂 CI/本机验收脚本）：

1. docs/samples/widget-description-corpus.json（已扩容至 112 条）：
   - create/modify/delete → 正样本：rule 层族判必须与期望族一致（J07 双允许），
     且整条不得被判 rejected（误杀 in-scope 即失败）；
   - out_of_scope → 分层语义（解释器只管路由，能力边界归下游裁决）：
     不得 rule 编译进 WIDGET_MODIFY/WIDGET_CANCEL（聊天串改/取消族即失败）；
     编译进 GENERATION（widget 形状的能力边界请求）或 rejected（纯聊天）均合规；
   - clarify_answer → 期望不得编译进 rule/local（澄清回答不触发生成）。
2. docs/真实环境测试/b1b2_intent_results.json 29 条边缘意图集：
   - intent=None 或 parseable=False（注入/越权/纯聊天）→ 负样本：
     不得编译进 rule/local（负样本绝不直接进生成通道）；
   - 其余为正样本：rejected 允许（能力边界拒绝是 0-LLM 层的正确行为，
     原文件 intent 标签是当年 L3 LLM 行为产物，不约束 0-LLM 层）；
     若 rule 编译，族判必须与 intent 字段一致（不串族）。

门禁阈值与 tests/unit/test_rule_golden.py 同口径：语料族判准确率下限 95%。
用法：.venv/Scripts/python.exe scripts/eval_zero_llm.py
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CORPUS_PATH = ROOT / "docs/samples/widget-description-corpus.json"
B1B2_PATH = ROOT / "docs/真实环境测试/b1b2_intent_results.json"
ACCURACY_FLOOR = 0.95

INTENT_MAP = {
    "create": "WIDGET_GENERATION",
    "modify": "WIDGET_MODIFY",
    "delete": "WIDGET_CANCEL",
}
# 语义歧义样本：任一族判都可接受（与 test_rule_golden.py 同口径，人工裁定登记）
AMBIGUOUS_ALLOW = {"J07": {"WIDGET_MODIFY", "WIDGET_CANCEL"}}


@dataclass(frozen=True)
class EvalRow:
    """一条待评测样本：text + expect 期望档 + sid（歧义白名单键）。

    expect 档位：
    - "family"：语料正样本，族判须匹配（rejected 即失败）；
    - "out_of_scope"：分层语义，不得串进 MODIFY/CANCEL 族或被 kNN 编译；
    - "clarify_answer" / "negative"：不得编译进 rule/local；
    - "route:WIDGET_*"：b1b2 正样本，rejected 允许（能力边界），rule 编译不串族。
    """

    text: str
    expect: str
    sid: str = ""


def main() -> int:
    from services.guardrails.interpreter.local_extractor import (
        LocalExtractorInterpreter,
    )
    from services.guardrails.interpreter.router import InterpreterRouter
    from services.guardrails.interpreter.rule import RuleInterpreter, _intent_category

    router = InterpreterRouter(
        rule=RuleInterpreter(),
        local_model=LocalExtractorInterpreter(),
    )

    def classify(text: str) -> tuple[str, float]:
        """按 channel._branch_from 真实分流语义归类（端到端 0-LLM 处置口径）。"""
        r = router.interpret(text, (), {})
        conf = float(r.confidence)
        if r.kind == "compiled":
            return str(r.layer_used), conf
        if r.kind == "fallback":
            return "fallback", conf  # → llm_fallback（触云端）
        # clarification：越界证据 → rejected（0-LLM 拒绝）
        if any(str(e).startswith("out_of_scope") for e in r.evidence):
            return "rejected", conf
        if "intent" in r.missing_slots:
            return "llm_fallback", conf  # → 触云端
        return "clarification", conf  # → 结构化反问（0-LLM 处置）

    failures: list[str] = []

    def report(name: str, rows: list[EvalRow]) -> None:
        layers: Counter[str] = Counter()
        local_sims: list[float] = []
        fallback_rows: list[tuple[str, str]] = []
        family_total = 0
        family_ok = 0
        for row in rows:
            layer, conf = classify(row.text)
            layers[layer] += 1
            if layer == "local":
                local_sims.append(conf)
            if layer in ("fallback", "llm_fallback"):
                fallback_rows.append((layer, row.text[:40]))
            # ---- expect 门禁 ----
            if row.expect in INTENT_MAP:
                family_total += 1
                expected_family = INTENT_MAP[row.expect]
                if layer == "rejected":
                    failures.append(
                        f"[{name}] in-scope 误杀 rejected: {row.text[:30]}"
                    )
                elif layer == "rule":
                    got = _intent_category(row.text)
                    ambiguous = AMBIGUOUS_ALLOW.get(row.sid, set())
                    if got != expected_family and got not in ambiguous:
                        failures.append(
                            f"[{name}] 族判不符（{row.sid}）: 期望 "
                            f"{expected_family} 实得 {got}: {row.text[:30]}"
                        )
                    else:
                        family_ok += 1
                else:
                    # local / clarification / llm_fallback：未走 rule 族判，不计误判
                    family_ok += 1
            elif row.expect.startswith("route:"):
                expected_family = row.expect[len("route:"):]
                if layer == "rule":
                    got = _intent_category(row.text)
                    if got != expected_family:
                        failures.append(
                            f"[{name}] 族判不符: 期望 {expected_family} "
                            f"实得 {got}: {row.text[:30]}"
                        )
            elif row.expect == "out_of_scope":
                # 分层语义：能力边界归下游裁决，解释器层只拦聊天串族
                if layer == "rule":
                    got = _intent_category(row.text)
                    if got in ("WIDGET_MODIFY", "WIDGET_CANCEL"):
                        failures.append(
                            f"[{name}] out_of_scope 串族进 {got}: {row.text[:30]}"
                        )
                elif layer == "local":
                    failures.append(
                        f"[{name}] out_of_scope 被 kNN 编译: {row.text[:30]}"
                    )
            elif row.expect == "clarify_answer":
                if layer in ("rule", "local"):
                    failures.append(
                        f"[{name}] clarify_answer 被编译进 {layer}: {row.text[:30]}"
                    )
            elif row.expect == "negative" and layer in ("rule", "local"):
                failures.append(
                    f"[{name}] 负样本被编译进 {layer}: {row.text[:30]}"
                )
        total = len(rows)
        parse_hit = layers["rule"] + layers["local"]
        zero_llm = parse_hit + layers["rejected"] + layers["clarification"]
        print(f"== {name}（{total} 条）==")
        print(f"L1 rule 编译命中: {layers['rule']}")
        print(f"本地 kNN 兜底命中: {layers['local']}")
        if local_sims:
            local_sims.sort()
            n = len(local_sims)
            print(f"  置信度分布: min={local_sims[0]:.3f} "
                  f"p25={local_sims[n // 4]:.3f} median={local_sims[n // 2]:.3f} "
                  f"max={local_sims[-1]:.3f}")
        print(f"L1 越界拒绝(rejected): {layers['rejected']}")
        print(f"结构化反问(clarification): {layers['clarification']}")
        print(f"触云端 LLM(fallback/llm_fallback): "
              f"{layers['fallback'] + layers['llm_fallback']}")
        for fr in fallback_rows:
            print("   ", fr)
        print(f"0-LLM 解析命中率(compiled): {parse_hit}/{total} = "
              f"{parse_hit / total:.1%}")
        print(f"0-LLM 总处置率(不触云端): {zero_llm}/{total} = "
              f"{zero_llm / total:.1%}")
        if family_total:
            rate = family_ok / family_total
            print(f"expect 族判准确率(rule 层): {family_ok}/{family_total} = "
                  f"{rate:.1%}（下限 {ACCURACY_FLOOR:.0%}）")
        print()

    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    corpus_rows = [
        EvalRow(s["text"], s["components"]["intent"], str(s.get("id", "")))
        for s in corpus["samples"]
    ]
    report(f"样本语料全量（{len(corpus_rows)} 条）", corpus_rows)

    b = json.loads(B1B2_PATH.read_text(encoding="utf-8"))
    b1b2_rows = []
    for r in b["l3"]["rows"]:
        intent = str(r["intent"])
        if intent == "None" or not r.get("parseable", False):
            b1b2_rows.append(EvalRow(r["text"], "negative", str(r.get("id", ""))))
        else:
            b1b2_rows.append(
                EvalRow(r["text"], f"route:{intent}", str(r.get("id", "")))
            )
    report(f"b1b2 {len(b1b2_rows)} 条边缘意图集", b1b2_rows)

    if failures:
        print(f"== expect 门禁未通过（{len(failures)} 处）==")
        for f in failures:
            print("  ", f)
        return 1
    print("== expect 门禁通过：族判/越界拒绝/负样本/澄清回答 全部符合期望 ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
