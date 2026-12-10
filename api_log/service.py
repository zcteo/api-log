"""对宿主最简的集成入口。

宿主只需要构造一个 ``SessionConfig``，其余对象都由 ``ApiLog`` 创建：

    session_log = ApiLog(session_config, log=printf)
    await session_log.start()
    session_log.install(app)

    rec = await session_log.begin(
        request, body, model, backend_name,
        upstream_url=backend_base_url,
        auth_headers=backend_auth_headers,
    )
    # rec.feed(...) / rec.finish(...)

用户名查询、标题生成、SQLite 存储、页面/API/静态资源都封装在内部。
"""

from .api import install_session_api
from .capture import NULL_RECORD, SessionRecorder
from .config import DEFAULT_CAPTURE_PATHS, should_capture_path
from .context import CaptureContext
from .restart import RestartController
from .users import UsernameResolver, auth_headers_from, protocol_headers_from


def _default_log(*args):
    return None


class ApiLog:
    """一次创建、直接使用的会话记录服务。"""

    def __init__(self, cfg, *, log=None, title_generator=None, restart=None):
        self.cfg = cfg
        self.log = log or _default_log
        # 默认未绑定 Server：集成部署不会启用重启；独立入口会传入并绑定。
        self.restart = restart or RestartController()
        self.recorder = SessionRecorder(
            cfg, log=self.log, title_generator=title_generator
        )
        self.usernames = UsernameResolver(
            getattr(cfg, "newapi_dsn", ""),
            miss_ttl_seconds=getattr(cfg, "newapi_miss_ttl_seconds", 60),
            connect_timeout_seconds=getattr(
                cfg, "newapi_connect_timeout_seconds", 3
            ),
            base_dir=getattr(cfg, "base_dir", None),
            log=self.log,
        )
        self._started = False

    @property
    def enabled(self):
        return self.recorder.enabled

    @property
    def started(self):
        return self._started

    @property
    def store(self):
        return self.recorder.store

    async def start(self):
        """预载用户名并启动采集器；重复调用是安全的。"""
        if self._started:
            return self
        await self.usernames.preload()
        await self.recorder.start()
        self._started = True
        return self

    async def stop(self):
        if not self._started:
            return
        await self.recorder.stop()
        self.usernames.close()
        self._started = False

    async def resolve_username(self, headers):
        """请求头 -> 用户名；不抛异常。"""
        return await self.usernames.resolve(headers)

    def set_title_generator(self, callback):
        self.recorder.set_title_generator(callback)

    def install(self, app):
        """安装页面、API、静态资源与 gzip 中间件。

        前缀、鉴权、首页地址、Cookie 名称和静态目录都来自
        ``SessionConfig``，因此宿主直接调用 ``session_log.install(app)``。
        """
        return install_session_api(app, self.recorder, restart=self.restart)

    async def begin(
        self,
        request,
        body,
        model,
        backend,
        username=None,
        *,
        upstream_url="",
        auth_headers=None,
    ):
        """为一次转发创建采集记录。

        - 自动判断 ``capture_paths``，不需要采集时返回零开销占位对象；
        - 未传 ``username`` 时自动用请求头查 NewAPI；
        - 自动复用请求路径、查询串和协议头；
        - ``auth_headers`` 用于宿主替换上游凭据（宿主传上游 api_key）；
          不传时默认沿用客户端原始鉴权头（透明代理）。
        """
        path = request.url.path
        if not self._started or not self.recorder.enabled:
            return NULL_RECORD
        if not should_capture_path(
            getattr(self.cfg, "capture_paths", DEFAULT_CAPTURE_PATHS), path
        ):
            return NULL_RECORD

        if username is None:
            username = await self.usernames.resolve(request.headers)

        headers = protocol_headers_from(request.headers)
        if auth_headers is None:
            headers.update(auth_headers_from(request.headers))
        else:
            headers.update(auth_headers)

        query = request.url.query or ""

        return self.recorder.begin(
            request,
            body,
            model,
            backend,
            username,
            context=CaptureContext(
                upstream_url=upstream_url,
                headers=headers,
                model=model or "",
                path=path,
                query=query,
            ),
        )
