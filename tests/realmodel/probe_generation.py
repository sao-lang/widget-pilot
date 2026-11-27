"""独立探针：跑一个真实生成用例，dump 模型每次响应的原始 content + 状态快照。

用法（非 pytest）：
  SILICONFLOW_API_KEY=... NO_PROXY=api.siliconflow.cn python tests/realmodel/probe_generation.py
输出：docs/真实环境测试/probe_model_io.jsonl（每次模型调用的请求档位/响应原文）。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.realmodel.assembly import build_e2e, run_case
from tests.realmodel.conftest import _RESULT_DIR


def main() -> None:
    env = build_e2e()
    deps = env["deps"]
    inner = deps.model
    log_path = _RESULT_DIR / "probe_model_io.jsonl"
    log = log_path.open("w", encoding="utf-8")

    class LoggingGateway:
        """记录每次模型调用的档位与响应原文（透传聚合网关）。"""

        def __init__(self, inner_gw):
            self._inner = inner_gw
            self.n = 0

        def complete(self, messages, tier, stream=False):
            self.n += 1
            t0 = time.time()
            # dump 完整消息（prompt 契约诊断）
            dump = [{"role": m.role, "head": str(m.content)[:1500]} for m in messages]
            log.write(json.dumps({"call": self.n, "tier": tier, "messages": dump}, ensure_ascii=False) + "\n")
            out = inner.complete(list(messages), tier=tier, stream=stream)
            content = out.content
            log.write(json.dumps({
                "call": self.n, "tier": tier,
                "in_tokens": out.usage.input_tokens, "out_tokens": out.usage.output_tokens,
                "latency_s": round(time.time() - t0, 1),
                "content_head": content[:2000],
            }, ensure_ascii=False) + "\n")
            log.flush()
            print(f"[probe] call#{self.n} tier={tier} in={out.usage.input_tokens} out={out.usage.output_tokens} head={content[:120]!r}")
            return out

        def __getattr__(self, name):
            return getattr(self._inner, name)

    deps.model = LoggingGateway(inner)

    # validator 结果日志（诊断 dispatcher 眼里的校验结论）
    _orig_validator = env["dispatcher"]._validator
    def _log_validator(text, fields):
        r = _orig_validator(text, fields)
        print(f"[probe-validator] ok={r.ok} reason={r.reason_code} evidence={str(getattr(r, 'evidence_ref', '') or '')[:50]}")
        return r
    env["dispatcher"]._validator = _log_validator

    result = run_case(env, "probe-g02", "做一个 2x2 数字时钟，显示时和分", "2x2")
    print("RESULT:", json.dumps(result, ensure_ascii=False, indent=2)[:800])
    log.close()


if __name__ == "__main__":
    main()
