"""M09 bundles REST 路由（§4.1 六端点，挂到 control-plane create_app）。

纯服务端能力：前端只提供操作入口，user_id 从 JWT 取（不信任前端传参），
越权/不存在由 BundleService 折叠为 403/404。删除必须带 confirm_token。
返回统一信封 { code, message, traceId, retryable, evidenceRef, data }。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from packages.contracts.types import ApiEnvelope, JsonObject, JsonValue
from services.control_plane.accounts.stores import UserRow
from services.control_plane.bundles.errors import BundleError
from services.control_plane.bundles.ports import bundle_error_to_http
from services.control_plane.bundles.service import BundleService

# 二次确认 token 有效期（§6.3 推导 TTL 120s）。
_CONFIRM_TTL_SECONDS = 120


class DeleteReq(BaseModel):
    """删除请求体（§4.1 confirm_token 二次确认）。"""

    model_config = ConfigDict(extra="forbid")
    confirm_token: str = ""


class RollbackReq(BaseModel):
    """回滚请求体（§4.1 target_version_id 可选）。"""

    model_config = ConfigDict(extra="forbid")
    target_version_id: str | None = None


def _ok(data: JsonValue) -> ApiEnvelope:
    """成功响应信封（完整字段）。"""
    return {
        "code": "OK",
        "message": "OK",
        "traceId": uuid4().hex,
        "retryable": False,
        "data": data,
    }


def _handle(exc: BundleError) -> HTTPException:
    """领域异常 → HTTPException（§5.4 映射）。"""
    code_http, biz_code = bundle_error_to_http(exc)
    return HTTPException(code_http, {"code": biz_code, "message": exc.message})


def register_bundle_routes(
    app: FastAPI,
    service: BundleService,
    current_user: Callable[[str | None], UserRow],
    content_reader: Callable[[str], bytes | None] | None = None,
) -> None:
    """把 bundles 端点挂到 app（current_user 为 create_app 内的 JWT 鉴权闭包）。

    Args:
        app: FastAPI 实例。
        service: 已注入真实依赖的 BundleService。
        current_user: JWT 鉴权依赖函数（Header 注入由 FastAPI 闭包处理）。
        content_reader: 对象存储原始读取端口（2026-11-27 浏览器冒烟补齐：
            ``GET /api/bundles/{id}/content`` 产物内容下发，前端 iframe srcdoc
            渲染依赖它）；None 时该端点返回 503（部署形态诚实降级，非造假）。
    """
    CurrentUser = Depends(current_user)

    @app.get("/api/bundles")
    def list_bundles(
        user: UserRow = CurrentUser,
        state: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> ApiEnvelope:
        """列出本人产物（按 user_id 隔离）。

        2026-11-27 真实浏览器冒烟修复：前端控件墙以 ``state=``（空串）表示
        「全部」，API 必须把空串归一为 None（不过滤），否则墙恒为空。
        """
        items = service.list_bundles(user.id, (state.strip() or None) if state else None, limit)
        return _ok(cast(JsonValue, {"items": items, "next_cursor": ""}))

    @app.get("/api/bundles/{bundle_id}")
    def get_bundle(bundle_id: str, user: UserRow = CurrentUser) -> ApiEnvelope:
        """只读单包（越权 403）。"""
        try:
            return _ok(service.get(bundle_id, user.id))
        except BundleError as exc:
            raise _handle(exc) from exc

    @app.post("/api/bundles/{bundle_id}/install")
    def install_bundle(bundle_id: str, user: UserRow = CurrentUser) -> ApiEnvelope:
        """安装（幂等）。"""
        try:
            bundle = service.install(bundle_id, user.id)
            return _ok({"bundle_id": bundle_id, "state": bundle["state"]})
        except BundleError as exc:
            raise _handle(exc) from exc

    @app.post("/api/bundles/{bundle_id}/delete")
    def delete_bundle(
        bundle_id: str, req: DeleteReq, user: UserRow = CurrentUser
    ) -> ApiEnvelope:
        """删除（二次确认 + 不可逆）。"""
        try:
            bundle = service.delete(bundle_id, user.id, req.confirm_token)
            return _ok({"bundle_id": bundle_id, "state": bundle["state"]})
        except BundleError as exc:
            raise _handle(exc) from exc

    @app.get("/api/bundles/{bundle_id}/delete-confirm")
    def delete_confirm(bundle_id: str, user: UserRow = CurrentUser) -> ApiEnvelope:
        """取短期 confirm_token（§4.1 Q4）：服务端签发并绑定 user + bundle。"""
        try:
            token, expires_at = service.issue_delete_confirm(bundle_id, user.id)
        except BundleError as exc:
            raise _handle(exc) from exc
        return _ok({"confirm_token": token, "expires_at": expires_at})

    @app.post("/api/bundles/{bundle_id}/rollback")
    def rollback_bundle(
        bundle_id: str, req: RollbackReq, user: UserRow = CurrentUser
    ) -> ApiEnvelope:
        """回滚（沿用上一版编译产物）。"""
        try:
            bundle = service.rollback(bundle_id, user.id, req.target_version_id)
            versions = bundle.get("versions", [])
            current: JsonValue = {}
            if isinstance(versions, list) and versions:
                current = versions[-1]
            return _ok(
                {
                    "bundle_id": bundle_id,
                    "version_id": (
                        str(current.get("version_id", ""))
                        if isinstance(current, dict)
                        else ""
                    ),
                    "compiled_ref": (
                        str(current.get("compiled_ref", ""))
                        if isinstance(current, dict)
                        else ""
                    ),
                }
            )
        except BundleError as exc:
            raise _handle(exc) from exc

    @app.get("/api/bundles/{bundle_id}/preview")
    def preview_bundle(bundle_id: str, user: UserRow = CurrentUser) -> ApiEnvelope:
        """预览（srcdoc_ref + WidgetRuntime）。"""
        try:
            return _ok(service.preview(bundle_id, user.id))
        except BundleError as exc:
            raise _handle(exc) from exc

    @app.get("/api/bundles/{bundle_id}/content")
    def bundle_content(bundle_id: str, user: UserRow = CurrentUser) -> Any:
        """产物内容下发（2026-11-27 浏览器冒烟补齐的未完成功能）。

        把 ``compiled.content_ref`` 指向的 compiled.js（esbuild IIFE，自挂载
        ``#root``）读出并包成自包含 HTML 文档（CSP 以 meta 注入，与前端
        buildWidgetDoc 同构），供控件墙 iframe srcdoc 直接渲染。
        """
        from fastapi import Response

        from services.control_plane.bundles.runtime import build_csp

        if content_reader is None:
            raise HTTPException(
                503, {"code": "CONTENT_UNAVAILABLE", "message": "对象存储未挂载"}
            )
        try:
            bundle = service.get(bundle_id, user.id)
        except BundleError as exc:
            raise _handle(exc) from exc
        compiled = bundle.get("compiled")
        if not isinstance(compiled, dict):
            raise HTTPException(404, {"code": "NO_COMPILED", "message": "产物无编译件"})
        key = str(compiled.get("content_ref", ""))
        if key == "":
            raise HTTPException(404, {"code": "NO_COMPILED", "message": "产物无编译件"})
        js = content_reader(key)
        if js is None:
            raise HTTPException(404, {"code": "NO_COMPILED", "message": "产物内容不存在"})
        # 内联防早闭合：esbuild 产物按字符串语义转义 "</script"（"\/" 等价 "/"）。
        safe_js = js.decode("utf-8", errors="strict").replace("</script", "<\\/script")
        meta = f'<meta http-equiv="Content-Security-Policy" content="{build_csp()}">'
        # 2026-11-27 浏览器冒烟补齐：全仓此前没有任何 widget:ready 生产者
        # （桥接契约与前端监听俱在，发送方缺失）——harness 在挂载完成后按
        # BRIDGE_MESSAGES 契约上报 ready，前端 render_timeout 熔断据此解除。
        # manifest 契约形态为 JSON 对象；cast 仅收窄静态类型，or {} 缺省行为不变
        grid = str(cast(JsonObject, bundle.get("manifest") or {}).get("grid", "2x2"))
        ready_js = (
            "window.addEventListener('load',function(){"
            f"parent.postMessage({{kind:'widget:ready',bundle_id:'{bundle_id}',grid:'{grid}'}},'*');"
            "});"
        )
        html = (
            "<!doctype html><html><head>" + meta + "</head>"
            '<body style="margin:0"><div id="root"></div>'
            "<script>" + safe_js + "</script>"
            "<script>" + ready_js + "</script></body></html>"
        )
        return Response(html, media_type="text/html; charset=utf-8")

    @app.get("/api/bundles/{bundle_id}/evidence")
    def evidence_bundle(bundle_id: str, user: UserRow = CurrentUser) -> ApiEnvelope:
        """证据聚合（spec/manifest/校验/沙箱/trace）。"""
        try:
            return _ok(service.evidence(bundle_id, user.id))
        except BundleError as exc:
            raise _handle(exc) from exc
