"""会话记录的存储层：消息内容去重 + 请求序列增量 + SQLite 索引。

设计约束：
- 所有写操作都由 capture 的单个后台线程调用，因此这里用一个写连接
  加锁串行化，避免 SQLite 锁竞争。
- 读操作在 asyncio 的线程池中执行，使用线程本地只读连接；WAL 模式下
  读写互不阻塞。
- 消息内容按会话内内容哈希去重；请求只保存相对上一条请求的消息序列
  增量（base_request + base_count + 新增部分），避免每轮重复保存完整
  上下文。
"""

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  user TEXT,
  title TEXT,
  first_model TEXT,
  fingerprint TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  request_count INTEGER NOT NULL DEFAULT 0,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  last_status INTEGER,
  title_generated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated
  ON sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_user
  ON sessions(user, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_model
  ON sessions(first_model, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_fp
  ON sessions(fingerprint, updated_at DESC);

CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  ts REAL NOT NULL,
  user TEXT,
  model TEXT,
  backend TEXT,
  method TEXT,
  path TEXT,
  query TEXT,
  client_ip TEXT,
  status INTEGER,
  duration_ms INTEGER,
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  cache_read_tokens INTEGER,
  cache_creation_tokens INTEGER,
  usage_source TEXT NOT NULL DEFAULT 'missing',
  request_bytes INTEGER,
  response_bytes INTEGER,
  stream INTEGER NOT NULL DEFAULT 0,
  aborted INTEGER NOT NULL DEFAULT 0,
  oversize INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  finish_reason TEXT,
  protocol TEXT NOT NULL DEFAULT 'chat',
  message_count INTEGER NOT NULL DEFAULT 0,
  message_bytes INTEGER,
  base_request TEXT,
  base_count INTEGER NOT NULL DEFAULT 0,
  reply_count INTEGER NOT NULL DEFAULT 0,
  messages_hash TEXT,
  messages_count INTEGER,
  user_turns INTEGER,
  has_user_turn INTEGER
);
CREATE INDEX IF NOT EXISTS idx_requests_session
  ON requests(session_id, ts);
CREATE INDEX IF NOT EXISTS idx_requests_ts
  ON requests(ts DESC);
CREATE INDEX IF NOT EXISTS idx_requests_messages
  ON requests(messages_hash, ts DESC);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  hash TEXT NOT NULL,
  protocol TEXT NOT NULL,
  role TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload BLOB NOT NULL,
  payload_bytes INTEGER NOT NULL,
  first_ts REAL NOT NULL,
  UNIQUE(session_id, hash)
);
CREATE INDEX IF NOT EXISTS idx_messages_session
  ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS request_messages (
  request_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  PRIMARY KEY (request_id, position)
);
CREATE INDEX IF NOT EXISTS idx_request_messages_msg
  ON request_messages(message_id);

CREATE TABLE IF NOT EXISTS request_replies (
  request_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  PRIMARY KEY (request_id, position)
);
CREATE INDEX IF NOT EXISTS idx_request_replies_msg
  ON request_replies(message_id);
"""


def _row_dict(row):
    return {key: row[key] for key in row.keys()}


def _path_family(path):
    """把具体路径归一到协议族，用于会话聚合指纹与页面标签。"""
    path = path or ""
    if path.startswith("/v1/messages"):
        return "anthropic"
    if path.startswith("/v1/responses"):
        return "responses"
    if path.startswith("/v1/chat/completions"):
        return "chat"
    return path.split("?", 1)[0].strip("/") or "unknown"


def _protocol_from_path(path):
    family = _path_family(path)
    if family == "anthropic":
        return "anthropic"
    if family == "responses":
        return "responses"
    return "chat"


def _canonical_json(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def _content_to_text(value):
    """把各种协议的消息内容提取为可读文本。

    图片在采集阶段已替换为占位符；工具调用/结果由调用方单独提取。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
                continue
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
                continue
            btype = block.get("type")
            if btype in ("image", "image_url", "input_image"):
                placeholder = _image_placeholder_text(block)
                parts.append(placeholder or "[image]")
            elif btype == "tool_result":
                parts.append(_content_to_text(block.get("content")))
            else:
                try:
                    parts.append(
                        json.dumps(block, ensure_ascii=False)
                    )
                except (TypeError, ValueError):
                    parts.append(str(block))
        return "".join(parts)
    if isinstance(value, dict):
        text = value.get("text")
        if isinstance(text, str):
            return text
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    if value is None:
        return ""
    return str(value)


def _image_placeholder_text(block):
    url = block.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    if isinstance(url, str):
        return url
    source = block.get("source")
    if isinstance(source, dict) and isinstance(source.get("data"), str):
        return source["data"]
    return ""


def _is_normalized_message(message):
    if not isinstance(message, dict):
        return False
    if "content" in message or "type" in message:
        return False
    return any(
        key in message
        for key in ("text", "thinking", "tool_calls", "tool_results", "extra")
    )


def _extract_blocks(content):
    """从 content block 数组提取文本、思考、工具调用和工具结果。"""
    text_parts = []
    thinking_parts = []
    tool_calls = []
    tool_results = []
    extra = {}
    for block in content:
        if isinstance(block, str):
            text_parts.append(block)
            continue
        if not isinstance(block, dict):
            text_parts.append(str(block))
            continue
        btype = block.get("type")
        if btype == "text":
            text_parts.append(block.get("text") or "")
        elif btype in ("thinking", "redacted_thinking"):
            if block.get("thinking"):
                thinking_parts.append(block["thinking"])
            if btype == "redacted_thinking" and block.get("data"):
                extra.setdefault("redacted_thinking", []).append(
                    block["data"]
                )
        elif btype in ("tool_use", "server_tool_use"):
            tool_calls.append(
                {
                    "id": block.get("id"),
                    "name": block.get("name") or "",
                    "arguments": (
                        block.get("input")
                        if "input" in block
                        else block.get("arguments")
                    ),
                }
            )
        elif btype == "tool_result":
            tool_results.append(
                {
                    "id": block.get("tool_use_id"),
                    "name": block.get("name") or "",
                    "content": _content_to_text(block.get("content")),
                    "is_error": bool(block.get("is_error")),
                }
            )
        elif btype in ("image", "image_url", "input_image"):
            text_parts.append(
                _image_placeholder_text(block) or "[image]"
            )
        else:
            text_parts.append(_content_to_text(block))
    return (
        "".join(text_parts),
        "".join(thinking_parts),
        tool_calls,
        tool_results,
        extra,
    )


def _normalize_message(protocol, message):
    """把三种协议的原始消息提取成统一的消息结构。

    只保留对话语义字段；同一内容无论上游用字符串、content block 数组
    还是带 cache_control 的写法，规范化后完全一致。
    """
    if not isinstance(message, dict):
        return {"role": "unknown", "text": _content_to_text(message)}
    if _is_normalized_message(message):
        return message

    role = str(message.get("role") or "").lower()
    mtype = str(message.get("type") or "").lower()
    text = ""
    thinking = ""
    tool_calls = []
    tool_results = []
    extra = {}

    if protocol == "responses":
        if mtype == "function_call":
            role = "assistant"
            tool_calls.append(
                {
                    "id": message.get("call_id") or message.get("id"),
                    "name": message.get("name") or "",
                    "arguments": (
                        message.get("arguments")
                        if "arguments" in message
                        else message.get("input")
                    ),
                }
            )
        elif mtype == "function_call_output":
            role = "tool"
            tool_results.append(
                {
                    "id": message.get("call_id") or message.get("id"),
                    "name": message.get("name") or "",
                    "content": _content_to_text(message.get("output")),
                    "is_error": bool(message.get("is_error")),
                }
            )
        elif mtype in ("reasoning", "thinking"):
            role = "assistant"
            thinking = _content_to_text(
                message.get("summary")
            ) or _content_to_text(message.get("content"))
            if message.get("encrypted_content"):
                extra["encrypted_content"] = message["encrypted_content"]
        else:
            role = role or "user"
            text = _content_to_text(message.get("content"))
    elif protocol == "anthropic":
        role = role or "user"
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text, thinking, tool_calls, tool_results, extra = (
                _extract_blocks(content)
            )
        else:
            text = _content_to_text(content)
    else:
        role = role or "user"
        content = message.get("content")
        if isinstance(content, list):
            text, thinking, tool_calls, tool_results, extra = (
                _extract_blocks(content)
            )
        else:
            text = _content_to_text(content)
        if role == "assistant":
            thinking = (
                thinking
                or _content_to_text(message.get("reasoning_content"))
                or _content_to_text(message.get("reasoning"))
            )
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                item = {
                    "id": call.get("id"),
                    "name": function.get("name") or "",
                    "arguments": function.get("arguments"),
                }
                if not any(
                    existing.get("id") == item["id"]
                    for existing in tool_calls
                ):
                    tool_calls.append(item)
            if message.get("refusal"):
                extra["refusal"] = message["refusal"]
        elif role in ("tool", "function") and not tool_results:
            tool_results.append(
                {
                    "id": message.get("tool_call_id") or message.get("id"),
                    "name": message.get("name") or "",
                    "content": _content_to_text(message.get("content")),
                    "is_error": bool(message.get("is_error")),
                }
            )

    result = {"role": role or "unknown"}
    if text:
        result["text"] = text
    if thinking:
        result["thinking"] = thinking
    if tool_calls:
        result["tool_calls"] = tool_calls
    if tool_results:
        result["tool_results"] = tool_results
    if extra:
        result["extra"] = extra
    if len(result) == 1:
        result["text"] = ""
    return result


def _messages_hash(messages):
    """按规范化消息内容计算列表哈希，用于会话归并。"""
    if not isinstance(messages, list) or not messages:
        return None
    try:
        canonical = _canonical_json(
            [_normalize_message("chat", message) for message in messages]
        )
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(
        canonical.encode("utf-8", errors="replace")
    ).hexdigest()


def _message_hash(protocol, message):
    normalized = _normalize_message(protocol, message)
    try:
        canonical = _canonical_json(normalized)
    except (TypeError, ValueError):
        return None, None
    digest = hashlib.sha256(
        (protocol + "\0" + canonical).encode("utf-8", errors="replace")
    ).hexdigest()
    return digest, canonical


def _message_role_kind(message):
    """返回 (role, kind)，kind 只用于展示分组。"""
    if not isinstance(message, dict):
        return "unknown", "other"
    role = str(message.get("role") or "unknown")
    if message.get("tool_results"):
        return role, "tool_result"
    if message.get("tool_calls"):
        return role, "tool_call"
    if message.get("thinking"):
        return role, "thinking"
    return role, "text"


def _common_prefix(left, right):
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


# Claude Code 会以 user 角色注入这类提示，不计入用户对话。
_INJECTED_USER_PREFIXES = (
    "The user stepped away and is coming back.",
)


def _user_message_text(message):
    if not isinstance(message, dict):
        return ""
    if _is_normalized_message(message):
        text = message.get("text")
        return text if isinstance(text, str) else ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _user_turn_count(messages):
    if not isinstance(messages, list):
        return 0
    count = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") != "user":
            continue
        if _is_normalized_message(message):
            if message.get("tool_results") and not message.get("text"):
                continue
        else:
            if message.get("type") == "tool_result":
                continue
            content = message.get("content")
            if isinstance(content, list) and content and all(
                isinstance(part, dict) and part.get("type") == "tool_result"
                for part in content
            ):
                continue
        text = _user_message_text(message).strip()
        if text and not text.startswith(_INJECTED_USER_PREFIXES):
            count += 1
    return count


def _encode_cursor(updated_at, session_id):
    # 使用可往返的浮点表示，避免固定小数位四舍五入后把游标自身
    # 重新包含进下一页（时间戳精度不足会间歇性重复一条记录）。
    return f"{repr(float(updated_at))}:{session_id}"


def _decode_cursor(cursor):
    if not isinstance(cursor, str) or ":" not in cursor:
        return None
    raw, session_id = cursor.split(":", 1)
    try:
        return float(raw), session_id
    except ValueError:
        return None


class SessionStore:
    def __init__(self, cfg, base_dir=None):
        self.cfg = cfg
        if base_dir is None:
            base_dir = getattr(cfg, "base_dir", None)
        base = Path(base_dir).resolve() if base_dir else Path.cwd()
        self.dir = Path(cfg.dir)
        if not self.dir.is_absolute():
            self.dir = base / self.dir
        runtime_dir = getattr(cfg, "runtime_dir", "") or ""
        if runtime_dir:
            self.runtime_dir = Path(runtime_dir)
            if not self.runtime_dir.is_absolute():
                self.runtime_dir = base / self.runtime_dir
        else:
            # 未配置 runtime_dir：直接写持久目录，不做快照/定时备份。
            self.runtime_dir = self.dir
        self.use_runtime_dir = (
            self.runtime_dir.resolve() != self.dir.resolve()
        )
        self.db_path = self.runtime_dir / "index.sqlite3"
        self.backup_path = self.dir / "index.sqlite3"
        self._lock = threading.Lock()
        self._backup_lock = threading.Lock()
        self._dirty = False
        self._local = threading.local()
        self._conn = None
        self._initialized = False
        # 每会话最近一条请求的完整消息 id 序列，避免写入时反复重建。
        self._seq_cache = {}
        self._seq_cache_limit = 64

    @property
    def backup_enabled(self):
        """只有使用独立运行目录时才需要快照与定时备份。"""
        return self.use_runtime_dir

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _open(self):
        conn = sqlite3.connect(
            self.db_path, check_same_thread=False, timeout=10
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self.dir.mkdir(parents=True, exist_ok=True)
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            if self.use_runtime_dir:
                self._restore_snapshot()
            conn = self._open()
            conn.executescript(SCHEMA)
            # 旧库补列：CREATE TABLE IF NOT EXISTS 不会修改已有表结构。
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(requests)")
            }
            if "finish_reason" not in columns:
                conn.execute(
                    "ALTER TABLE requests ADD COLUMN finish_reason TEXT"
                )
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
            self._conn = conn
            self._initialized = True
        # 进程重启后不会再有正在写入的请求，清理所有半成品。
        for part in self.runtime_dir.rglob("*.part"):
            try:
                part.unlink()
            except OSError:
                pass

    def _restore_snapshot(self):
        """启动时把持久目录里的快照恢复到运行时目录（通常是内存盘）。"""
        if not self.use_runtime_dir:
            return
        if not self.backup_path.exists():
            return
        for suffix in ("-wal", "-shm"):
            stale = Path(str(self.db_path) + suffix)
            if stale.exists():
                try:
                    stale.unlink()
                except OSError:
                    pass
        tmp = self.db_path.with_name(self.db_path.name + ".restore")
        try:
            shutil.copy2(self.backup_path, tmp)
            os.replace(tmp, self.db_path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def backup(self, force=False):
        """把运行时目录中的数据库在线备份到持久目录。"""
        if not self._initialized or not self.use_runtime_dir:
            return False
        with self._backup_lock:
            if not force and not self._dirty:
                return False
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.backup_path.with_name(
                self.backup_path.name + ".tmp"
            )
            try:
                if tmp.exists():
                    tmp.unlink()
                source = sqlite3.connect(self.db_path, timeout=30)
                target = sqlite3.connect(tmp, timeout=30)
                try:
                    target.execute("PRAGMA journal_mode=DELETE")
                    source.backup(target)
                    target.commit()
                finally:
                    target.close()
                    source.close()
                os.replace(tmp, self.backup_path)
                # 持久目录里不应残留旧主库的 WAL/SHM 文件。
                for suffix in ("-wal", "-shm"):
                    stale = Path(str(self.backup_path) + suffix)
                    if stale.exists():
                        try:
                            stale.unlink()
                        except OSError:
                            pass
                self._dirty = False
                return True
            except BaseException:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self.backup(force=True)
                except Exception:
                    pass
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                self._conn.close()
                self._conn = None
            self._initialized = False
            self._seq_cache.clear()

    def _read_conn(self):
        self.initialize()
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            self._local.conn = conn
        return conn

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def write_request(self, analysis, legacy=None):
        """写入一次请求的消息与索引，返回 (session_id, None)。

        ``legacy`` 仅用于兼容旧调用 ``write_request(doc, analysis)``；
        新代码直接传 analysis。
        """
        if legacy is not None:
            analysis = legacy
        self.initialize()
        request_id = str(analysis["request_id"])
        ts = float(analysis["ts"])
        protocol = analysis.get("protocol") or _protocol_from_path(
            analysis.get("path") or ""
        )
        request_oversize = bool(analysis.get("request_oversize"))
        response_oversize = bool(analysis.get("response_oversize"))
        merge_source = (
            analysis.get("merge_messages")
            or analysis.get("messages")
            or []
        )
        merge_messages = [
            _normalize_message(protocol, message)
            for message in merge_source
        ]
        analysis["merge_messages"] = merge_messages
        analysis["messages_hash"] = _messages_hash(merge_messages)
        analysis["messages_count"] = len(merge_messages)
        analysis["user_turns"] = _user_turn_count(merge_messages)
        stored_messages = (
            []
            if request_oversize
            else [
                _normalize_message(protocol, message)
                for message in analysis.get("messages") or []
            ]
        )
        replies = (
            []
            if response_oversize
            else [
                _normalize_message(protocol, message)
                for message in analysis.get("replies") or []
            ]
        )
        analysis["message_bytes"] = sum(
            len(_canonical_json(message).encode("utf-8"))
            for message in stored_messages
        )
        oversize = request_oversize or response_oversize

        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                session_id, created = self._resolve_session(conn, analysis)
                self._touch_session(conn, session_id, analysis, created)

                if request_oversize:
                    ids = []
                else:
                    ids = [
                        self._message_id(conn, session_id, message, protocol, ts)
                        for message in stored_messages
                    ]

                base_request = None
                base_count = 0
                if ids:
                    base_request, base_count = self._base_for(
                        conn, session_id, ids
                    )
                message_count = len(ids) if not request_oversize else 0

                user_turns = int(analysis.get("user_turns") or 0)
                previous_turn = conn.execute(
                    "SELECT user_turns FROM requests WHERE session_id=? "
                    "ORDER BY ts DESC, id DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
                previous_turns = (
                    int(previous_turn["user_turns"] or 0)
                    if previous_turn is not None
                    else 0
                )
                analysis["has_user_turn"] = user_turns > previous_turns

                self._insert_request(
                    conn,
                    analysis,
                    session_id,
                    protocol,
                    message_count,
                    base_request,
                    base_count,
                    oversize,
                )
                if not request_oversize:
                    self._insert_request_messages(
                        conn, request_id, base_count, ids
                    )
                reply_count = 0
                if not response_oversize:
                    reply_count = self._insert_replies(
                        conn, session_id, request_id, replies, protocol, ts
                    )
                conn.execute(
                    "UPDATE requests SET reply_count=? WHERE id=?",
                    (reply_count, request_id),
                )
                if ids:
                    self._cache_sequence(session_id, request_id, ids)
                conn.commit()
                self._dirty = True
            except BaseException:
                conn.rollback()
                raise
        return session_id, None

    def _insert_request(
        self,
        conn,
        analysis,
        session_id,
        protocol,
        message_count,
        base_request,
        base_count,
        oversize,
    ):
        conn.execute(
            """
            INSERT INTO requests (
              id, session_id, ts, user, model, backend, method, path, query,
              client_ip, status, duration_ms, prompt_tokens, completion_tokens,
              cache_read_tokens, cache_creation_tokens, usage_source,
              request_bytes, response_bytes, stream, aborted, oversize, error,
              finish_reason, protocol, message_count, message_bytes, base_request,
              base_count, reply_count, messages_hash, messages_count,
              user_turns, has_user_turn
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                str(analysis["request_id"]),
                session_id,
                float(analysis["ts"]),
                analysis.get("user"),
                analysis.get("model"),
                analysis.get("backend"),
                analysis.get("method"),
                analysis.get("path"),
                analysis.get("query"),
                analysis.get("client_ip"),
                analysis.get("status"),
                analysis.get("duration_ms"),
                analysis.get("prompt_tokens"),
                analysis.get("completion_tokens"),
                analysis.get("cache_read_tokens"),
                analysis.get("cache_creation_tokens"),
                analysis.get("usage_source") or "missing",
                analysis.get("request_bytes"),
                analysis.get("response_bytes"),
                1 if analysis.get("stream") else 0,
                1 if analysis.get("aborted") else 0,
                1 if oversize else 0,
                analysis.get("error"),
                analysis.get("finish_reason"),
                protocol,
                message_count,
                analysis.get("message_bytes"),
                base_request,
                base_count,
                0,
                analysis.get("messages_hash"),
                analysis.get("messages_count"),
                analysis.get("user_turns"),
                1 if analysis.get("has_user_turn") else 0,
            ),
        )

    def _message_id(self, conn, session_id, message, protocol, ts):
        digest, canonical = _message_hash(protocol, message)
        if digest is None:
            digest = hashlib.sha256(
                repr(message).encode("utf-8", errors="replace")
            ).hexdigest()
            canonical = repr(message)
        row = conn.execute(
            "SELECT id FROM messages WHERE session_id=? AND hash=?",
            (session_id, digest),
        ).fetchone()
        if row is not None:
            return row["id"]
        role, kind = _message_role_kind(message)
        payload = gzip.compress(
            canonical.encode("utf-8", errors="replace"), compresslevel=6
        )
        cursor = conn.execute(
            """
            INSERT INTO messages (
              session_id, hash, protocol, role, kind, payload,
              payload_bytes, first_ts
            ) VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                session_id,
                digest,
                protocol,
                role,
                kind,
                payload,
                len(canonical.encode("utf-8", errors="replace")),
                ts,
            ),
        )
        return cursor.lastrowid

    def _insert_request_messages(self, conn, request_id, base_count, ids):
        if len(ids) <= base_count:
            return
        conn.executemany(
            "INSERT INTO request_messages (request_id, position, message_id) "
            "VALUES (?,?,?)",
            [
                (request_id, position, message_id)
                for position, message_id in enumerate(ids[base_count:], base_count)
            ],
        )

    def _insert_replies(self, conn, session_id, request_id, replies, protocol, ts):
        count = 0
        for position, reply in enumerate(replies):
            message_id = self._message_id(conn, session_id, reply, protocol, ts)
            conn.execute(
                "INSERT INTO request_replies (request_id, position, message_id) "
                "VALUES (?,?,?)",
                (request_id, position, message_id),
            )
            count += 1
        return count

    def _cache_sequence(self, session_id, request_id, ids):
        self._seq_cache.pop(session_id, None)
        self._seq_cache[session_id] = (request_id, ids)
        while len(self._seq_cache) > self._seq_cache_limit:
            self._seq_cache.pop(next(iter(self._seq_cache)))

    def _base_for(self, conn, session_id, ids):
        cached = self._seq_cache.get(session_id)
        if cached is not None:
            base_request, previous = cached
            return base_request, _common_prefix(previous, ids)
        row = conn.execute(
            """
            SELECT id FROM requests
            WHERE session_id=? AND message_count>0
            ORDER BY ts DESC, id DESC LIMIT 1
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            return None, 0
        base_request = row["id"]
        previous = self._sequence_conn(conn, base_request)
        return base_request, _common_prefix(previous, ids)

    def _sequence_conn(self, conn, request_id):
        """从请求链重建完整消息 id 序列。"""
        chain = []
        current = request_id
        visited = set()
        while current and current not in visited:
            visited.add(current)
            row = conn.execute(
                "SELECT base_request, base_count FROM requests WHERE id=?",
                (current,),
            ).fetchone()
            if row is None:
                break
            chain.append(
                (current, int(row["base_count"] or 0))
            )
            current = row["base_request"]
        sequence = []
        for current_id, base_count in reversed(chain):
            rows = conn.execute(
                "SELECT message_id FROM request_messages "
                "WHERE request_id=? ORDER BY position",
                (current_id,),
            ).fetchall()
            if base_count > len(sequence):
                base_count = len(sequence)
            sequence = sequence[:base_count] + [
                row["message_id"] for row in rows
            ]
        return sequence

    def _resolve_session(self, conn, analysis):
        """按显式会话头 > 消息前缀链 > 首条消息指纹 > 新建 的顺序归并。"""
        user = analysis.get("user") or ""
        ts = float(analysis["ts"])
        window = self.cfg.session_window_seconds

        hint = analysis.get("session_hint")
        if hint:
            session_id = "h_" + hashlib.sha256(
                f"{user}\0{hint}".encode("utf-8")
            ).hexdigest()[:16]
            row = conn.execute(
                "SELECT id FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            return session_id, row is None

        # 链式归并：下一轮请求会把上一轮的完整 messages 作为前缀回传，
        # 只比较请求侧内容，不依赖助手回复。
        messages = analysis.get("merge_messages") or analysis.get("messages") or []
        messages_count = analysis.get("messages_count")
        if messages_count is None:
            messages_count = len(messages) if isinstance(messages, list) else 0
        if messages_count > 1 and user:
            rows = conn.execute(
                """
                SELECT r.session_id, r.messages_hash, r.messages_count
                FROM requests r
                JOIN sessions s ON s.id = r.session_id
                WHERE r.ts>=? AND COALESCE(r.user, '')=?
                  AND r.path=? AND r.messages_count>0
                  AND r.messages_count<?
                ORDER BY r.ts DESC LIMIT 10
                """,
                (
                    ts - window,
                    user,
                    analysis.get("path") or "",
                    messages_count,
                ),
            ).fetchall()
            for row in rows:
                count = row["messages_count"]
                if not count or not row["messages_hash"]:
                    continue
                if _messages_hash(messages[:count]) == row["messages_hash"]:
                    return row["session_id"], False

        fingerprint = analysis.get("fingerprint")
        if fingerprint:
            row = conn.execute(
                """
                SELECT id FROM sessions
                WHERE fingerprint=? AND updated_at>=?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (fingerprint, ts - window),
            ).fetchone()
            if row is not None:
                return row["id"], False

        return "s_" + uuid4().hex[:16], True

    def _touch_session(self, conn, session_id, analysis, created):
        ts = float(analysis["ts"])
        upstream = analysis.get("usage_source") == "upstream"
        prompt = int(analysis.get("prompt_tokens") or 0) if upstream else 0
        completion = (
            int(analysis.get("completion_tokens") or 0) if upstream else 0
        )
        if created:
            conn.execute(
                """
                INSERT OR IGNORE INTO sessions (
                  id, user, title, first_model, fingerprint,
                  created_at, updated_at, request_count,
                  prompt_tokens, completion_tokens, last_status
                ) VALUES (?,?,?,?,?,?,?,0,0,0,?)
                """,
                (
                    session_id,
                    analysis.get("user"),
                    analysis.get("title"),
                    analysis.get("model"),
                    analysis.get("fingerprint"),
                    ts,
                    ts,
                    analysis.get("status"),
                ),
            )
        conn.execute(
            """
            UPDATE sessions SET
              updated_at=?,
              request_count=request_count+1,
              prompt_tokens=prompt_tokens+?,
              completion_tokens=completion_tokens+?,
              last_status=?
            WHERE id=?
            """,
            (ts, prompt, completion, analysis.get("status"), session_id),
        )

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_sessions(
        self,
        limit=30,
        cursor=None,
        user=None,
        model=None,
        query=None,
        ts_from=None,
        ts_to=None,
        offset=0,
    ):
        conn = self._read_conn()
        if offset:
            # offset 分页与游标分页互斥，后者用于兼容旧调用方。
            cursor = None
        filter_clauses = []
        filter_params = []
        cursor_clauses = []
        cursor_params = []
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded is not None:
                updated_at, session_id = decoded
                cursor_clauses.append(
                    "(s.updated_at < ? OR (s.updated_at = ? AND s.id < ?))"
                )
                cursor_params.extend([updated_at, updated_at, session_id])
        if user:
            filter_clauses.append("s.user = ?")
            filter_params.append(user)
        if model:
            filter_clauses.append(
                "EXISTS (SELECT 1 FROM requests r "
                "WHERE r.session_id = s.id AND r.model = ?)"
            )
            filter_params.append(model)
        if query:
            filter_clauses.append("(s.title LIKE ? OR s.user LIKE ?)")
            like = f"%{query}%"
            filter_params.extend([like, like])
        if ts_from is not None:
            filter_clauses.append("s.updated_at >= ?")
            filter_params.append(float(ts_from))
        if ts_to is not None:
            filter_clauses.append("s.updated_at <= ?")
            filter_params.append(float(ts_to))

        filter_where = (
            " WHERE " + " AND ".join(filter_clauses) if filter_clauses else ""
        )
        total = conn.execute(
            f"SELECT COUNT(*) FROM sessions s{filter_where}", filter_params
        ).fetchone()[0]

        clauses = filter_clauses + cursor_clauses
        params = filter_params + cursor_params
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        limit = max(1, min(int(limit), 100))
        sql = (
            f"SELECT s.* FROM sessions s{where} "
            "ORDER BY s.updated_at DESC, s.id DESC LIMIT ?"
        )
        query_params = [*params, limit + 1]
        if offset:
            sql += " OFFSET ?"
            query_params.append(int(offset))
        rows = conn.execute(sql, query_params).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        sessions = [_row_dict(row) for row in rows]
        next_cursor = None
        if has_more and sessions:
            last = sessions[-1]
            next_cursor = _encode_cursor(last["updated_at"], last["id"])
        return {
            "sessions": sessions,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "total": total,
        }

    def get_session(self, session_id, limit=1000):
        conn = self._read_conn()
        row = conn.execute(
            "SELECT * FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        requests = conn.execute(
            """
            SELECT id, session_id, ts, user, model, backend, method, path,
                   query, client_ip, status, duration_ms, prompt_tokens,
                   completion_tokens, cache_read_tokens,
                   cache_creation_tokens, usage_source, request_bytes,
                   response_bytes, stream, aborted, oversize, error,
                   finish_reason, protocol, message_count, message_bytes,
                   base_request, base_count, reply_count, user_turns,
                   has_user_turn
            FROM requests WHERE session_id=?
            ORDER BY ts ASC, id ASC LIMIT ?
            """,
            (session_id, max(1, min(int(limit), 2000))),
        ).fetchall()
        items = []
        for item in requests:
            data = _row_dict(item)
            # path 保留原值用于详情展示，family 供页面标签使用。
            data["family"] = _path_family(data.get("path"))
            items.append(data)
        session = _row_dict(row)
        # 会话标签沿用首轮请求的协议族，与聚合指纹的判定口径一致。
        session["family"] = items[0]["family"] if items else None
        return {"session": session, "requests": items}

    def _decode_payload(self, payload):
        if isinstance(payload, bytes):
            payload = gzip.decompress(payload)
        elif isinstance(payload, str):
            payload = payload.encode("utf-8")
        return json.loads(payload.decode("utf-8", errors="replace"))

    def _load_messages(self, conn, request_id, table="request_messages"):
        rows = conn.execute(
            f"""
            SELECT m.payload FROM {table} rm
            JOIN messages m ON m.id = rm.message_id
            WHERE rm.request_id=?
            ORDER BY rm.position
            """,
            (request_id,),
        ).fetchall()
        return [self._decode_payload(row["payload"]) for row in rows]

    def get_request(self, request_id):
        conn = self._read_conn()
        row = conn.execute(
            "SELECT * FROM requests WHERE id=?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        # 响应超限时请求消息仍然存在；请求超限时该请求没有消息行。
        messages = self._load_messages(conn, request_id)
        replies = self._load_messages(conn, request_id, "request_replies")
        usage = {
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "cache_read_tokens": row["cache_read_tokens"],
            "cache_creation_tokens": row["cache_creation_tokens"],
            "source": row["usage_source"] or "missing",
        }
        return {
            "request_id": row["id"],
            "session_id": row["session_id"],
            "ts": datetime.fromtimestamp(row["ts"])
            .astimezone()
            .isoformat(timespec="milliseconds"),
            "duration_ms": row["duration_ms"],
            "method": row["method"],
            "path": row["path"],
            "query": row["query"],
            "user": row["user"],
            "model": row["model"],
            "backend": row["backend"],
            "client_ip": row["client_ip"],
            "status": row["status"],
            "finish_reason": row["finish_reason"],
            "stream": bool(row["stream"]),
            "aborted": bool(row["aborted"]),
            "oversize": bool(row["oversize"]),
            "error": row["error"],
            "protocol": row["protocol"],
            "usage": usage,
            "messages": messages,
            "replies": replies,
            "message_count": row["message_count"],
            "message_bytes": row["message_bytes"],
            "base_request": row["base_request"],
            "base_count": row["base_count"],
            "reply_count": row["reply_count"],
            "bootstrap": (
                row["base_request"] is None and row["message_count"] > 0
            ),
            "truncated": bool(row["oversize"]),
            "dropped_bytes": 0,
        }

    def get_request_context(self, request_id):
        """返回该请求当时的完整消息序列（按需拼装，不落盘）。"""
        conn = self._read_conn()
        row = conn.execute(
            "SELECT id FROM requests WHERE id=?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        ids = self._sequence_conn(conn, request_id)
        if not ids:
            return []
        by_id = {}
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT id, payload FROM messages WHERE id IN ({placeholders})",
                batch,
            ).fetchall()
            for item in rows:
                by_id[item["id"]] = self._decode_payload(item["payload"])
        return [by_id[item] for item in ids if item in by_id]

    def get_response(self, request_id):
        conn = self._read_conn()
        row = conn.execute(
            "SELECT * FROM requests WHERE id=?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        replies = self._load_messages(conn, request_id, "request_replies")
        usage = {
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "cache_read_tokens": row["cache_read_tokens"],
            "cache_creation_tokens": row["cache_creation_tokens"],
            "source": row["usage_source"] or "missing",
        }
        return {
            "request_id": request_id,
            "replies": replies,
            "omitted": bool(row["oversize"]) and not replies,
        }

    def export_session(self, session_id):
        info = self.get_session(session_id)
        if info is None:
            return None

        def generate():
            yield (
                '{"session":'
                + json.dumps(info["session"], ensure_ascii=False)
                + ',"requests":['
            ).encode("utf-8")
            first = True
            for item in info["requests"]:
                doc = self.get_request(item["id"])
                if doc is None:
                    continue
                if not first:
                    yield b","
                first = False
                # 导出只保留会话消息模型，不带兼容字段。
                keep = (
                    "request_id", "session_id", "ts", "duration_ms",
                    "method", "path", "query", "user", "model", "backend",
                    "client_ip", "status", "finish_reason", "stream", "aborted",
                    "oversize", "error", "protocol", "usage", "messages",
                    "replies", "message_count", "message_bytes", "base_request",
                    "base_count", "reply_count", "bootstrap",
                )
                payload = {key: doc.get(key) for key in keep}
                yield json.dumps(payload, ensure_ascii=False).encode("utf-8")
            yield b"]}"

        return generate()

    def filter_options(self, limit=100):
        """返回筛选框的候选用户和模型（按出现次数排序）。"""
        conn = self._read_conn()
        users = [
            row["user"]
            for row in conn.execute(
                """
                SELECT user, COUNT(*) AS n FROM sessions
                WHERE user IS NOT NULL AND TRIM(user) <> ''
                GROUP BY user ORDER BY n DESC, user ASC LIMIT ?
                """,
                (limit,),
            )
        ]
        models = [
            row["model"]
            for row in conn.execute(
                """
                SELECT model, COUNT(*) AS n FROM requests
                WHERE model IS NOT NULL AND TRIM(model) <> ''
                GROUP BY model ORDER BY n DESC, model ASC LIMIT ?
                """,
                (limit,),
            )
        ]
        return {"users": users, "models": models}

    def stats(self):
        conn = self._read_conn()
        session_count = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions"
        ).fetchone()["n"]
        row = conn.execute(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(payload_bytes), 0) AS bytes
            FROM messages
            """
        ).fetchone()
        request_count = conn.execute(
            "SELECT COUNT(*) AS n FROM requests"
        ).fetchone()["n"]
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        backup_bytes = (
            self.backup_path.stat().st_size
            if self.backup_path.exists()
            else 0
        )
        return {
            "sessions": session_count,
            "requests": request_count,
            "recorded_bytes": row["bytes"],
            "db_bytes": db_bytes,
            "backup_bytes": backup_bytes,
            "dir": str(self.dir),
            "runtime_dir": str(self.runtime_dir),
        }

    def title_needs_generation(self, session_id, min_requests=1):
        """会话至少有一次成功请求且尚未生成过模型标题时返回 True。"""
        conn = self._read_conn()
        row = conn.execute(
            "SELECT title_generated FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
        if row is None or row["title_generated"]:
            return False
        count = conn.execute(
            """
            SELECT COUNT(*) AS n FROM requests
            WHERE session_id=? AND status BETWEEN 200 AND 299
              AND aborted=0
            """,
            (session_id,),
        ).fetchone()["n"]
        return count >= min_requests

    def set_session_title(self, session_id, title):
        """写入模型生成的标题，并永久标记为已生成。"""
        value = " ".join(str(title or "").split())[:30]
        if not value:
            return False
        self.initialize()
        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    "UPDATE sessions SET title=?, title_generated=1 "
                    "WHERE id=?",
                    (value, session_id),
                )
                conn.commit()
                if cursor.rowcount > 0:
                    self._dirty = True
            except BaseException:
                conn.rollback()
                raise
        return cursor.rowcount > 0

    def delete_session(self, session_id):
        self.initialize()
        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                removed = self._delete_session(conn, session_id)
                self._seq_cache.pop(session_id, None)
                conn.commit()
                self._dirty = True
            except BaseException:
                conn.rollback()
                raise
        return removed

    def delete_sessions(self, session_ids):
        """批量删除会话及其消息与索引，返回实际删除的会话数。"""
        self.initialize()
        unique = []
        seen = set()
        for item in session_ids or []:
            if not isinstance(item, str) or item in seen:
                continue
            seen.add(item)
            unique.append(item)
        if not unique:
            return 0
        removed = 0
        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                for session_id in unique[:1000]:
                    exists = conn.execute(
                        "SELECT 1 FROM sessions WHERE id=?", (session_id,)
                    ).fetchone()
                    if exists is None:
                        continue
                    self._delete_session(conn, session_id)
                    self._seq_cache.pop(session_id, None)
                    removed += 1
                conn.commit()
                if removed:
                    self._dirty = True
            except BaseException:
                conn.rollback()
                raise
        return removed

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------
    def cleanup(self, now=None):
        self.initialize()
        now = time.time() if now is None else now
        removed_sessions = 0
        removed_bytes = 0
        removed_files = 0
        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self.cfg.retention_days > 0:
                    cutoff = now - self.cfg.retention_days * 86400
                    rows = conn.execute(
                        "SELECT id FROM sessions WHERE updated_at < ? LIMIT 500",
                        (cutoff,),
                    ).fetchall()
                    for row in rows:
                        stats = self._delete_session(conn, row["id"])
                        self._seq_cache.pop(row["id"], None)
                        removed_sessions += 1
                        removed_bytes += stats["bytes"]
                        removed_files += stats["files"]

                if self.cfg.max_total_bytes > 0:
                    rows = conn.execute(
                        """
                        SELECT s.id, s.updated_at,
                               COALESCE(SUM(m.payload_bytes), 0) AS bytes
                        FROM sessions s
                        LEFT JOIN messages m ON m.session_id = s.id
                        GROUP BY s.id
                        ORDER BY s.updated_at ASC
                        """
                    ).fetchall()
                    total = sum(row["bytes"] for row in rows)
                    for row in rows:
                        if total <= self.cfg.max_total_bytes:
                            break
                        stats = self._delete_session(conn, row["id"])
                        self._seq_cache.pop(row["id"], None)
                        total -= row["bytes"]
                        removed_sessions += 1
                        removed_bytes += stats["bytes"]
                        removed_files += stats["files"]
                conn.commit()
                if removed_sessions:
                    self._dirty = True
            except BaseException:
                conn.rollback()
                raise
        return {
            "removed_sessions": removed_sessions,
            "removed_bytes": removed_bytes,
            "removed_files": removed_files,
        }

    def _delete_session(self, conn, session_id):
        row = conn.execute(
            """
            SELECT COALESCE(SUM(payload_bytes), 0) AS bytes
            FROM messages WHERE session_id=?
            """,
            (session_id,),
        ).fetchone()
        total = int(row["bytes"] or 0)
        conn.execute(
            "DELETE FROM request_messages WHERE request_id IN "
            "(SELECT id FROM requests WHERE session_id=?)",
            (session_id,),
        )
        conn.execute(
            "DELETE FROM request_replies WHERE request_id IN "
            "(SELECT id FROM requests WHERE session_id=?)",
            (session_id,),
        )
        conn.execute(
            "DELETE FROM messages WHERE session_id=?", (session_id,)
        )
        conn.execute(
            "DELETE FROM requests WHERE session_id=?", (session_id,)
        )
        conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        return {"bytes": total, "files": 0}
