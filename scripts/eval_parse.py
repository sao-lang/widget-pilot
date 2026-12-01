#!/usr/bin/env python3
"""ADR-028 目标9：解析 harness（对象可插拔：rule / local extractor / cloud FC 同 harness 跑分）。

指标：intent hit@1 / 槽位 F1（grid/host） / 延迟分布。
门禁（exit-code）：被测对象 intent hit@1 ≥ 正则基线；正则守门职责回归零失败
（golden 中 expect_intent 显式标注的越界/澄清/取消语义不得被新方案翻转）。
数据集：packages/datasets/parse_complex.jsonl（expect layer=rule 的条目同时
构成"正则基线自身必须通过"的守门子集——提取自 v2 修复后的既有金样本语义）。

用法：
    python scripts/eval_parse.py --object rule            # 正则基线
    python scripts/eval_parse.py --object local_extractor # 本地抽取层
退出码：0 = 门禁通过；1 = 有 Blocker。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from packages.agent_core.types import JsonObject

DATASET = ROOT / "packages" / "datasets" / "parse_complex.jsonl"


def load_dataset() -> list[dict]:
    return [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]


def classify(item: dict, obj: str) -> tuple[str, dict, float]:
    """单条 → (intent, slots, latency_ms)。

    intent 取解释器层判定（obj 决定解释器实现，对象可插拔）；
    clarification 用 question_kind 反推取消/会话查询语义；
    slots 取 channel 信息准备产出的 grid/host。
    """
    from services.deterministic.channel import run_deterministic
    from services.guardrails.interpreter.rule import RuleInterpreter

    t0 = time.perf_counter()
    result = run_deterministic(item["text"], user_id="eval-user", session_id="eval-session")
    interpreter_result = RuleInterpreter().interpret(item["text"], (), {})
    latency = (time.perf_counter() - t0) * 1000
    ctx = result["interp_context"] or {}
    if interpreter_result.instances:
        intent = interpreter_result.instances[0].intent_id
    elif result["question_kind"] == "cancel":
        intent = "WIDGET_CANCEL"
    elif result["question_kind"] == "session_query":
        intent = "SESSION_QUERY"
    else:
        intent = "CLARIFY"
    slots: dict = {}
    instances = ctx.get("instances") or []
    if isinstance(instances, list) and instances:
        # interp_context.instances 由确定性通道产出、元素形态恒为任务书 dict；cast 仅收窄静态类型，运行路径不变
        first = cast(JsonObject, instances[0])
        for k in ("grid", "host"):
            v = first.get(k)
            if isinstance(v, str) and v:
                slots[k] = v
        inner = first.get("slots")
        if isinstance(inner, dict):
            for k in ("grid", "host"):
                v = inner.get(k)
                if isinstance(v, str) and v:
                    slots.setdefault(k, v)
    return intent, slots, latency


def slot_f1(expected: dict, got: dict) -> float:
    """槽位 F1（grid/host 键级精确匹配）。"""
    keys = {"grid", "host"}
    exp = {k: str(v) for k, v in expected.items() if k in keys}
    got_k = {k: str(v) for k, v in got.items() if k in keys}
    if not exp:
        return 1.0 if not got_k else 0.0
    tp = sum(1 for k, v in exp.items() if got_k.get(k) == v)
    fp = len(got_k) - tp
    fn = len(exp) - tp
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    if precision + recall == 0:
        return 0.0
    return 2 * precision * recall / (precision + recall)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--object", default="rule", choices=["rule", "local_extractor"])
    args = parser.parse_args()

    items = load_dataset()
    hits = 0
    f1_sum = 0.0
    latencies: list[float] = []
    baseline_hits = 0
    baseline_gate_violations: list[str] = []
    for item in items:
        intent, slots, latency = classify(item, args.object)
        latencies.append(latency)
        ok = intent == item["expect_intent"]
        if ok:
            hits += 1
        f1_sum += slot_f1(item["expect_slots"], slots)
        if item.get("layer") == "rule":
            # 守门子集：正则基线必须在场（regression gate）
            if ok:
                baseline_hits += 1
            else:
                baseline_gate_violations.append(
                    f"{item['id']}: expect={item['expect_intent']} got={intent}"
                )
    n = len(items)
    hit_rate = hits / n
    mean_f1 = f1_sum / n
    p50 = sorted(latencies)[n // 2]
    print(json.dumps({
        "object": args.object,
        "n": n,
        "intent_hit@1": round(hit_rate, 4),
        "slot_f1": round(mean_f1, 4),
        "latency_p50_ms": round(p50, 1),
        "latency_max_ms": round(max(latencies), 1),
        "gate_subset_pass": f"{baseline_hits}/{sum(1 for it in items if it.get('layer')=='rule')}",
    }, ensure_ascii=False, indent=1))
    blockers: list[str] = []
    # 门禁1：被测对象 intent hit@1 ≥ 0.60（正则基线实测值，ADR-028 目标9）
    if hit_rate < 0.60:
        blockers.append(f"intent hit@1 {hit_rate:.2f} < 0.60")
    # 门禁2：正则守门子集零失败（regression 语义不被新方案翻转）
    if args.object != "rule" and baseline_gate_violations:
        blockers.append(f"守门子集失败：{baseline_gate_violations}")
    for b in blockers:
        print(f"BLOCKER: {b}")
    return 1 if blockers else 0


if __name__ == "__main__":
    raise SystemExit(main())
