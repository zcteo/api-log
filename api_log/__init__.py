"""api-log：独立透明的请求采集代理，也可作为包集成进其他服务。

两种用法：

1. 独立运行::

       python -m api_log --config config.json

2. 宿主内集成::

       from api_log import ApiLog, SessionConfig

       cfg = SessionConfig.from_mapping({...})
       session_log = ApiLog(cfg, log=print)
       await session_log.start()
       session_log.install(app)
"""

from .capture import NULL_RECORD, SessionRecorder
from .config import (
    DEFAULT_CAPTURE_PATHS,
    DEFAULT_PREFIX,
    ConfigError,
    ProxyConfig,
    SessionConfig,
    TitleConfig,
    normalize_prefix,
    should_capture_path,
)
from .context import CaptureContext
from .proxy import create_app
from .restart import RESTART_GRACE_SECONDS, RestartController
from .service import ApiLog
from .users import (
    UsernameResolver,
    auth_headers_from,
    protocol_headers_from,
    title_headers_from,
)
from .api import create_router, install_session_api
from .version import __version__

# 语义更明确的名字；内部仍保留 SessionRecorder。
SessionCapture = SessionRecorder

__all__ = [
    "NULL_RECORD",
    "ApiLog",
    "SessionCapture",
    "SessionRecorder",
    "SessionConfig",
    "TitleConfig",
    "ProxyConfig",
    "RestartController",
    "RESTART_GRACE_SECONDS",
    "ConfigError",
    "CaptureContext",
    "UsernameResolver",
    "install_session_api",
    "create_router",
    "create_app",
    "auth_headers_from",
    "protocol_headers_from",
    "title_headers_from",
    "normalize_prefix",
    "should_capture_path",
    "DEFAULT_CAPTURE_PATHS",
    "DEFAULT_PREFIX",
    "__version__",
]
