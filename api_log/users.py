"""请求头 -> 用户名查询。

只读 NewAPI 的 ``tokens`` / ``users`` 表，同时支持 SQLite 与
PostgreSQL；查库失败只记日志并退回未知标签，绝不影响请求转发。

宿主只需构造 ``UsernameResolver`` 并调用 ``preload()`` /
``resolve(headers)``。
"""

import asyncio
import sqlite3
import time
from pathlib import Path
from threading import Lock
from urllib.parse import unquote

from .compat import to_thread

TOKEN_HEADERS = ("authorization", "x-api-key")

ANONYMOUS_USER = "anonymous"     # 请求里没带 token
UNKNOWN_USER = "unknown"         # 解析过程本身出错时的兜底名字
UNKNOWN_KEY_CHARS = 6            # 未知 token 在日志里露出的前缀长度
MAX_MISSING_KEYS = 4096          # 负缓存上限，防止无效 key 撑爆内存

POSTGRES_SCHEMES = ("postgresql://", "postgres://")
SQLITE_SCHEMES = ("sqlite3://", "sqlite://", "file:")

USER_COLUMNS = (
    't."key", t.id, t.name, t.user_id, '
    'u.username, u.display_name, u."group"'
)
USER_FROM = "FROM tokens t LEFT JOIN users u ON u.id = t.user_id"


def _default_log(*args):
    return None


class _PostgresDriver:
    """psycopg（DB-API，占位符 %s）。"""

    name = "postgresql"
    placeholder = "%s"

    def __init__(self, dsn, timeout):
        self.dsn = dsn
        self.timeout = timeout

    def connect(self):
        # 只有 PostgreSQL 部署才需要这个依赖，因此延迟到用时再导入。
        import psycopg

        return psycopg.connect(self.dsn, connect_timeout=self.timeout)


class _SqliteDriver:
    """标准库 sqlite3（占位符 ?），以只读方式打开 NewAPI 的库文件。"""

    name = "sqlite"
    placeholder = "?"

    def __init__(self, path, timeout):
        self.path = path
        self.timeout = timeout

    def connect(self):
        try:
            return sqlite3.connect(
                f"file:{self.path}?mode=ro", uri=True, timeout=self.timeout
            )
        except sqlite3.OperationalError:
            # WAL 模式下只读打开需要对 -shm/-wal 有写权限，退回普通打开；
            # 本模块只发 SELECT，不会写 NewAPI 的库。
            return sqlite3.connect(self.path, timeout=self.timeout)


def _sqlite_path(dsn, base_dir=None):
    """从 sqlite DSN 取出文件路径。

    相对路径基于 ``base_dir`` 解析；未提供时使用当前工作目录。
    """
    for scheme in SQLITE_SCHEMES:
        if dsn.lower().startswith(scheme):
            dsn = dsn[len(scheme):]
            break
    dsn = unquote(dsn.split("?", 1)[0])
    if not dsn.startswith("/"):
        dsn = str(Path(base_dir or Path.cwd()).resolve() / dsn)
    return dsn


def make_driver(dsn, timeout, base_dir=None):
    """按 DSN 前缀选择驱动；dsn 为空表示不启用查库。"""
    dsn = (dsn or "").strip()
    if not dsn:
        return None
    lowered = dsn.lower()
    if lowered.startswith(POSTGRES_SCHEMES):
        return _PostgresDriver(dsn, timeout)
    if lowered.startswith(SQLITE_SCHEMES):
        return _SqliteDriver(_sqlite_path(dsn, base_dir), timeout)
    if "://" in lowered:
        raise ValueError(
            f"不支持的 NewAPI 数据库 DSN: {lowered.split('://', 1)[0]}://"
        )
    return _SqliteDriver(_sqlite_path(dsn, base_dir), timeout)


def token_key_from_headers(headers):
    """从请求头解析出 NewAPI 的 token key，取不到返回 None。"""
    raw = None
    for name in TOKEN_HEADERS:
        value = headers.get(name)
        if value:
            raw = value
            break
    if not raw:
        return None

    raw = raw.strip()
    scheme, _, rest = raw.partition(" ")
    if scheme.lower() == "bearer":
        raw = rest.strip()
    if raw[:3].lower() == "sk-":
        raw = raw[3:]
    key = raw.split("-", 1)[0].strip()
    return key or None


def auth_headers_from(headers):
    """保留客户端原始的鉴权头，供标题生成等内部调用复用。"""
    result = {}
    for name in TOKEN_HEADERS:
        value = headers.get(name)
        if value:
            # 统一成规范的大小写，避免上游对头名大小写敏感。
            result["Authorization" if name == "authorization" else "x-api-key"] = value
    return result


PROTOCOL_HEADERS = (
    "anthropic-version",
    "anthropic-beta",
    "openai-beta",
)


def protocol_headers_from(headers):
    """保留上游协议要求的非鉴权头，例如 Anthropic 的版本头。"""
    result = {}
    for name in PROTOCOL_HEADERS:
        value = headers.get(name)
        if value:
            result[name] = value
    return result


def title_headers_from(headers):
    """标题生成使用的请求头：鉴权头 + 协议头。"""
    result = protocol_headers_from(headers)
    result.update(auth_headers_from(headers))
    return result


def unknown_label(key):
    """未知 token 的日志标签，带一小段前缀方便对账。"""
    return f"unknown({key[:UNKNOWN_KEY_CHARS]})"


class UserInfo:
    """一个 token 对应的用户信息。"""

    def __init__(
        self,
        token_key,
        token_id=None,
        token_name=None,
        user_id=None,
        username=None,
        display_name=None,
        group=None,
    ):
        self.token_key = token_key
        self.token_id = token_id
        self.token_name = token_name
        self.user_id = user_id
        self.username = username
        self.display_name = display_name
        self.group = group

    @property
    def label(self):
        """打日志用的名字；username 缺失（用户已删）时退回 user#<id>。"""
        if self.username:
            return self.username
        if self.user_id is not None:
            return f"user#{self.user_id}"
        return unknown_label(self.token_key or "")

    def __repr__(self):
        return f"UserInfo(username={self.label!r}, token_id={self.token_id!r})"


def _row_to_user(row):
    return UserInfo(
        token_key=row[0],
        token_id=row[1],
        token_name=row[2],
        user_id=row[3],
        username=row[4],
        display_name=row[5],
        group=row[6],
    )


class NewAPIStore:
    """NewAPI 库的只读访问 + token -> 用户 的内存缓存。"""

    def __init__(self, dsn=None, miss_ttl=60, timeout=3, base_dir=None, log=None):
        self.miss_ttl = miss_ttl
        self.log = log or _default_log
        try:
            self._driver = make_driver(dsn, timeout, base_dir)
        except ValueError as exc:
            self.log(f"[api-log] {exc}")
            self._driver = None
        self._lock = Lock()
        self._by_key = {}
        self._missing = {}

    @property
    def enabled(self):
        return self._driver is not None

    @property
    def driver_name(self):
        return self._driver.name if self._driver else "disabled"

    def _fetch_all(self, sql, params=()):
        driver = self._driver
        if driver is None:
            return []
        statement = sql.format(p=driver.placeholder)
        conn = driver.connect()
        try:
            cur = conn.cursor()
            try:
                cur.execute(statement, tuple(params))
                return cur.fetchall()
            finally:
                cur.close()
        finally:
            conn.close()

    def load_all(self):
        """全量载入映射，返回条数；失败返回 -1 并保留原有缓存。"""
        if not self.enabled:
            return 0
        sql = f"SELECT {USER_COLUMNS} {USER_FROM} WHERE t.deleted_at IS NULL"
        try:
            rows = self._fetch_all(sql)
        except Exception as exc:
            self.log(f"[api-log] full load failed: {exc}")
            return -1
        mapping = {}
        for row in rows:
            info = _row_to_user(row)
            if info.token_key:
                mapping[info.token_key] = info
        with self._lock:
            self._by_key = mapping
            self._missing.clear()
        return len(mapping)

    def cached_user(self, key):
        with self._lock:
            return self._by_key.get(key)

    def missing_recently(self, key):
        with self._lock:
            at = self._missing.get(key)
            if at is None:
                return False
            if time.monotonic() - at < self.miss_ttl:
                return True
            del self._missing[key]
            return False

    def lookup_user(self, key):
        """回源查单个 key 并写入缓存（阻塞调用）。"""
        if not self.enabled:
            return None
        sql = (
            f"SELECT {USER_COLUMNS} {USER_FROM} "
            'WHERE t.deleted_at IS NULL AND t."key" = {p}'
        )
        try:
            rows = self._fetch_all(sql, (key,))
        except Exception as exc:
            self.log(f"[api-log] lookup {unknown_label(key)} failed: {exc}")
            return None

        info = _row_to_user(rows[0]) if rows else None
        now = time.monotonic()
        with self._lock:
            if info is not None:
                self._by_key[key] = info
                self._missing.pop(key, None)
            else:
                self._missing[key] = now
                if len(self._missing) > MAX_MISSING_KEYS:
                    self._prune_missing(now)
        return info

    def _prune_missing(self, now):
        self._missing = {
            k: at
            for k, at in self._missing.items()
            if now - at < self.miss_ttl
        }
        if len(self._missing) > MAX_MISSING_KEYS:
            self._missing.clear()

    def cached_count(self):
        with self._lock:
            return len(self._by_key)


class UsernameResolver:
    """对外统一入口：启动预载 + 请求头解析。"""

    def __init__(
        self,
        dsn="",
        *,
        miss_ttl_seconds=60,
        connect_timeout_seconds=3,
        base_dir=None,
        log=None,
    ):
        self.log = log or _default_log
        self.store = NewAPIStore(
            dsn=dsn,
            miss_ttl=miss_ttl_seconds,
            timeout=connect_timeout_seconds,
            base_dir=base_dir,
            log=self.log,
        )

    @property
    def enabled(self):
        return self.store.enabled

    @property
    def driver_name(self):
        return self.store.driver_name

    async def preload(self):
        """启动时全量载入一次，返回缓存条数（未启用返回 0，失败返回 -1）。"""
        if not self.store.enabled:
            self.log("[api-log] no dsn configured; user names unavailable")
            return 0
        try:
            count = await to_thread(self.store.load_all)
        except Exception as exc:  # 兜底：预载失败不能挡住服务启动
            self.log(f"[api-log] preload error: {exc}")
            count = -1
        if count < 0:
            self.log(
                f"[api-log] {self.store.driver_name} preload failed; "
                f"will fall back to per-request lookup"
            )
        else:
            self.log(
                f"[api-log] {self.store.driver_name} preload ok: tokens={count}"
            )
        return count

    async def resolve(self, headers):
        """请求头 -> 用户名：不抛异常、不返回 None。"""
        try:
            key = token_key_from_headers(headers)
            if key is None:
                return ANONYMOUS_USER
            info = self.store.cached_user(key)
            if info is None and not self.store.missing_recently(key):
                info = await to_thread(self.store.lookup_user, key)
            return info.label if info is not None else unknown_label(key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 兜底：旁路信息出错也不能影响转发
            self.log(f"[api-log] resolve username failed: {exc}")
            return UNKNOWN_USER

    def close(self):
        """当前实现没有长连接，保留接口便于宿主统一生命周期。"""
        return None
