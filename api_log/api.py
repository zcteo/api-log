"""会话记录的 HTTP 接口与页面路由。

路由前缀、静态资源、鉴权密钥和首页地址全部来自 ``capture.cfg``，
因此同一个模块既可作为独立代理的一部分，也可被宿主进程内集成。

鉴权使用配置里的 ``access_key``，通过 HttpOnly Cookie 或
``Authorization: Bearer`` 访问；密钥为空时允许匿名查看。Cookie 里
只放签名后的过期时间，不出现明文密钥。
"""

import hashlib
import hmac
import json
import re
import time
from html import escape as html_escape
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles

from .compat import to_thread
from .config import normalize_prefix
from .restart import RESTART_GRACE_SECONDS
from .version import __version__

DEFAULT_PREFIX = "/api-log"
DEFAULT_COOKIE_NAME = "api_log_session"
MAX_AUTH_BODY_BYTES = 8192
MAX_DELETE_BODY_BYTES = 64 * 1024
MAX_DELETE_SESSIONS = 1000
SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
ASSET_DIR_NAME = "assets"
DEFAULT_STATIC_DIR = Path(__file__).resolve().parent / "static"


class ScopedGZipMiddleware:
    """只对会话页/接口启用 HTTP gzip，避免影响 /v1 流式代理。"""

    def __init__(self, app, paths=(DEFAULT_PREFIX,), minimum_size=1024):
        self.app = app
        self.paths = tuple(paths)
        self.gzip_app = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        matched = any(
            prefix == "/"
            or path == prefix
            or path.startswith(prefix + "/")
            for prefix in self.paths
        )
        if matched:
            await self.gzip_app(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def _error(status_code, message):
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": "api_log_error"}},
    )


def _render_page(static_dir, prefix, asset_prefix, home_url):
    page = (Path(static_dir) / "sessions.html").read_text(encoding="utf-8")
    home_link = (
        '<a class="button" href="'
        + html_escape(home_url, quote=True)
        + '">返回首页</a>'
        if home_url
        else ""
    )
    return (
        page.replace("{{PREFIX}}", prefix)
        .replace("{{ASSET_PREFIX}}", asset_prefix)
        .replace("{{HOME_LINK}}", home_link)
        .replace("{{VERSION}}", __version__)
    )


def create_router(capture, restart=None):
    """构建会话页与 API 路由。

    ``capture`` 是 ``SessionCapture``/``SessionRecorder`` 实例。路由前缀、
    鉴权密钥、首页地址、Cookie 名称和静态目录全部来自 ``capture.cfg``。

    ``restart`` 只在独立入口中绑定过 Uvicorn Server；集成部署传入
    ``None`` 或未绑定的控制器，重启接口与页面入口都保持禁用。
    """
    cfg = capture.cfg
    prefix = normalize_prefix(getattr(cfg, "route_prefix", DEFAULT_PREFIX))
    home_url = getattr(cfg, "home_url", "/")
    static_dir = DEFAULT_STATIC_DIR
    asset_prefix = prefix.rstrip("/") + "/" + ASSET_DIR_NAME
    cookie_path = prefix
    cookie_name = getattr(cfg, "cookie_name", DEFAULT_COOKIE_NAME)

    router = APIRouter(prefix=prefix, tags=["sessions"])

    def _access_key():
        # 运行时仍以 capture.cfg 为准，便于宿主热更新或测试替换配置。
        return getattr(capture.cfg, "access_key", "") or ""

    def _access_required():
        return bool(_access_key())

    def _sign(expiry):
        key = _access_key().encode("utf-8")
        message = f"sessions:{expiry}".encode("ascii")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def _make_cookie_value():
        expiry = int(time.time()) + int(capture.cfg.auth_ttl_seconds)
        return f"v1.{expiry}.{_sign(expiry)}"

    def _valid_cookie(value):
        if not value or not isinstance(value, str):
            return False
        parts = value.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return False
        try:
            expiry = int(parts[1])
        except ValueError:
            return False
        if expiry < int(time.time()):
            return False
        expected = _sign(expiry)
        return hmac.compare_digest(parts[2], expected)

    def _bearer_valid(request):
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return False
        token = header[7:].strip()
        key = _access_key()
        if not key or not token:
            return False
        try:
            return hmac.compare_digest(token, key)
        except (TypeError, UnicodeError):
            return False

    def require_auth(request: Request):
        if not capture.enabled:
            raise HTTPException(
                status_code=503, detail="Session recording is disabled"
            )
        if not _access_required():
            return
        if _valid_cookie(request.cookies.get(cookie_name)):
            return
        if _bearer_valid(request):
            return
        raise HTTPException(status_code=401, detail="Unauthorized")

    def _restart_available():
        # 独立部署 + 已绑定 Uvicorn + 配置了访问密钥才允许重启。
        return (
            restart is not None
            and restart.enabled
            and _access_required()
        )

    def _restart_enabled():
        # 请求已接受后，页面不再显示可重启状态；重复请求仍返回 202。
        return _restart_available() and not restart.requested

    @router.get("")
    @router.get("/")
    async def sessions_page():
        return HTMLResponse(
            _render_page(static_dir, prefix, asset_prefix, home_url)
        )

    @router.get("/status")
    async def sessions_status():
        return JSONResponse(
            {
                "enabled": bool(capture.enabled),
                "access_required": _access_required(),
                "auth_ttl_seconds": int(capture.cfg.auth_ttl_seconds),
                "prefix": prefix,
                "boot_id": restart.boot_id if restart is not None else "",
                "restart_enabled": _restart_enabled(),
                "restart_grace_seconds": RESTART_GRACE_SECONDS,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/auth")
    async def sessions_auth(request: Request):
        if not capture.enabled:
            return _error(503, "Session recording is disabled")
        if not _access_required():
            return JSONResponse({"ok": True, "anonymous": True})

        content_type = (
            request.headers.get("content-type", "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        if content_type != "application/json":
            return _error(415, "Auth requires application/json")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_AUTH_BODY_BYTES:
                return _error(413, "Auth request is too large")
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            return _error(400, "Invalid auth request")
        key = payload.get("key") if isinstance(payload, dict) else None
        try:
            key_bytes = key.encode("utf-8") if isinstance(key, str) else b""
        except UnicodeError:
            key_bytes = b""
        if not key_bytes or not hmac.compare_digest(
            key_bytes, _access_key().encode("utf-8")
        ):
            return _error(403, "Invalid access key")

        response = JSONResponse(
            {
                "ok": True,
                "expires_in": int(capture.cfg.auth_ttl_seconds),
            }
        )
        response.set_cookie(
            cookie_name,
            _make_cookie_value(),
            max_age=int(capture.cfg.auth_ttl_seconds),
            path=cookie_path,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response

    @router.post("/logout")
    async def sessions_logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(cookie_name, path=cookie_path)
        return response

    @router.post("/restart", dependencies=[Depends(require_auth)])
    async def sessions_restart(request: Request):
        if not _restart_available():
            return _error(
                503,
                "Restart is only available when api-log runs standalone "
                "with access_key configured",
            )
        content_type = (
            request.headers.get("content-type", "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        if content_type != "application/json":
            return _error(415, "Restart requires application/json")
        # 读取并限制请求体，避免空响应或超大请求影响退出流程。
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_AUTH_BODY_BYTES:
                return _error(413, "Restart request is too large")
            body.extend(chunk)
        if body.strip():
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeError, RecursionError):
                return _error(400, "Invalid restart request")
            if not isinstance(payload, dict):
                return _error(400, "Invalid restart request")

        background = None
        if not restart.requested:
            restart.requested = True
            background = BackgroundTask(restart.stop_server)
        return JSONResponse(
            status_code=202,
            content={"status": "restarting", "boot_id": restart.boot_id},
            headers={"Cache-Control": "no-store"},
            background=background,
        )

    @router.get("/api/whoami")
    async def whoami(request: Request, _=Depends(require_auth)):
        return {
            "ok": True,
            "anonymous": not _access_required(),
            "cookie_valid": _valid_cookie(request.cookies.get(cookie_name)),
        }

    @router.get("/api/filters", dependencies=[Depends(require_auth)])
    async def filter_options():
        return await to_thread(capture.store.filter_options)

    @router.get("/api/stats", dependencies=[Depends(require_auth)])
    async def stats():
        return await to_thread(capture.store.stats)

    @router.get("/api/sessions", dependencies=[Depends(require_auth)])
    async def list_sessions(
        limit: int = Query(30, ge=1, le=100),
        offset: int = Query(0, ge=0),
        cursor: Optional[str] = Query(None, max_length=256),
        user: Optional[str] = Query(None, max_length=128),
        model: Optional[str] = Query(None, max_length=128),
        q: Optional[str] = Query(None, max_length=200),
        from_ts: Optional[float] = Query(None, alias="from"),
        to_ts: Optional[float] = Query(None, alias="to"),
    ):
        return await to_thread(
            capture.store.list_sessions,
            limit=limit,
            offset=offset,
            cursor=cursor,
            user=user,
            model=model,
            query=q,
            ts_from=from_ts,
            ts_to=to_ts,
        )

    @router.post("/api/sessions/delete", dependencies=[Depends(require_auth)])
    async def delete_sessions(request: Request):
        content_type = (
            request.headers.get("content-type", "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        if content_type != "application/json":
            return _error(415, "Delete requires application/json")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_DELETE_BODY_BYTES:
                return _error(413, "Delete request is too large")
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            return _error(400, "Invalid delete request")
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, list) or not ids:
            return _error(400, "ids must be a non-empty array")
        if len(ids) > MAX_DELETE_SESSIONS:
            return _error(413, "Too many sessions in one request")
        clean = []
        for item in ids:
            if not isinstance(item, str) or SESSION_ID_PATTERN.fullmatch(item) is None:
                return _error(400, "Invalid session id")
            clean.append(item)
        removed = await to_thread(capture.store.delete_sessions, clean)
        return JSONResponse(
            {"deleted": removed},
            headers={"Cache-Control": "no-store"},
        )

    @router.delete(
        "/api/sessions/{session_id}", dependencies=[Depends(require_auth)]
    )
    async def delete_one_session(session_id: str):
        if SESSION_ID_PATTERN.fullmatch(session_id) is None:
            return _error(400, "Invalid session id")
        removed = await to_thread(
            capture.store.delete_sessions, [session_id]
        )
        if not removed:
            return _error(404, "Session not found")
        return JSONResponse(
            {"deleted": removed},
            headers={"Cache-Control": "no-store"},
        )

    @router.get(
        "/api/sessions/{session_id}", dependencies=[Depends(require_auth)]
    )
    async def get_session(session_id: str):
        data = await to_thread(capture.store.get_session, session_id)
        if data is None:
            return _error(404, "Session not found")
        return data

    @router.get(
        "/api/sessions/{session_id}/export",
        dependencies=[Depends(require_auth)],
    )
    async def export_session(session_id: str):
        generator = await to_thread(
            capture.store.export_session, session_id
        )
        if generator is None:
            return _error(404, "Session not found")
        return StreamingResponse(
            generator,
            media_type="application/json",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="session-{session_id}.json"'
                ),
                "Cache-Control": "no-store",
            },
        )

    @router.get(
        "/api/requests/{request_id}", dependencies=[Depends(require_auth)]
    )
    async def get_request(request_id: str):
        doc = await to_thread(capture.store.get_request, request_id)
        if doc is None:
            return _error(404, "Request not found")
        return JSONResponse(doc, headers={"Cache-Control": "no-store"})

    @router.get(
        "/api/requests/{request_id}/response",
        dependencies=[Depends(require_auth)],
    )
    async def get_response(request_id: str):
        data = await to_thread(capture.store.get_response, request_id)
        if data is None:
            return _error(404, "Request not found")
        if data.get("omitted"):
            return _error(404, "Response not stored")
        return JSONResponse(
            {
                "request_id": request_id,
                "replies": data.get("replies") or [],
            },
            headers={
                "Content-Disposition": (
                    f'inline; filename="{request_id}.json"'
                ),
                "Cache-Control": "no-store",
            },
        )

    return router


def install_session_api(app, capture, restart=None):
    """把会话页面、API 与静态资源注册到指定 FastAPI 应用。

    必须在 catch-all 代理路由之前调用，否则资源会被代理吞掉。前缀、
    鉴权、Cookie 名称和静态目录全部由 ``capture.cfg`` 决定。只有独立
    入口会传入已绑定的 ``restart`` 控制器，集成部署保持禁用。
    """
    cfg = capture.cfg
    prefix = normalize_prefix(getattr(cfg, "route_prefix", DEFAULT_PREFIX))
    asset_prefix = prefix.rstrip("/") + "/" + ASSET_DIR_NAME

    app.add_middleware(
        ScopedGZipMiddleware,
        paths=(prefix, asset_prefix),
        minimum_size=1024,
    )
    app.mount(
        asset_prefix,
        StaticFiles(directory=str(DEFAULT_STATIC_DIR), html=False),
        name="api-log-assets",
    )
    router = create_router(capture, restart=restart)
    app.include_router(router)
    return router
