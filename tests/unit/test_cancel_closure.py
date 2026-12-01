"""对话取消闭环（2026-12-01 审计修复）单元测试。

审计确认此前 WIDGET_CANCEL 只反问不执行（cancel_target 无消费方、反问不带
choices、Redis 取消链路零测试）。本文件锁定新契约：
- channel：唯一目标 → cancel_executor 真执行 → branch="cancelled"；
- channel：歧义 → cancel 反问带 target_choices（精准信息）；
- channel：执行器未装配 → 诚实反问（绝不假装已取消）；
- ChannelRouter：branch="cancelled" → FAILED(USER_CANCELLED) 确定性终态；
- build_cancel_executor：缺 JWT fail-open 返回 None。
"""
from __future__ import annotations

from typing import cast

from packages.agent_core.types import Input, JsonObject, TerminalKind

_BUNDLE = {
    "bundle_id": "b-existing", "user_id": "u1", "session_id": "sess",
    "state": "GENERATED", "created_at": "2026-11-25T10:02:00+00:00",
    "spec": {"intent": "桌面日历", "grid": "4x2",
             "layout_slots": [{"slot": "main", "content": "日期网格"}]},
}


class _TargetStore:
    def __init__(self, bundles: list[dict]) -> None:
        self.bundles = bundles

    def list_by_session(self, user_id, session_id, state, limit):
        return self.bundles


def _executor(calls: list[str]):
    def execute(bundle_id: str, user_id: str, session_id: str) -> JsonObject:
        calls.append(bundle_id)
        return {"bundle_id": bundle_id, "state": "DELETED"}

    return execute


# ---------- channel：唯一目标真取消 ----------

def test_cancel_unique_target_executes() -> None:
    """唯一候选 + 执行器 → 真执行 + branch=cancelled + ctx(task_type=cancel)。"""
    from services.deterministic.channel import run_deterministic

    calls: list[str] = []
    result = run_deterministic(
        "取消刚才的日历", user_id="u1", session_id="sess",
        target_store=_TargetStore([dict(_BUNDLE)]),
        cancel_executor=_executor(calls),
    )
    assert calls == ["b-existing"]
    assert result["branch"] == "cancelled"
    ctx = result["interp_context"]
    assert ctx is not None
    assert ctx["task_type"] == "cancel"
    target = cast(dict, ctx["target"])
    assert target["bundle_id"] == "b-existing"


def test_cancel_ambiguous_returns_choices() -> None:
    """两候选 → cancel 反问带 target_choices（修复"反问不带精准信息"违反点）。"""
    from services.deterministic.channel import run_deterministic

    calls: list[str] = []
    bundles = [
        {**_BUNDLE, "bundle_id": "b1", "created_at": "2026-11-25T10:01:00+00:00"},
        {**_BUNDLE, "bundle_id": "b2", "created_at": "2026-11-25T10:02:00+00:00"},
    ]
    result = run_deterministic(
        "把桌面那个日历取消掉", user_id="u1", session_id="sess",
        target_store=_TargetStore(bundles), cancel_executor=_executor(calls),
    )
    assert calls == []  # 歧义不执行
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "cancel"
    choices = result["target_choices"]
    assert choices is not None and len(choices) == 2


def test_cancel_without_executor_honestly_asks() -> None:
    """执行器未装配（缺 JWT/S3）→ 诚实反问，绝不假装已取消。"""
    from services.deterministic.channel import run_deterministic

    result = run_deterministic(
        "取消刚才的日历", user_id="u1", session_id="sess",
        target_store=_TargetStore([dict(_BUNDLE)]),
        cancel_executor=None,
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "cancel"
    assert result["interp_context"] is None


# ---------- ChannelRouter：cancelled → 确定性终态 ----------

def test_router_cancelled_branch_maps_to_user_cancelled() -> None:
    """branch=cancelled → FAILED(USER_CANCELLED) 终态，evidence 带 bundle_id。"""
    from services.orchestrator.dispatch.channel_router import ChannelRouter

    seen: list[tuple[str, str]] = []

    def runner(inp: Input, session_id: str, run_id: str) -> dict[str, object]:
        seen.append((session_id, run_id))
        return {
            "branch": "cancelled",
            "generation_path": "deterministic",
            "interp_context": {
                "task_type": "cancel",
                "target": {"bundle_id": "b-existing"},
            },
        }

    router = ChannelRouter(runner, occurrence_sink=lambda *_: seen.append(("occ", "")))
    try:
        state, interp = router.route("sess", "run-1", Input(text="取消刚才的日历", grid=""))
    finally:
        # record() 会设 generation_path_var（ContextVar 线程内跨测试存活）——
        # 复位防泄漏（否则污染 wiring 测试的"请求结束已复位"断言）。
        from services.orchestrator.request_context import generation_path_var

        generation_path_var.set("llm-only")
    assert state is not None and interp is None
    terminal = state.terminal
    assert terminal is not None and terminal.kind is TerminalKind.FAILED
    assert terminal.reason_code == "USER_CANCELLED"
    assert terminal.evidence_ref == "cancel/b-existing"


# ---------- 执行器工厂：fail-open ----------

def test_build_cancel_executor_fails_open_without_jwt(monkeypatch) -> None:
    """缺 JWT_SECRET → 返回 None（与 bundle_pipeline 同纪律，不造假）。"""
    monkeypatch.delenv("JWT_SECRET", raising=False)
    # 缺 S3 配置同样 fail-open：bundle_pipeline 内部 S3EvidenceStore from_env
    # 会抛 ValueError → 工厂捕获返回 None。
    from services.orchestrator.bundle_pipeline import build_cancel_executor

    executor = build_cancel_executor(
        dsn="postgresql://invalid", redis_url="redis://invalid", jwt_secret=None,
    )
    assert executor is None
