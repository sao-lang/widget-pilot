"""诊断探针：单例真实 E2E，抓 LLM 物化门禁失败原因（不落正式结果文件）。"""
import logging
import os
import sys

logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")

sys.path.insert(0, ".")
sys.path.insert(0, "tests/realmodel")
from tests.realmodel.assembly import build_e2e, run_case  # noqa: E402

e2e = build_e2e()
text = "做一个 4x3 的恐龙知识卡片，展示恐龙名称和简介"
r = run_case(e2e, "probe", text, "4x3")
print("=== result ===")
for k in ("final_state", "reason_code", "events", "seq_contiguous", "cost_ledger_rows", "bundle_ref"):
    print(k, "=", r.get(k))
# 打印事件 seq 序列找断裂
evs = r.get("seqs") or []
print("seqs:", evs)
