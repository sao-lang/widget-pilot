"""生产装配：意图识别 0-LLM 信息准备 runner 工厂（worker 注入 Dispatcher）。

v2 架构（ADR-024 修订）：本 runner 只负责「解释 + 信息准备」，产出 interp_context
交回 Dispatcher 拼接 prompt 由主 LLM 生成代码——不装配成包/沙箱依赖
（成包统一由 llm_artifact 物化管线承担，单一链路）。

诚实纪律：缺依赖（PG/附件 store）时返回 None —— 不造假、不留内存桩冒充生产；
Dispatcher 未注入 runner 即走纯 LLM 链路（fail-open）。本模块零云端 LLM 调用。
"""
from __future__ import annotations

import logging

from packages.agent_core.tools.invoke import load as load_capability
from packages.agent_core.types import Input, JsonObject
from services.control_plane.attachments.pg_stores import PgAttachmentStore
from services.deterministic.channel import run_deterministic

__all__ = ["build_deterministic_runner", "merge_clarification_into_description"]

logger = logging.getLogger(__name__)


def merge_clarification_into_description(inp: Input) -> str:
    """澄清重入：把 grid / clarification_answer 并入解释描述（B4）。

    规则解释器只接 description 文本；用户答「4x4」若只留在 Input.grid 而描述
    仍为原文，会二次判缺 grid → 追问死循环。补入后规则层同一次即收敛。
    """
    supplements = [s for s in (inp.grid, inp.clarification_answer) if s]
    return inp.text + (" " + " ".join(supplements) if supplements else "")


class _SessionWidgetQuery:
    """会话内 widget 查询窄口（channel.session_query 协议实现，PgBundleStore 适配）。"""

    def __init__(self, bundle_store) -> None:
        self._store = bundle_store

    def list_session_widgets(self, user_id: str, session_id: str, limit: int) -> list[JsonObject]:
        return self._store.list_by_session(user_id, session_id, None, limit)


def build_deterministic_runner(*, dsn: str) -> object | None:
    """装配真实信息准备 runner；依赖不全返回 None（fail-open 到纯 LLM，非造假）。

    依赖：PG（bundle 定位 + 附件索引）。素材读取（图片 data URL）由 worker 注入
    ``asset_reader``（S3EvidenceStore）；缺 S3 配置时素材准备跳过（占位符不出现在
    prompt，诚实降级为纯文本生成，不阻断任务）。
    """
    try:
        from services.control_plane.bundles.pg_store import PgBundleStore

        bundle_store = PgBundleStore(dsn)
    except Exception as exc:  # noqa: BLE001 - 依赖缺失不启用通道（fail-open）
        logger.warning("信息准备 runner 未启用：bundle store 构造失败 %s", exc)
        return None

    attachment_store = PgAttachmentStore(dsn)
    session_query = _SessionWidgetQuery(bundle_store)
    asset_reader = _asset_reader()

    def runner(inp: Input, session_id: str, run_id: str) -> dict[str, object]:
        from services.orchestrator.attachment_refs import resolve_attachments

        # 澄清重入：用户回答（如「4x4」）必须并入解释输入，否则规则层再次判缺
        # grid → 追问死循环（review B4）；拼接逻辑抽成纯函数以便真实测。
        return dict(run_deterministic(
            merge_clarification_into_description(inp),
            user_id=inp.context_user_id or "",
            session_id=session_id,
            attachments=tuple(resolve_attachments(inp.attachments, attachment_store)),
            load_fn=load_capability,
            target_store=bundle_store,
            asset_reader=asset_reader,
            session_query=session_query,
        ))

    return runner


def _asset_reader():
    """素材读取端口（S3 配置缺失返回 None → 图片素材跳过，诚实降级）。"""
    try:
        from services.sandbox_runner.ports import S3EvidenceStore

        return S3EvidenceStore()
    except Exception as exc:  # noqa: BLE001 - S3 缺失属环境阻断，素材降级
        logger.warning("素材读取未启用：S3 配置缺失 %s", exc)
        return None
