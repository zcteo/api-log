"""api-log 的配置对象与校验。

本模块不依赖任何外部项目；宿主只需把配置字典交给
``SessionConfig.from_mapping``，独立代理则直接读取完整配置文件。
"""

import os
import sys
from pathlib import Path


DEFAULT_PREFIX = "/api-log"

# 作为第三方包安装后，默认数据目录必须与当前工作目录、包安装位置无关，
# 因此按平台落到用户数据目录，避免写进 site-packages：
#   Linux:   $XDG_DATA_HOME/api-log 或 ~/.local/share/api-log
#   macOS:   ~/Library/Application Support/api-log
#   Windows: %LOCALAPPDATA%\api-log
# 也可以用 API_LOG_DATA_DIR 显式指定（容器里常见）。
DEFAULT_APP_DIR_NAME = "api-log"

# 只采集明确支持对话语义的接口；/v1/models、/v1/embeddings 等只转发不记录。
DEFAULT_CAPTURE_PATHS = (
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/messages",
    "/v1/responses",
)


def _expand_path(raw):
    """展开 ``~`` 与环境变量；相对路径保持相对，交由存储层基于基准目录解析。"""
    return os.path.expandvars(os.path.expanduser(raw))


def default_data_dir():
    """返回平台相关的用户数据目录（绝对路径）。"""
    override = os.environ.get("API_LOG_DATA_DIR", "").strip()
    if override:
        return Path(_expand_path(override))
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        root = (
            Path(base)
            if base
            else Path.home() / "AppData" / "Local"
        )
        return root / DEFAULT_APP_DIR_NAME
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / DEFAULT_APP_DIR_NAME
        )
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    root = (
        Path(_expand_path(xdg))
        if xdg
        else Path.home() / ".local" / "share"
    )
    return root / DEFAULT_APP_DIR_NAME


def default_sessions_dir():
    """返回包内默认持久化目录（展开 ``~`` 后的绝对路径）。"""
    return str(default_data_dir() / "sessions")


def should_capture_path(capture_paths, path):
    """判断请求路径是否需要采集。

    - 以 ``/`` 结尾的条目按前缀匹配（例如 ``/v1/``）；
    - 其余条目精确匹配，避免把 ``/v1/messages/count_tokens`` 或
      ``/v1/models`` 误算进会话。
    """
    full = "/" + str(path or "").lstrip("/")
    for item in capture_paths or ():
        if not item:
            continue
        if item.endswith("/"):
            if full.startswith(item):
                return True
        elif full == item:
            return True
    return False


class ConfigError(ValueError):
    """配置非法。"""


def _bool_field(value, key, default):
    raw = value.get(key, default)
    if not isinstance(raw, bool):
        raise ConfigError(f"session_log.{key} must be a boolean")
    return raw


def _int_field(value, key, default, low, high):
    raw = value.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise ConfigError(
            f"session_log.{key} must be an integer between {low} and {high}"
        )
    return raw


def _dir_field(value):
    """持久化目录：未配置或空字符串表示使用平台默认数据目录。"""
    raw = value.get("dir", "")
    if raw is None:
        return default_sessions_dir()
    if not isinstance(raw, str):
        raise ConfigError("session_log.dir must be a string")
    raw = raw.strip()
    return _expand_path(raw) if raw else default_sessions_dir()


def _optional_path_field(value, key, default=""):
    """可选路径：未配置、null 或空字符串都表示不启用。"""
    raw = value.get(key, default)
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ConfigError(f"session_log.{key} must be a string")
    return _expand_path(raw.strip())


class TitleConfig:
    """标题生成配置。

    - ``mode="auto"``：沿用当前会话最近一次请求的模型、路径和 API key。
    - ``mode="fixed"``：使用这里配置的模型、端点和 key。
    """

    MODES = ("auto", "fixed")

    def __init__(
        self,
        enabled=True,
        mode="auto",
        model="",
        endpoint="",
        key="",
        timeout_seconds=30,
    ):
        self.enabled = bool(enabled)
        self.mode = str(mode or "auto").strip().lower()
        if self.mode not in self.MODES:
            raise ConfigError("title.mode must be 'auto' or 'fixed'")
        self.model = model.strip() if isinstance(model, str) else ""
        self.endpoint = endpoint.strip() if isinstance(endpoint, str) else ""
        self.key = key if isinstance(key, str) else ""
        self.timeout_seconds = int(timeout_seconds)
        if self.enabled and self.mode == "fixed":
            if not self.model:
                raise ConfigError(
                    "title.model is required when title.mode is 'fixed'"
                )
            if not self.endpoint.lower().startswith(("http://", "https://")):
                raise ConfigError(
                    "title.endpoint must be an http(s) URL when "
                    "title.mode is 'fixed'"
                )

    @classmethod
    def from_mapping(cls, value, *, default_enabled=True, default_timeout=30):
        if value is None:
            return cls(enabled=default_enabled, timeout_seconds=default_timeout)
        if not isinstance(value, dict):
            raise ConfigError("title must be an object")

        enabled = value.get("enabled", default_enabled)
        if not isinstance(enabled, bool):
            raise ConfigError("title.enabled must be a boolean")
        timeout = value.get("timeout_seconds", default_timeout)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int)
            or not 1 <= timeout <= 300
        ):
            raise ConfigError(
                "title.timeout_seconds must be an integer between 1 and 300"
            )
        mode = value.get("mode", "auto")
        if not isinstance(mode, str):
            raise ConfigError("title.mode must be a string")
        for field in ("model", "endpoint", "key"):
            if not isinstance(value.get(field, ""), str):
                raise ConfigError(f"title.{field} must be a string")

        return cls(
            enabled=enabled,
            mode=mode,
            model=value.get("model", ""),
            endpoint=value.get("endpoint", ""),
            key=value.get("key", ""),
            timeout_seconds=timeout,
        )


class SessionConfig:
    """会话采集、存储、页面与用户名查询的统一配置对象。"""

    def __init__(
        self,
        enabled=True,
        directory=None,
        access_key="",
        max_request_bytes=64 * 1024 * 1024,
        max_response_bytes=64 * 1024 * 1024,
        queue_max_bytes=256 * 1024 * 1024,
        session_window_seconds=6 * 3600,
        retention_days=14,
        max_total_bytes=100 * 1024**3,
        auth_ttl_seconds=12 * 3600,
        open_files=64,
        trust_proxy_headers=False,
        runtime_dir="",
        backup_interval_seconds=300,
        max_capture_bytes=None,
        base_dir=None,
        title_enabled=True,
        title_timeout_seconds=30,
        title_context_limit=1024,
        title=None,
        capture_paths=None,
        newapi_dsn="",
        newapi_miss_ttl_seconds=60,
        newapi_connect_timeout_seconds=3,
        route_prefix=DEFAULT_PREFIX,
        home_url="/",
        cookie_name="api_log_session",
    ):
        self.enabled = bool(enabled)
        self.dir = _expand_path(directory) if directory else default_sessions_dir()
        self.access_key = access_key
        self.max_request_bytes = int(max_request_bytes)
        self.max_response_bytes = int(max_response_bytes)
        self.queue_max_bytes = int(queue_max_bytes)
        self.session_window_seconds = int(session_window_seconds)
        self.retention_days = int(retention_days)
        self.max_total_bytes = int(max_total_bytes)
        self.auth_ttl_seconds = int(auth_ttl_seconds)
        self.open_files = int(open_files)
        self.trust_proxy_headers = bool(trust_proxy_headers)
        self.runtime_dir = (
            _expand_path(runtime_dir) if runtime_dir else ""
        )
        self.backup_interval_seconds = int(backup_interval_seconds)
        self.max_capture_bytes = (
            int(max_capture_bytes)
            if max_capture_bytes is not None
            else self.max_response_bytes * 4
        )
        self.base_dir = str(Path(base_dir).resolve()) if base_dir else None
        self.title = title or TitleConfig(
            enabled=title_enabled,
            timeout_seconds=title_timeout_seconds,
        )
        # 兼容旧调用方；新代码统一读取 self.title。
        self.title_enabled = self.title.enabled
        self.title_timeout_seconds = self.title.timeout_seconds
        self.title_context_limit = int(title_context_limit)
        self.capture_paths = tuple(capture_paths or DEFAULT_CAPTURE_PATHS)
        self.newapi_dsn = newapi_dsn
        self.newapi_miss_ttl_seconds = int(newapi_miss_ttl_seconds)
        self.newapi_connect_timeout_seconds = int(newapi_connect_timeout_seconds)
        self.route_prefix = normalize_prefix(route_prefix)
        self.home_url = "/" if home_url is None else home_url
        self.cookie_name = cookie_name

    @classmethod
    def from_mapping(cls, value=None):
        """只解析传入的配置字典；字典里没有的字段使用默认值。

        字典里没有 ``base_dir`` 之类的宿主上下文，由调用方在解析完成后
        直接给返回对象赋值。
        """
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError("session_log must be an object")

        directory = _dir_field(value)
        access_key = value.get("access_key", "")
        if not isinstance(access_key, str):
            raise ConfigError("access_key must be a string")

        newapi = value.get("newapi") or {}
        if not isinstance(newapi, dict):
            raise ConfigError("newapi must be an object")
        newapi_dsn = os.environ.get("NEWAPI_DSN") or newapi.get("dsn", "")
        if not isinstance(newapi_dsn, str):
            raise ConfigError("newapi.dsn must be a string")
        newapi_miss_ttl = newapi.get("miss_ttl_seconds", 60)
        if (
            isinstance(newapi_miss_ttl, bool)
            or not isinstance(newapi_miss_ttl, int)
            or not 0 <= newapi_miss_ttl <= 86400
        ):
            raise ConfigError(
                "newapi.miss_ttl_seconds must be an integer between 0 and 86400"
            )
        newapi_connect_timeout = newapi.get("connect_timeout_seconds", 3)
        if (
            isinstance(newapi_connect_timeout, bool)
            or not isinstance(newapi_connect_timeout, int)
            or not 1 <= newapi_connect_timeout <= 600
        ):
            raise ConfigError(
                "newapi.connect_timeout_seconds must be an integer between "
                "1 and 600"
            )

        route_prefix = value.get("route_prefix", DEFAULT_PREFIX)
        if not isinstance(route_prefix, str):
            raise ConfigError("route_prefix must be a string")
        home_url = value.get("home_url", "/")
        if not isinstance(home_url, str):
            raise ConfigError("home_url must be a string")
        cookie_name = value.get("cookie_name", "api_log_session")
        if not isinstance(cookie_name, str) or not cookie_name.strip():
            raise ConfigError("cookie_name must be a non-empty string")

        return cls(
            enabled=_bool_field(value, "enabled", True),
            directory=directory,
            access_key=access_key,
            max_request_bytes=_int_field(
                value, "max_request_bytes", 64 * 1024 * 1024, 1024, 1024**3
            ),
            max_response_bytes=_int_field(
                value, "max_response_bytes", 64 * 1024 * 1024, 1024, 1024**3
            ),
            queue_max_bytes=_int_field(
                value, "queue_max_bytes", 256 * 1024 * 1024, 1024 * 1024, 4 * 1024**3
            ),
            session_window_seconds=_int_field(
                value, "session_window_seconds", 6 * 3600, 60, 30 * 24 * 3600
            ),
            retention_days=_int_field(value, "retention_days", 14, 0, 3650),
            max_total_bytes=_int_field(
                value, "max_total_bytes", 100 * 1024**3, 0, 2**63 - 1
            ),
            auth_ttl_seconds=_int_field(
                value, "auth_ttl_seconds", 12 * 3600, 60, 30 * 24 * 3600
            ),
            open_files=_int_field(value, "open_files", 64, 1, 1024),
            trust_proxy_headers=_bool_field(value, "trust_proxy_headers", False),
            runtime_dir=_optional_path_field(value, "runtime_dir", ""),
            backup_interval_seconds=_int_field(
                value, "backup_interval_seconds", 300, 10, 86400
            ),
            max_capture_bytes=_int_field(
                value, "max_capture_bytes", 256 * 1024 * 1024, 1024, 8 * 1024**3
            ),
            base_dir=None,
            title=TitleConfig.from_mapping(
                value.get("title"),
                default_enabled=_bool_field(value, "title_enabled", True),
                default_timeout=_int_field(
                    value, "title_timeout_seconds", 30, 1, 300
                ),
            ),
            title_context_limit=_int_field(
                value, "title_context_limit", 1024, 1, 100000
            ),
            capture_paths=_parse_capture_paths(value.get("capture_paths")),
            newapi_dsn=newapi_dsn,
            newapi_miss_ttl_seconds=newapi_miss_ttl,
            newapi_connect_timeout_seconds=newapi_connect_timeout,
            route_prefix=route_prefix,
            home_url=home_url,
            cookie_name=cookie_name,
        )

def normalize_prefix(value):
    """把路由前缀规整成 ``/xxx``；传入空串时使用默认前缀。"""
    raw = (value or "").strip()
    if not raw:
        raw = DEFAULT_PREFIX
    raw = "/" + raw.strip("/")
    return raw or "/"


def _parse_capture_paths(value):
    if value is None:
        return DEFAULT_CAPTURE_PATHS
    if not isinstance(value, list):
        raise ConfigError("capture_paths must be an array")
    paths = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.startswith("/"):
            raise ConfigError(
                f"capture_paths[{index}] must be an absolute path prefix"
            )
        paths.append(item)
    return tuple(paths) or DEFAULT_CAPTURE_PATHS


class ProxyConfig:
    """独立透明代理的配置。

    采集参数与代理参数都在配置文件顶层；独立运行即代表必须记录，
    因此存储始终启用（``session.enabled`` 恒为 True）。
    """

    def __init__(
        self,
        upstream="http://127.0.0.1:8002",
        listen_host="0.0.0.0",
        listen_port=8001,
        backend_name="upstream",
        forward_client_ip=True,
        request_timeout_seconds=600,
        connect_timeout_seconds=10,
        session=None,
        base_dir=None,
    ):
        self.upstream = upstream.rstrip("/")
        self.listen_host = listen_host
        self.listen_port = int(listen_port)
        self.backend_name = backend_name
        self.forward_client_ip = bool(forward_client_ip)
        self.request_timeout_seconds = int(request_timeout_seconds)
        self.connect_timeout_seconds = int(connect_timeout_seconds)
        self.base_dir = str(Path(base_dir).resolve()) if base_dir else None
        # 采集、页面、Cookie、NewAPI 等配置统一放在 SessionConfig 里。
        self.session = session or SessionConfig(
            enabled=True,
            base_dir=self.base_dir,
        )

    @classmethod
    def from_mapping(cls, value, *, base_dir=None):
        if not isinstance(value, dict):
            raise ConfigError("config must be a JSON object")

        upstream = value.get("upstream", "http://127.0.0.1:8002")
        if not isinstance(upstream, str) or not upstream.strip():
            raise ConfigError("upstream must be a non-empty URL")
        if not upstream.lower().startswith(("http://", "https://")):
            raise ConfigError("upstream must start with http:// or https://")

        listen_host = value.get("listen_host", "0.0.0.0")
        if not isinstance(listen_host, str) or not listen_host:
            raise ConfigError("listen_host must be a non-empty string")

        listen_port = value.get("listen_port", 8001)
        if (
            isinstance(listen_port, bool)
            or not isinstance(listen_port, int)
            or not 1 <= listen_port <= 65535
        ):
            raise ConfigError("listen_port must be an integer between 1 and 65535")

        # 采集参数直接放在顶层，且独立部署时始终启用。
        session = SessionConfig.from_mapping(value)
        session.enabled = True
        if base_dir:
            session.base_dir = str(Path(base_dir).resolve())

        def bounded_int(key, default, low, high, source=value):
            raw = source.get(key, default)
            if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
                raise ConfigError(
                    f"{key} must be an integer between {low} and {high}"
                )
            return raw

        backend_name = value.get("backend_name", "upstream")
        if not isinstance(backend_name, str) or not backend_name.strip():
            raise ConfigError("backend_name must be a non-empty string")

        return cls(
            upstream=upstream.strip(),
            listen_host=listen_host,
            listen_port=listen_port,
            backend_name=backend_name.strip(),
            forward_client_ip=bool(value.get("forward_client_ip", True)),
            request_timeout_seconds=bounded_int(
                "request_timeout_seconds", 600, 1, 86400
            ),
            connect_timeout_seconds=bounded_int(
                "connect_timeout_seconds", 10, 1, 600
            ),
            session=session,
            base_dir=base_dir,
        )
