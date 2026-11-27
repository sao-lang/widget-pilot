"""0-LLM 路由命中率实测（ADR-022 验收口径）。

跑整条 0-LLM 解释器路由（InterpreterRouter：L1 规则 → 本地 kNN）：
1. docs/samples/widget-description-corpus.json 66 条全量；
2. docs/真实环境测试/b1b2_intent_results.json 29 条边缘意图集。

用法：.venv/Scripts/python.exe scripts/eval_zero_llm.py
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    from services.guardrails.interpreter.local_model import LocalModelInterpreter
    from services.guardrails.interpreter.router import InterpreterRouter
    from services.guardrails.interpreter.rule import RuleInterpreter

    router = InterpreterRouter(
        rule=RuleInterpreter(),
        local_model=LocalModelInterpreter(),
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

    def report(name: str, texts: list[tuple[str, str]]) -> None:
        layers: Counter[str] = Counter()
        local_sims: list[float] = []
        fallback_rows: list[tuple[str, str]] = []
        for text, expect in texts:
            layer, conf = classify(text)
            layers[layer] += 1
            if layer == "local":
                local_sims.append(conf)
            if layer in ("fallback", "llm_fallback"):
                fallback_rows.append((layer, text[:40]))
        total = len(texts)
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
        print(f"触云端 LLM(fallback/llm_fallback): {layers['fallback'] + layers['llm_fallback']}")
        for row in fallback_rows:
            print("   ", row)
        print(f"0-LLM 解析命中率(compiled): {parse_hit}/{total} = {parse_hit / total:.1%}")
        print(f"0-LLM 总处置率(不触云端): {zero_llm}/{total} = {zero_llm / total:.1%}")
        print()

    corpus = json.loads((ROOT / "docs/samples/widget-description-corpus.json")
                        .read_text(encoding="utf-8"))
    report("66 条样本语料全量",
           [(s["text"], s["components"]["intent"]) for s in corpus["samples"]])

    b = json.loads((ROOT / "docs/真实环境测试/b1b2_intent_results.json")
                   .read_text(encoding="utf-8"))
    rows = b["l3"]["rows"]
    report("b1b2 29 条边缘意图集",
           [(r["text"], str(r["intent"])) for r in rows])
    return 0


if __name__ == "__main__":
    sys.exit(main())
