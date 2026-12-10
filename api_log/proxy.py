"""独立透明代理。

客户端把请求发到本服务，本服务原样转发到 ``upstream``，同时对配置的
会话接口（默认四类 ``/v1`` 接口）做会话采集。页面与 API 使用可配置的
路由前缀，默认 ``/api-log``，其余路径全部透传。

透明性要求：
- 不修改请求方法、路径、查询串、请求体；
- 不剥离客户端鉴权头；
- 响应状态码、响应头与流式内容原样返回，不解压、不聚合。
"""

import asyncio
import json

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from .config import normalize_prefix
from .service import ApiLog

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
FORWARD_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]


def _default_log(*args):
    print(*args, flush=True)


def extract_model(body, request, path):
    """从 JSON、查询参数或 /v1/models/{model} 路径提取模型。"""
    if body:
        try:
            payload = json.loads(body)
            if isinstance(payload, dict):
                model = payload.get("model")
                if isinstance(model, str) and model:
                    return model
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass

    model = request.query_params.get("model")
    if model:
        return model

    prefix = "v1/models/"
    if path.startswith(prefix):
        model = path[len(prefix):]
        return model or None
    return None


def filter_request_headers(headers, *, client_ip=None, forward_client_ip=True):
    result = {}
    for key, value in headers.items():
        key_lower = key.lower()
        if key_lower in {"host", "content-length"}:
            continue
        if key_lower in HOP_BY_HOP_HEADERS:
            continue
        result[key] = value

    if forward_client_ip and client_ip:
        forwarded = result.get("x-forwarded-for") or result.get(
            "X-Forwarded-For"
        )
        result["X-Forwarded-For"] = (
            f"{forwarded}, {client_ip}" if forwarded else client_ip
        )
        if "x-real-ip" not in {k.lower() for k in result}:
            result["X-Real-IP"] = client_ip
    return result


def filter_response_headers(headers):
    result = {}
    for key, value in headers.items():
        key_lower = key.lower()
        if key_lower in HOP_BY_HOP_HEADERS or key_lower == "content-length":
            continue
        result[key] = value
    return result


def create_app(
    proxy_cfg,
    *,
    log=None,
    service=None,
    client=None,
    restart=None,
):
    """根据 ``ProxyConfig`` 构建独立代理应用。

    ``service`` / ``client`` 可注入，便于宿主复用连接或测试；默认由本
    函数创建并在关闭时释放。``restart`` 只由独立命令行入口传入，集成
    部署不传时页面重启功能保持禁用。
    """
    log = log or _default_log
    owns_service = service is None
    if service is None:
        service = ApiLog(proxy_cfg.session, log=log, restart=restart)
    prefix = normalize_prefix(
        getattr(service.cfg, "route_prefix", "/api-log")
    )
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                proxy_cfg.request_timeout_seconds,
                connect=proxy_cfg.connect_timeout_seconds,
            ),
            limits=httpx.Limits(
                max_connections=256,
                max_keepalive_connections=64,
            ),
            trust_env=False,
        )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        if owns_service:
            await service.start()
        log(
            f"[api-log] proxy listen={proxy_cfg.listen_host}:"
            f"{proxy_cfg.listen_port} upstream={proxy_cfg.upstream} "
            f"prefix={prefix}"
        )
        try:
            yield
        finally:
            if owns_service:
                await service.stop()
            if owns_client:
                await client.aclose()
            log("[api-log] stopped")

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # 本地页面与资源必须先于 catch-all 注册。
    service.install(app)

    health_path = prefix.rstrip("/") + "/healthz"

    @app.get(health_path)
    async def healthz():
        return {
            "ok": True,
            "upstream": proxy_cfg.upstream,
            "capture_enabled": bool(service.enabled),
        }

    @app.api_route("/{path:path}", methods=FORWARD_METHODS)
    async def forward(request: Request, path: str):
        # 本地保留前缀不应被转发；正常情况下路由会先命中本地实现，
        # 这里只兜底未知子路径，避免误把页面流量送回上游。
        full_path = "/" + path.lstrip("/")
        if prefix != "/" and (
            full_path == prefix or full_path.startswith(prefix + "/")
        ):
            return PlainTextResponse("Not Found", status_code=404)

        body = await request.body()
        target_url = proxy_cfg.upstream + "/" + path.lstrip("/")
        if request.url.query:
            target_url += "?" + request.url.query

        client_ip = request.client.host if request.client else None
        headers = filter_request_headers(
            request.headers,
            client_ip=client_ip,
            forward_client_ip=proxy_cfg.forward_client_ip,
        )

        model = extract_model(body, request, full_path)
        rec = await service.begin(
            request,
            body,
            model,
            proxy_cfg.backend_name,
            upstream_url=proxy_cfg.upstream,
        )

        try:
            upstream_request = client.build_request(
                request.method, target_url, headers=headers, content=body
            )
            upstream = await client.send(upstream_request, stream=True)
        except asyncio.CancelledError:
            rec.mark_aborted()
            raise
        except Exception as exc:
            rec.fail(f"upstream request failed: {exc}")
            log(f"[api-log] upstream request failed: {exc}")
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": "Upstream request failed",
                        "type": "api_log_error",
                    }
                },
            )

        response_headers = filter_response_headers(upstream.headers)

        async def response_generator():
            try:
                async for chunk in upstream.aiter_raw():
                    rec.feed(chunk)
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                rec.mark_aborted()
                raise
            except Exception as exc:
                rec.fail(f"upstream stream failed: {exc}")
                raise
            finally:
                try:
                    await upstream.aclose()
                finally:
                    rec.finish(
                        upstream.status_code,
                        upstream.headers.get("content-type"),
                        upstream.headers.get("content-encoding"),
                    )

        return StreamingResponse(
            response_generator(),
            status_code=upstream.status_code,
            headers=response_headers,
        )

    return app
