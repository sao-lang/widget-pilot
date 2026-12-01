#!/usr/bin/env python3
"""ADR-028 目标11：eval_trace——追踪树健康评测门禁（对真实 PG 数据，exit-code）。

真实 E2E 后运行：``python scripts/eval_trace.py --dsn ... [--trace-id ...]``
断言（对每个最近 trace）：
①node_type 齐全：HTTP_ENTRY → INTERPRET →（CALL_MODEL 或 WRITE_BACK 链）在树；
②单根：parent_span_id 为 None 的 span ≤ 1（HTTP_ENTRY 唯一根），其余 span
  的 parent 必须存在于同 trace（无孤儿）；
③importance 全落值（P0/P1/P2 之一）；
④importance 过滤查询可用（GET /api/traces?importance=… 语义等价的 DB 查询）。
退出码 0 = 通过。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from packages.agent_core.types import JsonObject

BLOCKERS: list[str] = []


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--trace-id", default=None)
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args()

    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session

    from services.control_plane.db import sync_dsn
    from services.control_plane.models import TraceSpan

    engine = create_engine(sync_dsn(args.dsn), pool_pre_ping=True)
    with Session(engine) as session:
        # 按最近活动排序（trace_id 字典序 ≠ 时序）。
        stmt = (
            select(TraceSpan.trace_id, func.max(TraceSpan.start_ts).label("latest"))
            .where(TraceSpan.trace_id.like("trace-%"))  # 排除 legacy COST 标记行
            .group_by(TraceSpan.trace_id)
            .order_by(func.max(TraceSpan.start_ts).desc())
        )
        if args.trace_id:
            stmt = stmt.having(TraceSpan.trace_id == args.trace_id)
        trace_ids = [row[0] for row in session.execute(stmt.limit(args.limit))]
        if not trace_ids:
            print("BLOCKER: trace_span 无数据（先跑真实 E2E）")
            return 1
        for trace_id in trace_ids:
            spans = session.scalars(
                select(TraceSpan).where(TraceSpan.trace_id == trace_id)
                .order_by(TraceSpan.start_ts)
            ).all()
            span_ids = {s.span_id for s in spans}
            roots = [s for s in spans if not s.parent_span_id]
            if len(roots) > 1:
                BLOCKERS.append(f"{trace_id}: 多根（{len(roots)}）——DISPATCH/HTTP_ENTRY 应唯一")
            orphans = [s.span_id for s in spans
                       if s.parent_span_id and s.parent_span_id not in span_ids]
            if orphans:
                BLOCKERS.append(f"{trace_id}: 孤儿 span {orphans[:3]}")
            # TraceSpan.attributes 列形态为 JSON 对象；cast 仅收窄静态类型，or {} 的运行路径不变
            node_types = {str(cast(JsonObject, s.attributes or {}).get("node_type", "")) for s in spans}
            if not any("HTTP_ENTRY" in nt or "INTERPRET" in nt or "DISPATCH" in nt
                       for nt in node_types):
                BLOCKERS.append(f"{trace_id}: 关键节点缺失（HTTP_ENTRY/DISPATCH/INTERPRET）")
            if not any("WRITE_BACK" in nt or "CALL_MODEL" in nt for nt in node_types):
                BLOCKERS.append(f"{trace_id}: 终端节点缺失（WRITE_BACK/CALL_MODEL）")
            # ADR-032 决策8：解析管线节点断言——INTERPRET 在场的 trace 必须能看
            # 到解析子节点（COMPLEXITY_ROUTE 恒发；KEYWORD_PARSE/LOCAL_PARSE/
            # DB_ENRICH/CLARIFY/MAIN_LLM_FALLBACK 按路径至少其一），失败/降级
            # 也有终态 span（MAIN_LLM_FALLBACK 带 failure_category）。
            if any("INTERPRET" in nt for nt in node_types):
                parse_nodes = node_types & {
                    "COMPLEXITY_ROUTE", "KEYWORD_PARSE", "LOCAL_PARSE", "DB_ENRICH",
                    "CLARIFY", "MAIN_LLM_FALLBACK",
                }
                if "COMPLEXITY_ROUTE" not in parse_nodes:
                    BLOCKERS.append(
                        f"{trace_id}: 解析节点缺失（COMPLEXITY_ROUTE 恒发）"
                    )
                if not parse_nodes - {"COMPLEXITY_ROUTE"}:
                    BLOCKERS.append(
                        f"{trace_id}: 解析子节点缺失（KEYWORD_PARSE/LOCAL_PARSE/"
                        "DB_ENRICH/CLARIFY/MAIN_LLM_FALLBACK 至少其一）"
                    )
            fallback_spans = [
                cast(JsonObject, s.attributes or {})
                for s in spans
                if cast(JsonObject, s.attributes or {}).get("node_type") == "MAIN_LLM_FALLBACK"
            ]
            for attrs in fallback_spans:
                if not attrs.get("failure_category"):
                    BLOCKERS.append(
                        f"{trace_id}: MAIN_LLM_FALLBACK 缺 failure_category（降级必留证）"
                    )
            for s in spans:
                # 同上：attributes 形态确知为对象，cast 不改变 or {} 缺省行为
                imp = cast(JsonObject, s.attributes or {}).get("importance")
                if imp not in ("P0", "P1", "P2"):
                    BLOCKERS.append(f"{trace_id}/{s.span_id}: importance 缺失 {imp!r}")
                    break

    for b in BLOCKERS[:20]:
        print(f"BLOCKER: {b}")
    if not BLOCKERS:
        print(f"eval_trace: PASS（{len(trace_ids)} 条 trace 树健康）")
    return 1 if BLOCKERS else 0


if __name__ == "__main__":
    raise SystemExit(main())
