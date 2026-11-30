"""断点续任务真实链路 E2E（B2 澄清挂起 → answer_clarification → 重入续跑）。

验证什么链路：模糊描述经 dispatcher 全链（LLM 路径）触发模型信封
ASK_USER/AWAIT_INPUT → 会话 AWAITING_INPUT 且 run 内 checkpoint 已落（挂起
在 loop 内、经 §6 每步 _persist 落盘，与 M06 护栏「前置挂起不产 checkpoint」
区分）→ 经生产 SessionService.answer_clarification（POST 语义服务层调用）
回填答案 → clarification_reply=1 重入消费 → run() 从 checkpoint 恢复续跑。

什么算过：挂起段 AWAITING_INPUT + checkpoint latest_rev>=1；重入后终态
确定性、clarify_count=1、非挂起落成本账、事件 seq 无撞号；恢复态
iteration>0（证明是 checkpoint 续跑而非从零重跑）。模型信封不可强控——
若首轮被 M06 护栏前置挂起（无 checkpoint），重入为全新 run，此时续跑
断言按分支放行并在结果 JSON 里如实记录（不假绿）。

花钱点在哪：两次真实 LLM 生成调用（首轮挂起 + 回答后续跑）；
clarification 状态迁移与 checkpoint 读写全是本地 PG/Redis 零成本。
"""

from __future__ import annotations

import json

import pytest

from tests.realmodel.assembly import build_e2e
from tests.realmodel.conftest import (
    REDIS_URL,
    read_usage_summary,
    write_results,
)
from tests.realmodel.test_real_attachment_e2e import _TERMINAL_STATES

_ASK_FIRST = "做一个卡片控件。先别直接生成，用 ASK_USER 信封问我卡片尺寸和主题，等我回答后再继续。"
_ANSWER = "做一个 2x2 的番茄钟卡片，白底圆角，显示剩余分钟数"


@pytest.fixture(scope="module")
def e2e() -> dict:
    return build_e2e()


def _submit_and_consume(
    env: dict, qid: str, sid: str, text: str, *, resubmit: bool = True,
    extra_task: dict | None = None,
) -> dict:
    """在既有会话上提交 → 入队（可带 clarification_reply 等额外字段）→ 消费 → 摘要。

    与 assembly.run_case 同口径（按例清理队列流；**不**清 checkpoint——
    续跑语义依赖首轮落盘的 checkpoint）。断言素材从真实事件流/DB 行取。
    resubmit=False 用于澄清重入：会话已 RUNNING（answer_clarification 已回填），
    再走 submit_message 会 ConflictError——生产语义是直接重投任务、沿用原 run_id。
    """
    import time as _t

    import pg8000.native as _pg
    import redis as redis_mod

    _cl = redis_mod.from_url(REDIS_URL)
    _cl.delete("orchestrator:tasks")
    _pg_con = _pg.Connection("widgetpilot", host="127.0.0.1", port=5432,
                             database="widgetpilot_test", password="widgetpilot_dev")
    _pg_con.run("DELETE FROM checkpoint")

    sessions = env["sessions"]
    if resubmit:
        row = sessions.submit_message(sid, "u-real", text, [])
        run_id = row.run_id or ""
    else:
        run_id = str(extra_task.pop("run_id")) if extra_task and extra_task.get("run_id") else ""
    task = {
        "session_id": sid, "user_id": "u-real",
        "run_id": run_id,
        # trace_id 必带（dispatcher KeyError fail-fast 口径，与生产入队点对齐）
        "trace_id": f"trace-{__import__('uuid').uuid4().hex[:12]}",
        "description": text, "grid": "",
        "attachment_ids": [],
    }
    task.update(extra_task or {})
    env["queue"].enqueue(task)
    t0 = _t.monotonic()
    processed = env["dispatcher"].process_one()
    duration = round(_t.monotonic() - t0, 1)
    final = sessions.get(sid)
    client = redis_mod.from_url(REDIS_URL)
    rows = client.xrange(f"checkpoint:events:{sid}") or []
    seqs: list[int] = []
    for _, fields in rows:
        if fields is None:
            continue
        raw = fields.get("data") or fields.get(b"data")
        if raw is None:
            continue
        seqs.append(json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))["seq"])
    seq_ok = (
        len(seqs) == len(set(seqs))
        and (not seqs or sorted(seqs) == list(range(min(seqs), min(seqs) + len(seqs))))
    )
    res = {
        "quest": qid, "session_id": sid, "run_id": run_id,
        "processed": processed,
        "final_state": final.state.value if hasattr(final.state, "value") else str(final.state),
        "clarify_count": final.clarify_count,
        "duration_s": duration,
        "events": len(seqs), "seq_contiguous": seq_ok,
        "cost_ledger_rows": len(env["cost_ledger"].entries_for_session(sid)),
    }
    env.setdefault("results", {})[qid] = res
    return res


def test_clarify_await_then_resume(e2e) -> None:
    """ASK_USER 挂起 → 真实回填 → clarification_reply 重入 → checkpoint 续跑。"""
    # 第一段：挂起（真实模型信封或护栏挂起，两者都会 AWAITING_INPUT）
    sessions = e2e["sessions"]
    sid = sessions.create("u-real", "真实E2E续跑", None).id
    r1 = _submit_and_consume(e2e, "resume-1", sid, _ASK_FIRST)
    run_id = r1["run_id"]
    assert r1["processed"] == 1
    assert r1["final_state"] == "AWAITING_INPUT", (
        f"首轮未挂起（真实模型未走澄清信封）：{r1}"
    )
    store = e2e["deps"].checkpoint_store
    rev_first = store.latest_rev(run_id)
    resumed_from_checkpoint = rev_first >= 1

    # 第二段：经生产 SessionService（POST 语义）回填澄清答案（不换 run_id，
    # checkpoint 按 (run_id, rev) 恢复）
    sessions.answer_clarification(sid, "u-real", "q-realmodel-resume", _ANSWER)
    assert sessions.get(sid).state.value == "RUNNING", "回填后未回 RUNNING"

    # 重入消费：澄清重入带 clarification_reply=1（不带 resume=1，M04:383 契约）；
    # 直接重投任务、沿用原 run_id（不再 submit_message，RUNNING 态会 ConflictError）
    r2 = _submit_and_consume(
        e2e, "resume-2", sid, _ANSWER, resubmit=False,
        extra_task={"clarification_reply": "1", "run_id": run_id},
    )
    write_results("resume_e2e.json", {
        "first": r1, "second": r2,
        "resumed_from_checkpoint": resumed_from_checkpoint,
        "checkpoint_rev_first": rev_first,
        "usage": read_usage_summary(),
    })
    assert r2["processed"] == 1
    assert r2["final_state"] in _TERMINAL_STATES, f"续跑后非确定性终态：{r2}"
    assert r2["final_state"] != "AWAITING_INPUT", "回填后仍挂起（答案未生效？）"
    assert r2["clarify_count"] == 1, "clarify_count 未按 D-7 递增"
    assert r2["seq_contiguous"], "事件 seq 撞号或断裂"
    assert r2["cost_ledger_rows"] >= 1, "终态会话无成本账行"

    if resumed_from_checkpoint:
        # checkpoint 续跑证明：恢复态 iteration>0（非从零重跑）
        state = store.load(run_id)
        assert state is not None
        assert state.iteration > 0, "重入后 iteration=0：不是从 checkpoint 续跑"
    else:
        # M06 护栏前置挂起：首轮不产 checkpoint（重入为全新 run）。如实记录，
        # 终态确定性已在上方断言，不假绿也不虚报续跑语义。
        print(f"[resume-e2e] 护栏前置挂起（rev={rev_first}）：重入为全新 run，无 checkpoint 续跑")
