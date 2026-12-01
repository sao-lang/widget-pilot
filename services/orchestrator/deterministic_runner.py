"""生产装配：意图解析三层分流通道 runner 工厂（worker 注入 Dispatcher）。

v2 架构（ADR-024 修订）+ ADR-032 三层分流：本 runner 只负责「分流 + 解析 +
信息准备」，产出 interp_context 交回 Dispatcher 拼接 prompt 由主 LLM 生成代码
——不装配成包/沙箱依赖（成包统一由 llm_artifact 物化管线承担，单一链路）。

ADR-032：cloud_fc 云端 cheap tier 解析中间层已物理删除；第二层 = 本地 SLM
（0.6B–1.7B 约束解码 + judge + 一次重试），两路失败交 run() 主 LLM 兜底。

诚实纪律：缺依赖（PG/附件 store）时返回 None —— 不造假、不留内存桩冒充生产；
Dispatcher 未注入 runner 即走纯 LLM 链路（fail-open）。本模块零云端 LLM 调用
（SLM 是本地推理；主 LLM 兜底只是信息准备标记，不调云端解析）。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any, cast

from packages.agent_core.tools.invoke import load as load_capability
from packages.agent_core.types import Input, JsonObject, JsonValue
from services.control_plane.attachments.pg_stores import PgAttachmentStore
from services.deterministic.channel import run_deterministic

if TYPE_CHECKING:
    from packages.agent_core.injection import Tracer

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

    def list_session_widgets(
        self, user_id: str, session_id: str, limit: int
    ) -> list[JsonObject]:
        return self._store.list_by_session(user_id, session_id, None, limit)


# gateway 收窄为 ModelGateway 而非 object：CloudFcInterpreter 构造需要该 Protocol，
# 运行期注入值不变，仅补齐静态类型契约（ADR-030 complete 签名含 tools 后）。
def build_deterministic_runner(
    *,
    dsn: str,
    tracer: Tracer | None = None,
    seq_allocator=None,
    cancel_executor=None,
    slm: object | None = None,
) -> object | None:
    """装配真实信息准备 runner；依赖不全返回 None（fail-open 到纯 LLM，非造假）。

    依赖：PG（bundle 定位 + 附件索引）。素材读取（图片 data URL）由 worker 注入
    ``asset_reader``（S3EvidenceStore）；缺 S3 配置时素材准备跳过（占位符不出现在
    prompt，诚实降级为纯文本生成，不阻断任务）。ADR-032：``tracer``/``seq_allocator``
    注入即启用解析管线 span（COMPLEXITY_ROUTE/KEYWORD_PARSE/DB_ENRICH/CLARIFY/
    LOCAL_PARSE/LOCAL_JUDGE/RETRY/MAIN_LLM_FALLBACK）；``gateway`` 参数已随
    cloud_fc 物理删除移除（2026-12-01 修复：同步更新测试装配调用，真跑矩阵恢复）。
    ``slm``：本地 SLM 解析层注入点（ADR-033：integration 扇出用例经真实通道，
    注入 tests/support FakeSlmBackend 显式替身，不依赖 Ollama 在场）；
    None → 生产形态 OllamaBackend。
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
    # ADR-028 目标2：任务行定位 + 任务书读取（缺 PG 表时降级——channel 走
    # 既有 bundle 定位语义，不造假）。
    task_locator = _SessionTaskLocator(dsn)
    brief_reader = _brief_reader(dsn)
    # ADR-032：本地 SLM 解析层（懒加载；权重/推理库缺失时层不可用，
    # 诚实降级主 LLM 兜底——禁止假模型顶替）。ADR-033：测试可显式注入替身。
    slm = slm if slm is not None else _slm_interpreter()
    trace_span = _make_trace_span(tracer, seq_allocator)

    def runner(inp: Input, session_id: str, run_id: str) -> dict[str, object]:
        from services.orchestrator.attachment_refs import resolve_attachments

        # 澄清重入：用户回答（如「4x4」）必须并入解释输入，否则规则层再次判缺
        # grid → 追问死循环（review B4）；拼接逻辑抽成纯函数以便真实测。
        return dict(
            run_deterministic(
                merge_clarification_into_description(inp),
                user_id=inp.context_user_id or "",
                session_id=session_id,
                attachments=tuple(
                    resolve_attachments(inp.attachments, attachment_store)
                ),
                load_fn=load_capability,
                target_store=bundle_store,
                asset_reader=asset_reader,
                session_query=session_query,
                task_locator=task_locator,
                brief_reader=brief_reader,
                # ADR-028 目标8：附件角色确认答复进通道（确认结果写回任务书）。
                clarification_answer=inp.clarification_answer or "",
                slm=slm,
                trace_span=trace_span,
                # 2026-12-01 审计修复：对话取消闭环——唯一目标经执行器真取消
                # （bundle 删除 + 任务行 CANCELLED）；未注入 → 诚实反问不假装。
                cancel_executor=cancel_executor,
            )
        )

    return runner


def _make_trace_span(
    tracer: Tracer | None, seq_allocator,
) -> Callable[..., AbstractContextManager[Any]]:
    """解析管线 span 工厂：与 DISPATCH/_trace_span 同域同构（seq 与事件同计数器）。

    tracer/seq_allocator 缺失 → no-op（观测缺失不阻断业务，不编造归属）。
    """

    def factory(
        node: str, session_id: str = "", **attrs: object,
    ) -> AbstractContextManager[Any]:
        if tracer is None or seq_allocator is None:
            return contextlib.nullcontext()
        try:
            seq = seq_allocator.next(session_id)
        except Exception:  # noqa: BLE001 - seq 分配失败不阻断业务
            return contextlib.nullcontext()
        return tracer.span(
            node,
            seq=seq,
            session_id=session_id,
            **cast("dict[str, JsonValue]", attrs),
        )

    return factory


def _slm_interpreter():
    """本地 SLM 解析层装配（ADR-032 第二层；懒加载，缺权重诚实降级）。"""
    from services.guardrails.interpreter.local_slm import LocalSlmInterpreter

    return LocalSlmInterpreter()


class _SessionTaskLocator:
    """任务行定位窄口适配（channel.TaskLocator 协议 ← PgTaskStore）。"""

    def __init__(self, dsn: str) -> None:
        try:
            from services.orchestrator.tasks.pg_stores import (
                PgGenerationTaskStore as PgTaskStore,
            )

            self._store = PgTaskStore(dsn)
        except Exception as exc:  # noqa: BLE001 - 依赖缺失降级为 None 行为
            logger.warning("任务行定位未启用：%s", exc)
            self._store = None

    def list_by_session(self, session_id: str) -> list[JsonObject]:
        if self._store is None:
            return []
        from dataclasses import asdict

        return [dict(asdict(row)) for row in self._store.list_by_session(session_id)]

    def list_by_user(self, user_id: str, limit: int = 10) -> list[JsonObject]:
        """ADR-028 Open④：跨会话续做——按用户列出任务（来源会话最近优先）。"""
        if self._store is None:
            return []
        from dataclasses import asdict

        return [dict(asdict(row)) for row in self._store.list_by_user(user_id, limit)]


def _brief_reader(dsn: str):
    """任务书读取窄口（PG 表缺失返回 None → channel 走无任务书语义）。"""
    try:
        from services.orchestrator.tasks.brief_store import PgTaskBriefStore

        return PgTaskBriefStore(dsn)
    except Exception as exc:  # noqa: BLE001 - 依赖缺失诚实降级
        logger.warning("任务书读取未启用：%s", exc)
        return None


def _asset_reader():
    """素材读取端口（S3 配置缺失返回 None → 图片素材跳过，诚实降级）。"""
    try:
        from services.sandbox_runner.ports import S3EvidenceStore

        return S3EvidenceStore()
    except Exception as exc:  # noqa: BLE001 - S3 缺失属环境阻断，素材降级
        logger.warning("素材读取未启用：S3 配置缺失 %s", exc)
        return None
