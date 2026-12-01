"""公共装配：真实成包管线（BundleService / S3EvidenceStore / DockerCliRunner）工厂。

ADR-021 抽取：build_deterministic_runner 与 build_llm_artifact_sink 需要同一套
真实装配（PgBundleStore/BundleService/S3EvidenceStore/DockerCliRunner 及其事件
扇出依赖），此前各自内联会漂移成两份复制粘贴——统一收口到本工厂供两处调用。

诚实纪律与 build_deterministic_runner 完全一致：
- 缺 JWT_SECRET（BundleService confirm_secret 必填）、依赖模块缺失或缺 S3 配置
  时返回 None —— 不造假、不留内存桩冒充生产，调用方按 fail-open 处置。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from services.control_plane.bundles.service import BundleService
    from services.sandbox_runner.ports import DockerCliRunner, S3EvidenceStore

__all__ = ["BundlePipeline", "build_bundle_pipeline", "build_cancel_executor"]

logger = logging.getLogger(__name__)


class BundlePipeline(NamedTuple):
    """一套真实成包管线的具名装配结果（消费方按名取用，不感知构造细节）。"""

    bundle_service: BundleService
    """M09 成包服务（assemble 以三门禁全过为前提，缺一不可的真实端口已注入）。"""
    evidence_store: S3EvidenceStore
    """证据对象存储（validate_and_test 的 evidence_store 与 source_store 同源）。"""
    docker_runner: DockerCliRunner
    """一次性沙箱容器执行器（宿主机直调 Docker CLI）。"""


def build_bundle_pipeline(
    *, dsn: str, redis_url: str, jwt_secret: str | None
) -> BundlePipeline | None:
    """装配真实成包管线；依赖不全返回 None（fail-open，与原工厂逐字同纪律）。

    Args:
        dsn: PG 连接串（PgBundleStore / PgAuditLedger / 偏好与程序记忆 Store）。
        redis_url: Redis 连接串（artifact 事件扇出 + seq 分配器）。
        jwt_secret: BundleService confirm_secret 的 HMAC 密钥；空/None 即未启用。

    Returns:
        具名装配结果；缺 JWT_SECRET / 依赖模块 / S3 配置时返回 None。
    """
    if not jwt_secret:
        logger.warning("成包管线未启用：缺 JWT_SECRET（BundleService confirm_secret 必填）")
        return None
    try:
        from services.control_plane.audit.pg_ledger import PgAuditLedger
        from services.control_plane.bundles.adoption import M07ArtifactAdoption
        from services.control_plane.bundles.corpus_link import AuditBackedCorpusLink
        from services.control_plane.bundles.m04_events import M04ArtifactSink
        from services.control_plane.bundles.pg_store import PgBundleStore
        from services.control_plane.bundles.service import BundleService
        from services.orchestrator.adapters import RedisEventBus, make_event_decoder
        from services.orchestrator.memory.pg_stores import (
            PgPreferenceStore,
            PgProcedureStore,
        )
        from services.orchestrator.tasks.events import (
            HistorySeqWatermark,
            RedisSeqAllocator,
        )
        from services.sandbox_runner.ports import DockerCliRunner, S3EvidenceStore
    except ImportError as exc:  # 依赖模块缺失 → 不启用
        logger.warning("成包管线未启用：依赖模块缺失 %s", exc)
        return None

    try:
        evidence = S3EvidenceStore()  # 缺 S3_* env 时 from_env fail-fast
    except Exception as exc:  # noqa: BLE001 - S3 缺失属环境阻断，调用方 fail-open
        logger.warning("成包管线未启用：S3 配置缺失 %s", exc)
        return None

    # 统一 seq 域（2026-11-27）：artifact 事件经同一域 seq 分配，且必须双写
    # PG 历史——旧装配 bus 未注入 history，artifact/notice 永不进
    # agent_event_history（历史分页/trace 聚合看不到 artifact）。
    from services.control_plane.sessions.pg_history import PgEventHistoryStore
    from services.orchestrator.deps import _DEFAULT_SSE_WINDOW

    history_store = PgEventHistoryStore(dsn)
    bus = RedisEventBus(
        redis_url, _DEFAULT_SSE_WINDOW, make_event_decoder(),
        history=history_store,
    )
    audit = PgAuditLedger(dsn)
    bundle_service = BundleService(
        store=PgBundleStore(dsn),
        audit=audit,
        events=M04ArtifactSink(
            bus,
            RedisSeqAllocator(redis_url, watermark=HistorySeqWatermark(history_store)),
        ),
        corpus=AuditBackedCorpusLink(audit),
        preference_revocation=PgPreferenceStore(dsn),
        adoption=M07ArtifactAdoption(PgPreferenceStore(dsn), PgProcedureStore(dsn)),
        confirm_secret=jwt_secret,
    )
    return BundlePipeline(
        bundle_service=bundle_service,
        evidence_store=evidence,
        docker_runner=DockerCliRunner(),
    )


def build_cancel_executor(*, dsn: str, redis_url: str, jwt_secret: str | None):
    """对话取消执行器（2026-12-01 审计修复：cancel_target 反问后无消费方）。

    返回 ``cancel(bundle_id, user_id, session_id) -> JsonObject``：签发删除
    二次确认 token（HMAC，与 REST 同口径——对话内的明确取消语义即用户确认）
    → BundleService.delete（状态机 + 审计 + 采纳撤销联动）→ 任务行 CANCELLED。
    依赖不全返回 None（fail-open，调用方诚实降级为反问）。
    """
    pipeline = build_bundle_pipeline(dsn=dsn, redis_url=redis_url, jwt_secret=jwt_secret)
    if pipeline is None:
        return None
    from packages.agent_core.types import JsonObject
    from services.orchestrator.tasks.pg_stores import PgGenerationTaskStore

    tasks = PgGenerationTaskStore(dsn)

    def cancel(bundle_id: str, user_id: str, session_id: str) -> JsonObject:
        token, _ = pipeline.bundle_service.issue_delete_confirm(bundle_id, user_id)
        out = pipeline.bundle_service.delete(bundle_id, user_id, token)
        # 任务行补一条 CANCELLED（bundle 删除不可逆；任务面板/续做定位同步收口）。
        for row in tasks.list_by_session(session_id):
            if str(getattr(row, "current_bundle_ref", "") or "") == bundle_id:
                tasks.update_state(str(getattr(row, "id", "")), "CANCELLED",
                                   reason_code="USER_CANCELLED")
        return out

    return cancel
