"""ADR-028 目标9 真实探针：cheap tier cloud FC 信封抽取（真实 API，非 fake）。

用法：SILICONFLOW_API_KEY=... WIDGETPILOT_MODEL_PROVIDERS=infra/deploy/model_providers.yaml \
     NO_PROXY=api.siliconflow.cn python .conductor/probes/cloud_fc_real_probe.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, ".")


def main() -> int:
    if not os.getenv("SILICONFLOW_API_KEY"):
        print("ENV-MISSING: SILICONFLOW_API_KEY")
        return 2
    os.environ.setdefault("WIDGETPILOT_MODEL_PROVIDERS", "infra/deploy/model_providers.yaml")
    from services.orchestrator.deps import build_deps  # noqa: F401  (装配路径校验)

    from packages.agent_core.model.providers.registry import build_registry_gateway

    gateway = build_registry_gateway(os.environ["WIDGETPILOT_MODEL_PROVIDERS"])
    from services.guardrails.interpreter.cloud_fc import CloudFcInterpreter

    fc = CloudFcInterpreter(gateway, max_calls_per_session=3)
    cases = [
        # 长尾句式：cheap tier 结构化抽取；描述无 grid → D-6 缺槽追问不硬编（正确语义）
        ("帮我整一个放桌面上能看秒表的小玩意儿", "grid_or_clarify"),
        ("今天天气怎么样", "OUT_OF_SCOPE"),
    ]
    ok = 0
    for desc, expect in cases:
        result = fc.interpret(desc, (), {"session_id": "probe"})
        got = result.instances[0].intent_id if result.instances else ""
        slots = result.instances[0].slots if result.instances else {}
        if expect == "grid_or_clarify":
            passed = (
                (result.kind == "compiled" and "grid" in slots)
                or (result.kind == "clarification" and "grid" in result.missing_slots)
            )
            print(json.dumps({
                "desc": desc, "expect": expect, "passed": passed,
                "kind": result.kind, "slots": slots,
                "missing": list(result.missing_slots),
            }, ensure_ascii=False))
        else:
            passed = got == expect
            print(json.dumps({
                "desc": desc, "expect": expect, "passed": passed,
                "kind": result.kind, "intent": got,
            }, ensure_ascii=False))
        if passed:
            ok += 1
    print(f"PASS {ok}/{len(cases)}")
    return 0 if ok == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
