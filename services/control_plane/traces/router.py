"""M18 REST 路由（全部只读；导出落缓存对象 + 审计留证，I1/I4/I5）。

挂载：`register_trace_routes(app, dsn, current_user)`（main.py 装配，
current_user 为 create_app 的 JWT 闭包——与 governance 路由同模式）。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from packages.agent_core.errors import CoreError
from packages.contracts.types import ApiEnvelope, JsonObject
from services.control_plane.traces.aggregator import (
    build_trace_view,
    export_trace,
    list_session_traces,
)


def _envelope(data: JsonObject) -> ApiEnvelope:
    """统一成功响应包装（基线 §5.1）。"""
    return {
        "code": "OK", "message": "OK", "traceId": "",
        "retryable": False, "data": data,
    }


def _not_found(trace_id: str) -> HTTPException:
    """404（I5：不区分存在性泄漏——统一 NOT_FOUND 文案）。"""
    return HTTPException(404, {"code": "NOT_FOUND", "message": trace_id[:0] or "not found"})


def _forbidden() -> HTTPException:
    """403（I5：不区分「不存在/无权限」）。"""
    return HTTPException(403, {"code": "FORBIDDEN", "message": "forbidden"})


class TraceExportOut(BaseModel):
    """导出响应（§4.1）。"""

    download_url: str
    expires_in: int
    export_ref: str
    content_hash: str


class UserLike(Protocol):
    """JWT 闭包注入的 user 最小形态（结构化子类型，UserRow 满足）。"""

    id: str


def register_trace_routes(
    app: FastAPI,
    dsn: str,
    current_user: Callable[[str | None], UserLike],
) -> None:
    """挂 M18 trace 只读路由（user 依赖注入强制 JWT 鉴权）。"""
    from fastapi import Depends

    CurrentUser = Depends(current_user)

    @app.get("/api/traces")
    def search_traces_route(
        user: UserLike = CurrentUser,
        since: str | None = None,
        until: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        node_type: str | None = None,
        importance: str | None = None,
        limit: int = 100,
    ) -> ApiEnvelope:
        """ADR-028 目标11：跨会话 trace 查询（日期/会话/任务/节点/分级筛选）。"""
        from services.control_plane.traces.aggregator import search_traces

        return _envelope(search_traces(
            dsn, user.id, since=since, until=until, session_id=session_id,
            task_id=task_id, node_type=node_type, importance=importance,
            limit=limit,
        ))

    @app.get("/api/traces/{trace_id}")
    def get_trace(trace_id: str, user: UserLike = CurrentUser) -> ApiEnvelope:
        """主体查询：四表聚合 TraceView（越权 403，I5）。"""
        uid = user.id
        try:
            view = build_trace_view(dsn, trace_id, uid)
        except PermissionError:
            raise _forbidden() from None
        except LookupError:
            raise _not_found(trace_id) from None
        return _envelope(view.model_dump())

    @app.get("/api/sessions/{session_id}/traces")
    def list_traces(session_id: str, user: UserLike = CurrentUser) -> ApiEnvelope:
        """会话 trace 清单（R8：多次 Run 的 trace 汇总）。"""
        uid = user.id
        try:
            items = list_session_traces(dsn, session_id, uid)
        except PermissionError:
            raise _forbidden() from None
        return _envelope(items)

    @app.get("/api/traces/{trace_id}/export")
    def export(trace_id: str, user: UserLike = CurrentUser) -> ApiEnvelope:
        """幂等导出证据包（I4 hash 校验失败 422；V17 幂等）。"""
        uid = user.id
        try:
            result = export_trace(dsn, trace_id, uid)
        except PermissionError:
            raise _forbidden() from None
        except LookupError:
            raise _not_found(trace_id) from None
        except CoreError as exc:
            # I4：hash 链校验失败 → 422 CONTRACT_MISMATCH；存储不可用 → 503 retryable
            if exc.code == "CONTRACT_MISMATCH":
                raise HTTPException(
                    422, {"code": "CONTRACT_MISMATCH", "message": str(exc)}
                ) from exc
            raise HTTPException(
                503, {"code": "MODEL_ERROR", "message": "storage unavailable, retry later"}
            ) from exc
        return _envelope(result)

    @app.get("/api/traces/{trace_id}/align")
    def align(trace_id: str, user: UserLike = CurrentUser) -> ApiEnvelope:
        """对齐表分段拉取（调试/大 trace；mapping 单调）。"""
        uid = user.id
        try:
            view = build_trace_view(dsn, trace_id, uid)
        except PermissionError:
            raise _forbidden() from None
        except LookupError:
            raise _not_found(trace_id) from None
        return _envelope({
            "mapping": [entry.model_dump() for entry in view.alignment],
        })


