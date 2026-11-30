"""记忆 → prompt 拼接真实链路 E2E（M07 D-10/D-11/第 5 槽口径）。

验证什么链路：PgPreferenceStore 真实写入高置信偏好（EXPLICIT，weight 1.0）
→ run_case 走 dispatcher 全链（LLM 路径）生成 → 生产 PreferenceInjectionAdapter
注入「用户记忆：」槽 → 偏好内容真实进入模型 prompt。

什么算过：checkpoint spec.messages 中出现「用户记忆：」槽且含偏好字段特征
（preferred_grids / 4x4 / (来源:explicit)）；生成终态确定、非挂起落成本账、
事件 seq 无撞号；DONE 本身不虚写 adopted_artifact 事件（D-10：采纳信号只由
产物安装入口触发，生成链不学偏好）；真实采纳入口（M07ArtifactAdoption，
bundle_ref 锚点）写入后 version+1、palette 字段带 adopted_artifact 证据。

花钱点在哪：只有生成调用走真实 LLM；偏好读写、采纳信号写入全是本地 PG
零模型成本。
"""

from __future__ import annotations

import pytest

from tests.realmodel.assembly import build_e2e, run_case
from tests.realmodel.conftest import PG_DSN, read_usage_summary, write_results
from tests.realmodel.test_real_attachment_e2e import _TERMINAL_STATES


@pytest.fixture(scope="module")
def e2e() -> dict:
    return build_e2e()


def _prompt_messages(env: dict, run_id: str) -> list:
    """从真实 checkpoint（PG 元数据 + Redis state 字节）回读 spec.messages。"""
    state = env["deps"].checkpoint_store.load(run_id)
    assert state is not None, f"checkpoint 无状态：run_id={run_id}"
    return list(state.spec.messages)


def test_memory_slot_injected_into_prompt(e2e) -> None:
    """真实写偏好 → 生成 → 「用户记忆：」槽与偏好内容出现在 prompt。"""
    from services.orchestrator.memory.pg_stores import PgPreferenceStore
    from services.orchestrator.memory.types import (
        PreferenceField,
        PreferenceSource,
    )

    pref_store = PgPreferenceStore(PG_DSN)
    # 幂等重跑清理：上一轮 E2E 已写入同值偏好时 apply 幂等返回 NOOP（设计行为），
    # 而本测试要证伪的是"真实写偏好"——先清干净 u-real 的偏好状态（同 checkpoint
    # DELETE 的既有隔离模式），保证 ADD/version+1 断言与执行顺序无关。
    from sqlalchemy import delete as _sa_delete

    from services.control_plane.db import make_session_factory, session_scope
    from services.control_plane.models import PreferenceEvent, UserPreference

    factory = make_session_factory(PG_DSN)
    with session_scope(factory) as session:
        session.execute(_sa_delete(UserPreference).where(UserPreference.user_id == "u-real"))
        session.execute(_sa_delete(PreferenceEvent).where(PreferenceEvent.user_id == "u-real"))
    version_before = pref_store.get("u-real").version
    pref, event = pref_store.apply(
        "u-real", None,
        PreferenceField.PREFERRED_GRIDS, ["4x4"],
        PreferenceSource.EXPLICIT, "realmodel-memory-e2e",
    )
    assert event.decision.value == "ADD"
    assert pref.version == version_before + 1

    r = run_case(e2e, "memory", "做一个 4x4 的深色番茄钟，要显示剩余分钟数", "4x4")
    write_results("memory_e2e.json", {**r, "usage": read_usage_summary()})
    assert r["processed"] == 1
    assert r["final_state"] in _TERMINAL_STATES, f"非确定性终态：{r}"
    assert r["seq_contiguous"], "事件 seq 撞号或断裂"
    if r["final_state"] != "AWAITING_INPUT":
        assert r["cost_ledger_rows"] >= 1, "非挂起会话无成本账行"

    # 用户记忆槽真实进 prompt：D-11 高置信门禁放行 + 注入行格式逐项核对
    msgs = _prompt_messages(e2e, r["run_id"])
    mem_msgs = [m for m in msgs if getattr(m.content, "startswith", False)
                and m.content.startswith("用户记忆：")]
    assert mem_msgs, "用户记忆槽未装配进 prompt（高置信门禁或端口缺失？）"
    joined = "\n".join(m.content for m in mem_msgs)
    assert "preferred_grids" in joined, "偏好字段名未进 prompt"
    assert "4x4" in joined, "偏好值未进 prompt"
    assert "(来源:explicit)" in joined, "证据来源标注未进 prompt"

    # D-10 口径：生成 DONE 不虚写偏好（写信号只来自显式/澄清/纠偏/采纳四类入口）
    assert pref_store.get("u-real").version == pref.version, (
        "生成链在 DONE 后虚写偏好版本（违反 D-10 信号白名单）"
    )


def test_adopted_artifact_signal_writes_event(e2e) -> None:
    """真实采纳入口写 adopted_artifact 信号：version+1、bundle_ref 锚点、证据字段。

    产物采纳才写信号（D-10 第 4 类）：生成 DONE 不写（上一用例已断言）；
    本用例经生产 M07ArtifactAdoption（M09 安装入口的真实适配）触发写入。
    需上一用例同进程产出的 bundle_ref；独立运行时 skip。
    """
    from services.control_plane.bundles.adoption import M07ArtifactAdoption
    from services.orchestrator.memory.pg_stores import PgPreferenceStore
    from services.orchestrator.memory.types import PreferenceField

    results = e2e.get("results", {}) if isinstance(e2e, dict) else {}
    bundle_id = (results.get("memory") or {}).get("bundle_ref") or ""
    if not bundle_id:
        pytest.skip("产物未成包（bundle_ref 空）：采纳信号路径需真实 bundle 锚点")

    pref_store = PgPreferenceStore(PG_DSN)
    # 同上：清 u-real 偏好状态，保证 version 相对断言与历史残留无关。
    from sqlalchemy import delete as _sa_delete2

    from services.control_plane.db import make_session_factory as _msf
    from services.control_plane.db import session_scope as _ss
    from services.control_plane.models import PreferenceEvent as _PE
    from services.control_plane.models import UserPreference as _UP

    _factory = _msf(PG_DSN)
    with _ss(_factory) as session:
        session.execute(_sa_delete2(_UP).where(_UP.user_id == "u-real"))
        session.execute(_sa_delete2(_PE).where(_PE.user_id == "u-real"))
    version_before = pref_store.get("u-real").version
    adoption = M07ArtifactAdoption(pref_store, None)  # 本用例只学偏好不学程序记忆
    adoption.on_artifact_adopted(
        "u-real", bundle_id, palette="#1e1e2e", recipe_id="",
        widget_type="custom", trace_id="realmodel-adopt-e2e",
    )

    pref = pref_store.get("u-real")
    assert pref.version == version_before + 1, "采纳信号未使偏好版本递增"
    evidence = pref.fields.get(PreferenceField.PALETTE)
    assert evidence is not None, "palette 字段未写入"
    assert evidence.value == "#1e1e2e"
    assert evidence.source.value == "adopted_artifact"
    assert evidence.weight == pytest.approx(0.3), "D-10 采纳权重应为 0.3"
