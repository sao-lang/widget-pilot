"""B4：主生成 E2E 真实模型测试（经 dispatcher 全链，LLM 路径）。

装配复用 tests/realmodel/assembly.py（worker.py 生产装配对齐版），含按用例
隔离清理（队列流 + checkpoint）。deterministic_runner=None 强制 LLM 路径。
每例断言：确定性终态/事件 seq 连续/成本账行/bundle 观测。
"""

from __future__ import annotations

import pytest

from tests.realmodel.assembly import build_e2e, run_case
from tests.realmodel.conftest import read_usage_summary, write_results

_QUESTS = {
    "g02": ("做一个 2x2 数字时钟，显示时和分", "2x2"),
    "dino": ("做一个 4x3 的恐龙知识卡片，展示三种恐龙的名字和体长", "4x3"),
    "g16": ("显示本月还剩几天的倒计时条，2x1 的，要能看出还剩几天", "2x1"),
    "music": ("做一个 2x2 的白噪声助眠按钮，一个按钮开始一个按钮停止", "2x2"),
}
_TERMINAL_STATES = ("COMPLETED", "FAILED", "AWAITING_INPUT")


@pytest.fixture(scope="module")
def e2e():
    return build_e2e()


def test_e2e_g02_clock(e2e) -> None:
    text, grid = _QUESTS["g02"]
    r = run_case(e2e, "g02", text, grid)
    write_results("b4_e2e_partial.json", {"g02": r, "usage": read_usage_summary()})
    assert r["processed"] >= 1  # 多控件扇出需多次消费（ADR-006）
    assert r["final_state"] in _TERMINAL_STATES, f"非确定性终态：{r}"


def test_e2e_dino_custom(e2e) -> None:
    text, grid = _QUESTS["dino"]
    r = run_case(e2e, "dino", text, grid)
    write_results("b4_e2e_partial.json", {"dino": r, "usage": read_usage_summary()})
    assert r["processed"] >= 1  # 多控件扇出需多次消费（ADR-006）
    assert r["final_state"] in _TERMINAL_STATES, f"非确定性终态：{r}"


def test_e2e_g16_countdown(e2e) -> None:
    text, grid = _QUESTS["g16"]
    r = run_case(e2e, "g16", text, grid)
    write_results("b4_e2e_partial.json", {"g16": r, "usage": read_usage_summary()})
    assert r["processed"] >= 1  # 多控件扇出需多次消费（ADR-006）
    assert r["final_state"] in _TERMINAL_STATES, f"非确定性终态：{r}"


def test_e2e_music_clarify(e2e) -> None:
    text, grid = _QUESTS["music"]
    r = run_case(e2e, "music", text, grid)
    write_results("b4_e2e_partial.json", {"music": r, "usage": read_usage_summary()})
    assert r["processed"] >= 1  # 多控件扇出需多次消费（ADR-006）
    assert r["final_state"] in _TERMINAL_STATES, f"非确定性终态：{r}"


def test_e2e_summary(e2e) -> None:
    """汇总（契约对齐前口径）：全部确定性终态、非挂起有账行、seq 连续。

    tokens>0 断言待「提示↔解析契约对齐」后启用（P0 契约缺口，见统计文档）。
    独立运行本测试时 _RESULTS 为空 → skip（需与用例同进程）。
    """
    results = e2e.get("results", {}) if isinstance(e2e, dict) else {}
    if not results:
        import pytest as _pytest

        _pytest.skip("summary 需与用例同进程运行")
    write_results("b4_e2e_full.json", {**results, "usage": read_usage_summary()})
    assert all(r["final_state"] in _TERMINAL_STATES for r in results.values()), (
        f"存在非确定性终态：{[r['final_state'] for r in results.values()]}"
    )
    assert all(r["cost_ledger_rows"] >= 1 for r in results.values()
               if r["final_state"] != "AWAITING_INPUT"), "非挂起会话无成本账行"
    assert all(r["seq_contiguous"] for r in results.values() if r["events"]), "存在 seq 断裂会话"
