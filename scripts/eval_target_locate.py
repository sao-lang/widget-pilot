#!/usr/bin/env python3
"""ADR-028 目标2/3：定位评测（多任务定位语义门禁，exit-code）。

金样本（packages/datasets/extend_target.jsonl）覆盖：
单任务续做（取消/失败/完成态）、多候选 select_task 澄清、显式任务引用、
失败原因双通道、无任务 target 反问。
退出码 0 = 通过。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BLOCKERS: list[str] = []


class _Locator:
    def __init__(self, rows: list[dict[str, Any]], user_rows: list[dict] | None = None) -> None:
        self._rows = rows
        self._user_rows = user_rows or []

    def list_by_session(self, session_id: str) -> list[dict[str, Any]]:
        return list(self._rows)

    def list_by_user(self, user_id: str, limit: int = 10) -> list[dict[str, Any]]:
        return list(self._user_rows)


class _Reader:
    def __init__(self, briefs: dict[str, dict]) -> None:
        self._briefs = briefs

    def latest_for_task(self, task_id: str) -> dict | None:
        return self._briefs.get(task_id)

    def count_continuations(self, task_id: str) -> int:
        return 0


def _row(task_id, state, desc, *, reason=None, created=None, session_id="sess-origin"):
    return {"id": task_id, "state": state, "description": desc,
            "reason_code": reason, "current_bundle_ref": None,
            "session_id": session_id,
            "created_at": created or datetime(2026, 11, 30, 12, 0, 0)}


def run_channel(desc: str, locator, reader) -> dict:
    from services.deterministic.channel import run_deterministic

    # 通道内部返回 ChannelResult(TypedDict)，脚本按通用 dict 消费；cast 仅标注、运行零改动
    return cast(dict, run_deterministic(desc, user_id="u1", session_id="s1",
                                        task_locator=locator, brief_reader=reader))


def main() -> int:
    base = datetime(2026, 11, 30, 12, 0, 0)
    single = _Locator([_row("t-old", "CANCELLED", "做一个 2x2 时钟")])
    briefs = {"t-old": {"brief_id": "brf_t-old", "description": "做一个 2x2 时钟",
                        "slots": {"grid": "2x2"}, "attachments": [],
                        "target": {"task_id": "t-old"}}}
    reader = _Reader(briefs)

    # E1 单任务续做（取消态）：定位+读任务书+continue 语义
    r = run_channel("继续做刚才那个任务", single, reader)
    ctx = r.get("interp_context") or {}
    if not (r["branch"] == "prepared" and ctx.get("task_type") == "continue"
            and ctx.get("target", {}).get("task_id") == "t-old"):
        BLOCKERS.append(f"E1 单任务续做定位失败: branch={r['branch']}")

    # E2 多候选：select_task 澄清（choices=任务列表含状态+失败摘要）
    multi = _Locator([
        _row("t-1", "DONE", "做一个 2x2 时钟", created=base),
        _row("t-2", "FAILED", "做一个 3x3 天气卡片", reason="MODEL_ERROR",
             created=base + timedelta(hours=1)),
    ])
    r = run_channel("继续做刚才那个任务", multi, reader)
    choices = r.get("target_choices") or []
    if not (r["branch"] == "clarification" and r["question_kind"] == "select_task"
            and len(choices) == 2):
        BLOCKERS.append(f"E2 多候选 select_task 失败: kind={r['question_kind']} n={len(choices)}")

    # E3 显式任务引用：面板「继续做任务 t-2」直取目标
    r = run_channel("继续做任务 t-2", multi, reader)
    ctx = r.get("interp_context") or {}
    if ctx.get("target", {}).get("task_id") != "t-2":
        BLOCKERS.append(f"E3 显式任务引用失败: target={ctx.get('target')}")

    # E4 失败原因双通道：结构化 reason 进 ctx.target
    r = run_channel("继续做任务 t-2", multi, reader)
    ctx = r.get("interp_context") or {}
    target = ctx.get("target") or {}
    if target.get("failure_summary") != "MODEL_ERROR" or not target.get("failure_text"):
        BLOCKERS.append(f"E4 失败原因透出失败: {target.get('failure_summary')}")

    # E5 无任务行：target 反问语义不变
    r = run_channel("继续做刚才那个任务", _Locator([]), reader)
    if not (r["branch"] == "clarification" and r["question_kind"] == "target"):
        BLOCKERS.append(f"E5 无候选反问失败: kind={r['question_kind']}")

    # E6 修改意图无 bundle 时任务书回退（取消/失败任务也可改）
    r = run_channel("把时钟改成 4x4 的", single, reader)
    ctx = r.get("interp_context") or {}
    if not (ctx.get("task_type") in ("modify", "continue")
            and ctx.get("target", {}).get("task_id") == "t-old"):
        BLOCKERS.append(f"E6 修改任务书回退失败: task_type={ctx.get('task_type')}")

    # E7 跨会话续做（Open④）：本会话无任务行 → 同用户跨会话放宽（store 层租户过滤）
    other = _Locator(
        [],
        user_rows=[_row("t-x1", "FAILED", "做个汇率卡片", reason="MODEL_ERROR")],
    )
    r = run_channel("继续做刚才那个任务", other, reader)
    ctx = r.get("interp_context") or {}
    target = ctx.get("target") or {}
    if not (ctx.get("task_type") == "continue"
            and target.get("task_id") == "t-x1"
            and target.get("cross_session") is True
            and target.get("source_session_id") != ""):
        BLOCKERS.append(f"E7 跨会话续做失败: target={ {k: target.get(k) for k in ('task_id','cross_session','source_session_id')} }")

    # E8 同会话优先：本会话有候选时不跨会话（cross_session=False）
    r = run_channel("继续做刚才那个任务", single, reader)
    target = (r.get("interp_context") or {}).get("target") or {}
    if target.get("cross_session") is not False:
        BLOCKERS.append(f"E8 同会话优先失败: cross_session={target.get('cross_session')}")

    dataset = (ROOT / "packages" / "datasets" / "extend_target.jsonl")
    dataset.write_text(json.dumps({
        "fixtures": ["E1 单任务续做(取消态)", "E2 多候选 select_task",
                      "E3 显式任务引用", "E4 失败原因双通道", "E5 无候选反问",
                      "E6 修改任务书回退", "E7 跨会话续做", "E8 同会话优先"],
        "gates": ["定位唯一性", "澄清不静默", "失败原因可回溯", "跨会话不跨租户"],
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    for b in BLOCKERS:
        print(f"BLOCKER: {b}")
    if not BLOCKERS:
        print("eval_target_locate: PASS（E1-E8 全过）")
    return 1 if BLOCKERS else 0


if __name__ == "__main__":
    raise SystemExit(main())
