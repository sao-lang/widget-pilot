#!/usr/bin/env python3
"""ADR-032 解析 harness：三层分流管线端到端跑分 + 分层指标。

被测对象（对象可插拔，与 ADR-028 harness 同风格）：
- ``pipeline``（默认）：前置校验 → 复杂度路由器 → 关键词快路径 / 本地 SLM
  （Ollama 真实推理 + judge + 重试）→ 主 LLM 兜底（noslm 模式下即 fallback）。
- ``keyword``：只跑零模型层（关键词快路径 + check_scope 前置）——守门子集回归。

指标：
- intent hit@1（ADR-032 硬门槛 ≥0.95）：单意图 = top-1 完全匹配；
  多意图 = 期望 MULTI 族且 instances 数量与 expect_instances 一致；
- 分层指标：路由器分类准确率（gate/simple/local 三桶 vs expect_route）、
  本地 judge 通过率、重试率、主 LLM 兜底率、分路径延迟中位数；
- 正则守门子集（layer=rule）零失败仍为并行硬门禁。

用法：
    python scripts/eval_parse.py                    # 完整管线（需 Ollama 本地层）
    python scripts/eval_parse.py --object keyword   # 零模型层回归
退出码：0 = 门禁通过；1 = 有 Blocker。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATASET = ROOT / "packages" / "datasets" / "parse_complex.jsonl"
GATE_HIT_FLOOR = 0.95

Gate = "gate"
Simple = "simple"
Local = "local"


def load_dataset() -> list[dict]:
    return [
        json.loads(line)
        for line in DATASET.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _slot_f1(expected: dict, got: dict) -> float:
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


def _extract_slots(ir: dict) -> dict:
    slots = ir.get("slots") if isinstance(ir, dict) else None
    out: dict = {}
    if isinstance(slots, dict):
        for k in ("grid", "host"):
            v = slots.get(k)
            if isinstance(v, str) and v:
                out[k] = v
    return out


def _slots_from_result(result) -> dict:
    """InterpretResult instances → grid/host（关键词路径的槽位证据）。"""
    out: dict = {}
    for inst in result.instances:
        for k in ("grid", "host"):
            v = inst.slots.get(k)
            if isinstance(v, str) and v and k not in out:
                out[k] = v
        inner = inst.slots.get("slots")
        if isinstance(inner, dict):
            for k in ("grid", "host"):
                v = inner.get(k)
                if isinstance(v, str) and v and k not in out:
                    out[k] = v
    return out


def eval_pipeline(items: list[dict], *, use_slm: bool) -> tuple[dict, list[str], list[str]]:
    """三层管线（或 keyword-only）跑分；返回 (指标, blockers, misses)。"""
    from services.deterministic.channel import _is_session_query
    from services.guardrails.input_guard import check_scope
    from services.guardrails.interpreter.local_slm import (
        LocalSlmInterpreter,
        OllamaBackend,
    )
    from services.guardrails.interpreter.router import InterpreterRouter
    from services.guardrails.interpreter.rule import RuleInterpreter

    slm = LocalSlmInterpreter(backend=OllamaBackend()) if use_slm else None
    router = InterpreterRouter(rule=RuleInterpreter(), slm=slm)

    hits = 0
    f1_sum = 0.0
    route_correct = 0
    route_total = 0
    local_total = 0
    local_accepted = 0
    local_retried = 0
    fallback_total = 0
    keyword_total = 0
    gate_total = 0
    lat_simple: list[float] = []
    lat_local: list[float] = []
    lat_gate: list[float] = []
    rule_total = 0
    rule_fail: list[str] = []
    misses: list[str] = []

    for item in items:
        desc = item["text"]
        expect_intent = item["expect_intent"]
        t0 = time.perf_counter()
        # ① 前置校验（check_scope；check_safety 在 validate_chain 层，评测纯解析面）
        scope = check_scope(desc)
        if scope.passed and _is_session_query(desc):
            # 通道级零模型 SESSION_QUERY 检测（生产在解释前短路，ADR-024 v2）
            got_intent, got_slots = "SESSION_QUERY", {}
            bucket = Simple
            ir = {"intent": "SESSION_QUERY", "layer_used": "KEYWORD", "instances": []}
        elif not scope.passed:
            got_intent, got_slots = "OUT_OF_SCOPE", {}
            bucket = Gate
            ir: dict = {"intent": "OUT_OF_SCOPE", "layer_used": "KEYWORD", "instances": []}
        else:
            result = router.interpret(desc, (), {"session_id": "eval-session"})
            ir = result.intent_ir or {}
            got_intent = str(ir.get("intent") or "")
            if result.kind == "fallback":
                # ADR-032 口径：两路失败交 run() 主 LLM 直接处置，本地无法确证
                # 意图 → 按澄清语义计（parse_degraded；run() 内部自会澄清/处置）
                got_intent = "CLARIFY"
            got_slots = _extract_slots(ir) or _slots_from_result(result)
            bucket = Local if router.last_route == "LOCAL_MODEL_PATH" else Simple
            if ir.get("layer_used") == "LOCAL_SLM":
                local_total += 1
                if got_intent:
                    local_accepted += 1
                if int(ir.get("retries") or 0) > 0:
                    local_retried += 1
            elif result.kind == "fallback":
                fallback_total += 1
            elif bucket == Simple:
                keyword_total += 1
        elapsed = (time.perf_counter() - t0) * 1000

        # 命中判定（ADR-032 口径：单意图 top-1 完全匹配；多意图 = MULTI 族 +
        # instances 数量一致）
        ok = got_intent == expect_intent
        n_expect = item.get("expect_instances")
        if n_expect is not None:
            n_got = len(ir.get("instances") or [])
            ok = ok and n_got == n_expect
        if ok:
            hits += 1
        else:
            misses.append(
                f"{item['id']}: expect={expect_intent} got={got_intent or 'NONE'}"
            )
        f1_sum += _slot_f1(item.get("expect_slots", {}), got_slots)

        # 分层指标
        route_total += 1
        if bucket == item.get("expect_route"):
            route_correct += 1
        if bucket == Gate:
            gate_total += 1
            lat_gate.append(elapsed)
        elif bucket == Simple:
            lat_simple.append(elapsed)
        else:
            lat_local.append(elapsed)
        if item.get("layer") == "rule":
            rule_total += 1
            if not ok:
                rule_fail.append(
                    f"{item['id']}: expect={expect_intent} got={got_intent or 'NONE'}"
                )

    n = len(items)
    metrics = {
        "n": n,
        "intent_hit@1": round(hits / n, 4) if n else 0.0,
        "slot_f1": round(f1_sum / n, 4) if n else 0.0,
        "route_accuracy": round(route_correct / route_total, 4) if route_total else 0.0,
        "gate_samples": gate_total,
        "keyword_samples": keyword_total,
        "local_samples": local_total,
        "local_judge_accepted": local_accepted,
        "retry_rate_local": round(local_retried / local_total, 4) if local_total else 0.0,
        "main_llm_fallback_rate": round(fallback_total / n, 4) if n else 0.0,
        "latency_simple_ms": round(sorted(lat_simple)[len(lat_simple) // 2], 1) if lat_simple else 0.0,
        "latency_local_ms": round(sorted(lat_local)[len(lat_local) // 2], 1) if lat_local else 0.0,
        "latency_gate_ms": round(sorted(lat_gate)[len(lat_gate) // 2], 1) if lat_gate else 0.0,
        "rule_subset": f"{rule_total - len(rule_fail)}/{rule_total}",
    }
    blockers = []
    if metrics["intent_hit@1"] < GATE_HIT_FLOOR:
        blockers.append(f"intent hit@1 {metrics['intent_hit@1']} < {GATE_HIT_FLOOR}")
    if rule_fail:
        blockers.append(f"守门子集失败：{rule_fail}")
    return metrics, blockers, misses


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--object", default="pipeline", choices=["pipeline", "keyword"])
    args = parser.parse_args()

    items = load_dataset()
    if args.object == "keyword":
        # 零模型层回归：只跑 layer=rule 子集（守门语义不翻转）
        items = [it for it in items if it.get("layer") == "rule"]
    metrics, blockers, misses = eval_pipeline(items, use_slm=(args.object == "pipeline"))
    print(json.dumps({"object": args.object, **metrics}, ensure_ascii=False, indent=1))
    if misses:
        print("MISSES:")
        for m in misses:
            print(f"  - {m}")
    for b in blockers:
        print(f"BLOCKER: {b}")
    return 1 if blockers else 0


if __name__ == "__main__":
    raise SystemExit(main())
