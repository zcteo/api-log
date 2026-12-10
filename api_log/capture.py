"""完整会话采集：请求/响应 tee、有界队列、后台落盘与解析。

事件循环侧只做 O(1) 操作：请求开始时登记对象，响应块只做
``put_nowait``；队列按字节限流，满了就丢弃并记账，绝不反压客户端。
磁盘写入、JSON 构造、SSE 解析和 SQLite 更新全部在专用单线程中完成。
"""

import asyncio
import gzip
import ipaddress
import json
import re
import threading
import time
import zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from uuid import uuid4

import httpx

from .compat import to_thread
from .store import (
    SessionStore, _messages_hash, _normalize_message, _path_family,
    _protocol_from_path, _user_turn_count,
)
from .title import generate_fixed_title, generate_title

QUEUE_MAX_ITEMS = 8192
BATCH_MAX_ITEMS = 256
BATCH_WAIT_SECONDS = 0.1
DRAIN_TIMEOUT_SECONDS = 5.0
CLEANUP_FIRST_DELAY_SECONDS = 60
CLEANUP_INTERVAL_SECONDS = 3600

# 客户端显式会话标识头，命中后直接归入同一会话。
SESSION_HEADERS = (
    "session_id",
    "session-id",
    "x-session-id",
    "x-claude-code-session-id",
    "x-codex-session-id",
    "conversation-id",
    "x-conversation-id",
    "x-session-affinity",
)
MAX_SESSION_HINT = 512


def _default_log(*args):
    return None


class _NullRecord:
    """采集关闭时的零开销占位对象。"""

    def feed(self, chunk):
        pass

    def mark_aborted(self):
        pass

    def fail(self, message):
        pass

    def finish(self, status=None, content_type=None, content_encoding=None):
        pass


NULL_RECORD = _NullRecord()


def _parse_ip(value):
    value = str(value or "").strip().strip('"')
    if not value:
        return None
    if value.startswith("[") and "]" in value:
        value = value[1 : value.index("]")]
    elif value.count(":") == 1 and "." in value:
        value = value.rsplit(":", 1)[0]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _client_ip(request, cfg):
    """优先取反向代理写入的客户端地址。"""
    peer = request.client.host if request.client else None
    if not peer:
        return None
    trusted = (
        peer in ("127.0.0.1", "::1")
        or bool(getattr(cfg, "trust_proxy_headers", False))
    )
    if trusted:
        real = _parse_ip(request.headers.get("x-real-ip"))
        if real:
            return real
        forwarded = request.headers.get("x-forwarded-for") or ""
        for part in forwarded.split(","):
            ip = _parse_ip(part)
            if ip:
                return ip
    return peer


class RequestRecord:
    __slots__ = (
        "recorder",
        "request_id",
        "start_ts",
        "start_mono",
        "method",
        "path",
        "query",
        "client_ip",
        "user",
        "model",
        "backend",
        "body",
        "headers",
        "session_hint",
        "part_path",
        "response_content_type",
        "response_encoding",
        "status",
        "error",
        "aborted",
        "finished",
        "truncated",
        "dropped_bytes",
        "received_bytes",
        "saved_bytes",
        "context",
    )

    def __init__(self, recorder, request, body, model, backend, username,
                 context=None):
        self.recorder = recorder
        self.request_id = "r_" + uuid4().hex[:20]
        self.start_ts = time.time()
        self.start_mono = time.monotonic()
        self.method = request.method
        self.path = request.url.path
        self.query = request.url.query or ""
        self.client_ip = _client_ip(request, recorder.cfg)
        self.user = username
        self.model = model
        self.backend = backend
        if context is not None and not context.path:
            # 宿主没有显式提供路径时，用本次请求补全，标题生成需要按
            # 同一协议调用上游。
            context = replace(
                context,
                path=request.url.path,
                query=request.url.query or "",
            )
        self.context = context
        self.body = body
        self.headers = {
            "content-type": request.headers.get("content-type", "")
        }
        self.session_hint = _session_hint(request.headers)
        date = datetime.fromtimestamp(self.start_ts).strftime("%Y-%m-%d")
        self.part_path = (
            recorder.store.runtime_dir / date / f"{self.request_id}.part"
        )
        self.response_content_type = ""
        self.response_encoding = ""
        self.status = None
        self.error = None
        self.aborted = False
        self.finished = False
        self.truncated = False
        self.dropped_bytes = 0
        self.received_bytes = 0
        self.saved_bytes = 0

    def feed(self, chunk):
        self.recorder.feed(self, chunk)

    def mark_aborted(self):
        self.aborted = True

    def fail(self, message):
        if not self.error:
            self.error = str(message)
        self.finish(status=None)

    def finish(self, status=None, content_type=None, content_encoding=None):
        if self.finished:
            return
        self.finished = True
        if content_type:
            self.response_content_type = content_type
        if content_encoding:
            self.response_encoding = content_encoding
        self.recorder.finish(self, status)


def _session_hint(headers):
    for name in SESSION_HEADERS:
        value = headers.get(name)
        if value and len(value) <= MAX_SESSION_HINT:
            return value
    return None


def _body_session_hint(payload):
    """请求体里的会话标识优先于请求头。"""
    if not isinstance(payload, dict):
        return None
    cache_key = payload.get("prompt_cache_key")
    if isinstance(cache_key, str):
        value = cache_key.strip()
        if value and len(value) <= MAX_SESSION_HINT:
            return value
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        user_id = metadata.get("user_id")
        if isinstance(user_id, (str, int)) and not isinstance(user_id, bool):
            value = str(user_id).strip()
            if value and len(value) <= MAX_SESSION_HINT:
                return value
    return None


class SessionRecorder:
    def __init__(self, cfg, store=None, *, log=None, title_generator=None):
        self.cfg = cfg
        self.store = store or SessionStore(cfg)
        self.log = log or _default_log
        self.enabled = bool(cfg.enabled)
        self._queue = None
        self._consumer = None
        self._cleanup_task = None
        self._backup_task = None
        self._executor = None
        self._started = False
        self._queued_bytes = 0
        self._dropped_total = 0
        self._files = OrderedDict()
        self.title_generator = title_generator
        self._title_client = None
        self._title_contexts = OrderedDict()
        self._title_contexts_lock = threading.Lock()
        self._loop = None
        self._title_lock = threading.Lock()
        self._title_pending = set()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self):
        if not self.enabled or self._started:
            return
        try:
            await to_thread(self.store.initialize)
        except Exception as exc:
            self.enabled = False
            self.log(f"[session] disabled: cannot initialize store: {exc}")
            return
        self._loop = asyncio.get_running_loop()
        if self._title_enabled():
            # 标题生成只访问上游，不占用采集写盘线程。
            self._title_client = httpx.AsyncClient(
                timeout=self._title_timeout(),
                trust_env=False,
            )
        self._queue = asyncio.Queue(maxsize=QUEUE_MAX_ITEMS)
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="session-writer"
        )
        self._consumer = asyncio.create_task(
            self._run(), name="session-consumer"
        )
        self._cleanup_task = asyncio.create_task(
            self._cleanup_loop(), name="session-cleanup"
        )
        if self.store.backup_enabled:
            self._backup_task = asyncio.create_task(
                self._backup_loop(), name="session-backup"
            )
        self._started = True
        self.log(f"[session] recording enabled dir={self.store.dir}")

    async def stop(self):
        if not self._started:
            return
        self._started = False
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            await asyncio.gather(self._cleanup_task, return_exceptions=True)
            self._cleanup_task = None
        if self._backup_task is not None:
            self._backup_task.cancel()
            await asyncio.gather(self._backup_task, return_exceptions=True)
            self._backup_task = None
        if self._queue is not None and self._consumer is not None:
            # 消费者异常退出时避免 shutdown 永久等待。
            try:
                await asyncio.wait_for(self._queue.put(None), timeout=1.0)
            except asyncio.TimeoutError:
                self._consumer.cancel()
            try:
                await asyncio.wait_for(
                    self._consumer, timeout=DRAIN_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                self._consumer.cancel()
                await asyncio.gather(self._consumer, return_exceptions=True)
                self.log(
                    f"[session] shutdown drain timeout; dropped_bytes="
                    f"{self._dropped_total}"
                )
        self._consumer = None
        self._queue = None
        if self._executor is not None:
            # cancel_futures 是 Python 3.9+ 参数；False 本来就是默认行为。
            self._executor.shutdown(wait=True)
            self._executor = None
        if self._title_client is not None:
            try:
                await self._title_client.aclose()
            except Exception:
                pass
            self._title_client = None
        with self._title_contexts_lock:
            self._title_contexts.clear()
        try:
            await to_thread(self.store.close)
        except Exception as exc:
            self.log(f"[session] store close failed: {exc}")
        self._loop = None

    # ------------------------------------------------------------------
    # 事件循环侧
    # ------------------------------------------------------------------
    def set_title_generator(self, callback):
        """注册异步标题生成回调，由宿主注入。"""
        self.title_generator = callback

    def begin(self, request, body, model, backend, username, context=None):
        if not self.enabled or not self._started:
            return NULL_RECORD
        try:
            return RequestRecord(
                self, request, body, model, backend, username, context=context
            )
        except Exception as exc:
            self.log(f"[session] begin failed: {exc}")
            return NULL_RECORD

    def feed(self, record, chunk):
        if not self._started or self._queue is None:
            return
        try:
            data = bytes(chunk)
        except (TypeError, ValueError):
            return
        if not data:
            return
        record.received_bytes += len(data)
        if record.saved_bytes + len(data) > self.cfg.max_capture_bytes:
            record.truncated = True
            record.dropped_bytes += len(data)
            self._dropped_total += len(data)
            return
        if self._queued_bytes + len(data) > self.cfg.queue_max_bytes:
            record.truncated = True
            record.dropped_bytes += len(data)
            self._dropped_total += len(data)
            return
        record.saved_bytes += len(data)
        self._queued_bytes += len(data)
        try:
            self._queue.put_nowait(("chunk", record, data))
        except asyncio.QueueFull:
            self._queued_bytes = max(
                0, self._queued_bytes - len(data)
            )
            record.saved_bytes = max(0, record.saved_bytes - len(data))
            record.truncated = True
            record.dropped_bytes += len(data)
            self._dropped_total += len(data)

    def finish(self, record, status=None):
        if not self._started or self._queue is None:
            return
        record.status = status
        # finish 必须入队，否则记录永远无法完成；必要时先丢弃最旧的块。
        for _ in range(QUEUE_MAX_ITEMS):
            try:
                self._queue.put_nowait(("finish", record))
                return
            except asyncio.QueueFull:
                try:
                    item = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item[0] == "chunk":
                    _, old_record, data = item
                    self._queued_bytes = max(
                        0, self._queued_bytes - len(data)
                    )
                    old_record.truncated = True
                    old_record.dropped_bytes += len(data)
                    self._dropped_total += len(data)
                else:
                    # 把其他 finish 放回，避免丢失。
                    try:
                        self._queue.put_nowait(item)
                    except asyncio.QueueFull:
                        pass
                    break
        record.truncated = True
        record.dropped_bytes += 1

    async def _run(self):
        loop = asyncio.get_running_loop()
        assert self._executor is not None
        while True:
            first = await self._queue.get()
            if first is None:
                return
            batch = [first]
            deadline = loop.time() + BATCH_WAIT_SECONDS
            stop = False
            while len(batch) < BATCH_MAX_ITEMS:
                timeout = deadline - loop.time()
                if timeout <= 0:
                    break
                try:
                    item = await asyncio.wait_for(
                        self._queue.get(), timeout
                    )
                except asyncio.TimeoutError:
                    break
                if item is None:
                    stop = True
                    break
                batch.append(item)
            batch_bytes = sum(
                len(item[2]) for item in batch if item[0] == "chunk"
            )
            try:
                await loop.run_in_executor(
                    self._executor, self._process_batch, batch
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 消费者不能因为单批写盘失败而退出。
                self.log(f"[session] writer batch failed: {exc}")
            finally:
                self._queued_bytes = max(
                    0, self._queued_bytes - batch_bytes
                )
            if stop:
                return

    async def _cleanup_loop(self):
        await asyncio.sleep(CLEANUP_FIRST_DELAY_SECONDS)
        loop = asyncio.get_running_loop()
        while True:
            try:
                executor = self._executor
                if executor is None:
                    return
                result = await loop.run_in_executor(
                    executor, self.store.cleanup
                )
                if result["removed_sessions"]:
                    self.log(
                        f"[session] cleanup removed_sessions="
                        f"{result['removed_sessions']} "
                        f"removed_bytes={result['removed_bytes']}"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"[session] cleanup failed: {exc}")
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)

    async def _backup_loop(self):
        if not self.store.backup_enabled:
            return
        interval = max(10, int(getattr(
            self.cfg, "backup_interval_seconds", 300
        )))
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(interval)
            executor = self._executor
            if executor is None:
                return
            try:
                written = await loop.run_in_executor(
                    executor, self.store.backup
                )
                if written:
                    self.log(
                        f"[session] backup -> {self.store.backup_path}"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(f"[session] backup failed: {exc}")

    # ------------------------------------------------------------------
    # 后台线程
    # ------------------------------------------------------------------
    def _title_config(self):
        return getattr(self.cfg, "title", None)

    def _title_enabled(self):
        title = self._title_config()
        if title is not None:
            return bool(title.enabled)
        return bool(getattr(self.cfg, "title_enabled", True))

    def _title_timeout(self):
        title = self._title_config()
        if title is not None:
            return float(title.timeout_seconds)
        return float(getattr(self.cfg, "title_timeout_seconds", 30))

    def _title_mode(self):
        title = self._title_config()
        if title is not None:
            return getattr(title, "mode", "auto")
        return "auto"

    def _remember_title_context(self, session_id, context):
        # fixed 模式使用配置里的模型/端点/key，不需要在内存里保留请求凭据。
        if (
            context is None
            or not self._title_enabled()
            or self._title_mode() != "auto"
        ):
            return
        limit = max(1, int(getattr(self.cfg, "title_context_limit", 1024)))
        with self._title_contexts_lock:
            self._title_contexts[session_id] = context
            self._title_contexts.move_to_end(session_id)
            while len(self._title_contexts) > limit:
                self._title_contexts.popitem(last=False)

    def _title_context(self, session_id):
        with self._title_contexts_lock:
            return self._title_contexts.get(session_id)

    def _forget_title_context(self, session_id):
        with self._title_contexts_lock:
            self._title_contexts.pop(session_id, None)

    def _maybe_schedule_title(self, session_id, analysis):
        loop = self._loop
        if loop is None:
            return
        if self.title_generator is None and self._title_client is None:
            return
        with self._title_lock:
            if session_id in self._title_pending:
                return
            self._title_pending.add(session_id)
        try:
            if not self.store.title_needs_generation(session_id):
                with self._title_lock:
                    self._title_pending.discard(session_id)
                return
            backend_name = analysis.get("backend")
            # 注入的回调需要后端名；内置实现只依赖请求上下文。
            if self.title_generator is not None and not backend_name:
                with self._title_lock:
                    self._title_pending.discard(session_id)
                return
            asyncio.run_coroutine_threadsafe(
                self._generate_title(
                    session_id, backend_name, analysis.get("model")
                ),
                loop,
            )
        except Exception as exc:
            self.log(f"[session] title scheduling failed: {exc}")
            with self._title_lock:
                self._title_pending.discard(session_id)

    async def _generate_title(self, session_id, backend_name, model):
        if not self._started:
            return
        try:
            title = None
            title_cfg = self._title_config()
            if self.title_generator is not None:
                title = await self.title_generator(
                    session_id, backend_name, model
                )
            elif (
                self._title_mode() == "fixed"
                and title_cfg is not None
                and self._title_client is not None
            ):
                title = await generate_fixed_title(
                    self._title_client,
                    title_cfg,
                    session_id,
                    self.store,
                )
            elif self._title_client is not None:
                context = self._title_context(session_id)
                if context is None:
                    return
                title = await generate_title(
                    self._title_client,
                    context,
                    session_id,
                    model,
                    self.store,
                    timeout=self._title_timeout(),
                )
            if title and self._started:
                updated = await to_thread(
                    self.store.set_session_title, session_id, title
                )
                if updated:
                    # 标题已生成，及时释放内存里保存的 API key。
                    self._forget_title_context(session_id)
                    self.log(
                        f"[session] title generated session={session_id} "
                        f"title={title!r}"
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log(
                f"[session] title generation failed session={session_id}: "
                f"{exc}"
            )
        finally:
            with self._title_lock:
                self._title_pending.discard(session_id)

    def _process_batch(self, batch):
        groups = OrderedDict()
        finishes = []
        for item in batch:
            if item[0] == "chunk":
                _, record, data = item
                entry = groups.get(record.request_id)
                if entry is None:
                    entry = (record, [])
                    groups[record.request_id] = entry
                entry[1].append(data)
            else:
                finishes.append(item[1])
        for record, chunks in groups.values():
            try:
                self._append_chunks(record, chunks)
            except Exception as exc:
                self.log(f"[session] append failed id={record.request_id}: {exc}")
        for record in finishes:
            try:
                self._finalize(record)
            except Exception as exc:
                self.log(f"[session] finalize failed id={record.request_id}: {exc}")
                self._close_file(record.request_id)
                try:
                    record.part_path.unlink()
                except OSError:
                    pass

    def _append_chunks(self, record, chunks):
        handle = self._files.get(record.request_id)
        if handle is None:
            record.part_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(record.part_path, "ab")
            self._files[record.request_id] = handle
            while len(self._files) > max(1, self.cfg.open_files):
                old_id, old_handle = self._files.popitem(last=False)
                try:
                    old_handle.flush()
                    old_handle.close()
                except OSError:
                    pass
        handle.write(b"".join(chunks))

    def _close_file(self, request_id):
        handle = self._files.pop(request_id, None)
        if handle is not None:
            try:
                handle.flush()
                handle.close()
            except OSError:
                pass

    def _finalize(self, record):
        self._close_file(record.request_id)
        raw = b""
        try:
            if record.saved_bytes and record.part_path.is_file():
                raw = record.part_path.read_bytes()
        except OSError as exc:
            record.error = record.error or f"read part failed: {exc}"
        try:
            analysis = build_analysis(self.cfg, record, raw)
            session_id, _ = self.store.write_request(analysis)
            self._remember_title_context(session_id, record.context)
            self._maybe_schedule_title(session_id, analysis)
        finally:
            try:
                record.part_path.unlink()
            except OSError:
                pass


# ----------------------------------------------------------------------
# 文档构造与解析
# ----------------------------------------------------------------------
def _coerce_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _content_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in (
                    "text",
                    "input_text",
                    "output_text",
                ) or isinstance(item.get("text"), str):
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
        return "".join(parts)
    if isinstance(value, dict):
        text = value.get("text")
        return text if isinstance(text, str) else ""
    return ""


def _messages_from_payload(payload, path):
    if not isinstance(payload, dict):
        return []
    messages = payload.get("messages")
    if isinstance(messages, list):
        return messages
    if path.startswith("/v1/responses") or "input" in payload:
        raw_input = payload.get("input")
        if isinstance(raw_input, str):
            return [{"role": "user", "content": raw_input}]
        if isinstance(raw_input, list):
            return raw_input
    return []


SYSTEM_BLOCK_TAGS = (
    "system-reminder",
    "permissions instructions",
    "INSTRUCTIONS",
    "skills_instructions",
    "environment_context",
    "user_instructions",
    "project_documentation",
)
_SYSTEM_BLOCK_RES = tuple(
    re.compile(
        rf"<{re.escape(tag)}>.*?</{re.escape(tag)}>",
        re.IGNORECASE | re.DOTALL,
    )
    for tag in SYSTEM_BLOCK_TAGS
)


# 通用成对 XML 标签：<tag>...</tag>，兼容 <permissions instructions>
# 这类带空格的客户端伪标签。
_ANY_XML_BLOCK_RE = re.compile(
    r"<([A-Za-z][A-Za-z0-9_.:-]*(?:\s+[A-Za-z][A-Za-z0-9_.:-]*)*)"
    r"(?:\s+[^<>]*)?>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_ANY_TAG_RE = re.compile(r"<[^<>]*>", re.DOTALL)


def _normalize_user_text(text):
    cleaned = re.sub(
        r"^\s*#\s*AGENTS\.md instructions\s*",
        "",
        text or "",
        flags=re.IGNORECASE,
    )
    marker = "User prompt:"
    index = cleaned.rfind(marker)
    if index != -1:
        cleaned = cleaned[index + len(marker):]
    return cleaned.strip()


def _strip_xml_blocks(text):
    """删除所有 XML 标签包裹的内容，并移除残留标签。"""
    cleaned = text or ""
    for pattern in _SYSTEM_BLOCK_RES:
        cleaned = pattern.sub("", cleaned)
    cleaned = _ANY_XML_BLOCK_RE.sub("", cleaned)
    cleaned = _ANY_TAG_RE.sub("", cleaned)
    return _normalize_user_text(cleaned)


def _strip_tags_keep_content(text):
    """只删除标签本身，保留标签内部文本。"""
    return _normalize_user_text(_ANY_TAG_RE.sub("", text or ""))


def _clean_user_text(text, fallback=False):
    cleaned = _strip_xml_blocks(text)
    if cleaned:
        return cleaned
    if fallback:
        return _strip_tags_keep_content(text)
    return ""


_CODEX_GOAL_RE = re.compile(
    r'User set the goal:\s*["“](.*?)["”]', re.DOTALL
)
_INTERNAL_USER_PREFIXES = (
    "# AGENTS.md instructions",
    "# AGENTS.md",
    "<codex_internal_context",
)


def _extract_codex_goal(text):
    match = _CODEX_GOAL_RE.search(text or "")
    if not match:
        return ""
    return " ".join(match.group(1).split())


def _is_internal_user_text(text):
    value = (text or "").lstrip()
    lower = value.lower()
    if "# agents.md" in lower or "<codex_internal_context" in lower:
        return True
    for prefix in _INTERNAL_USER_PREFIXES:
        if lower.startswith(prefix.lower()):
            return True
    return False


def _user_prompt_candidates(messages, reverse=False):
    """返回 (普通用户文本, codex 目标)，过滤客户端注入的指令块。"""
    items = reversed(messages or []) if reverse else (messages or [])
    goals = []
    candidates = []
    for message in items:
        if not isinstance(message, dict):
            continue
        if message.get("role") != "user":
            continue
        if _is_tool_result_message(message):
            continue
        text = _message_text(message)
        if not text:
            continue
        goal = _extract_codex_goal(text)
        if goal:
            goals.append(goal)
        if _is_internal_user_text(text):
            continue
        candidates.append(text)
    return candidates, goals


def _message_text(message):
    """兼容规范化消息（text 字段）与原始协议消息（content 字段）。"""
    if not isinstance(message, dict):
        return ""
    text = message.get("text")
    if isinstance(text, str):
        return text
    return _content_text(message.get("content"))


def _is_tool_result_message(message):
    if not isinstance(message, dict):
        return False
    if message.get("tool_results") and not message.get("text"):
        return True
    if message.get("role") == "tool":
        return True
    if message.get("type") in ("function_call_output", "tool_result"):
        return True
    content = message.get("content")
    if isinstance(content, list) and content:
        types = {
            item.get("type")
            for item in content
            if isinstance(item, dict) and item.get("type")
        }
        if types and types <= {"tool_result"}:
            return True
    return False


def _default_title(text, limit=15):
    cleaned = re.sub(r"^[#>*\-\s]+", "", text or "")
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit].rstrip("。！？.!?，,；;：:")


def extract_first_user_prompt(messages):
    """取第一段真正的用户输入，默认标题取前 15 个字。"""
    candidates, goals = _user_prompt_candidates(messages)
    ordered = candidates + goals
    for text in ordered:
        title = _default_title(_clean_user_text(text))
        if title:
            return title
    for text in candidates:
        title = _default_title(_clean_user_text(text, fallback=True))
        if title:
            return title
    return ""


def _first_user_text(messages):
    candidates, goals = _user_prompt_candidates(messages)
    for text in candidates + goals:
        if text:
            return text
    return ""


def _fingerprint(user, first_user_text, path=None):
    if not first_user_text:
        return None
    joined = (
        f"{user or ''}\0{_path_family(path)}\0{first_user_text}"
    )
    return sha256(joined.encode("utf-8", errors="replace")).hexdigest()


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _normalize_usage(value):
    if not isinstance(value, dict):
        return {}
    prompt = value.get("prompt_tokens", value.get("input_tokens"))
    completion = value.get(
        "completion_tokens", value.get("output_tokens")
    )
    result = {}
    prompt = _int_or_none(prompt)
    completion = _int_or_none(completion)
    if prompt is not None:
        result["prompt_tokens"] = prompt
    if completion is not None:
        result["completion_tokens"] = completion
    cache_read = _int_or_none(
        value.get(
            "cache_read_input_tokens",
            (value.get("prompt_tokens_details") or {}).get("cached_tokens")
            if isinstance(value.get("prompt_tokens_details"), dict)
            else None,
        )
    )
    cache_creation = _int_or_none(value.get("cache_creation_input_tokens"))
    if cache_read is not None:
        result["cache_read_tokens"] = cache_read
    if cache_creation is not None:
        result["cache_creation_tokens"] = cache_creation
    return result


def _sse_events(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event = None
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            yield event, "\n".join(data_lines)


def _accumulate_openai_delta(delta, content, reasoning, tools):
    if not isinstance(delta, dict):
        return
    text = _coerce_text(delta.get("content"))
    if text:
        content.append(text)
    reason = _coerce_text(
        delta.get("reasoning_content") or delta.get("reasoning")
    )
    if reason:
        reasoning.append(reason)
    for item in delta.get("tool_calls") or []:
        if not isinstance(item, dict):
            continue
        index = item.get("index", 0)
        entry = tools.setdefault(
            index,
            {
                "id": None,
                "type": "function",
                "function": {"name": "", "arguments": ""},
            },
        )
        if item.get("id"):
            entry["id"] = item["id"]
        function = item.get("function") or {}
        if isinstance(function, dict):
            if function.get("name"):
                entry["function"]["name"] += function["name"]
            if function.get("arguments"):
                entry["function"]["arguments"] += function["arguments"]


def _parse_openai_sse(events):
    content, reasoning, tools = [], [], {}
    refusal_parts = []
    finish_reason = None
    usage = {}
    raw_usage = {}
    meta = {}
    saw_event = False
    for _, data in events:
        if data.strip() == "[DONE]":
            saw_event = True
            continue
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if not isinstance(payload, dict):
            continue
        saw_event = True
        for key in ("id", "created", "model", "system_fingerprint"):
            if meta.get(key) is None and payload.get(key) is not None:
                meta[key] = payload[key]
        if payload.get("usage"):
            usage = _normalize_usage(payload["usage"]) or usage
            raw_usage = payload["usage"]
        choices = payload.get("choices")
        if not isinstance(choices, list):
            continue
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or choice.get("message")
            if isinstance(delta, dict):
                refusal = delta.get("refusal")
                if isinstance(refusal, str):
                    refusal_parts.append(refusal)
            _accumulate_openai_delta(
                delta,
                content,
                reasoning,
                tools,
            )
    rebuilt = None
    if saw_event:
        message = {"role": "assistant", "content": "".join(content)}
        reasoning_text = "".join(reasoning)
        if reasoning_text:
            message["reasoning_content"] = reasoning_text
        tool_calls = [tools[key] for key in sorted(tools)]
        if tool_calls:
            message["tool_calls"] = tool_calls
        if refusal_parts:
            message["refusal"] = "".join(refusal_parts)
        rebuilt = {
            "id": meta.get("id"),
            "object": "chat.completion",
            "created": meta.get("created"),
            "model": meta.get("model"),
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ],
            "usage": raw_usage or usage,
        }
        if meta.get("system_fingerprint"):
            rebuilt["system_fingerprint"] = meta["system_fingerprint"]
    return {
        "usage": usage,
        "finish_reason": finish_reason,
        "raw": rebuilt,
    }


def _parse_anthropic_sse(events):
    content, reasoning = [], []
    tools = {}
    blocks = {}
    finish_reason = None
    usage = {}
    raw_usage = {}
    meta = {}
    saw_event = False
    for _, data in events:
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if not isinstance(payload, dict):
            continue
        saw_event = True
        event_type = payload.get("type")
        if event_type == "message_start":
            message = payload.get("message") or {}
            for key in ("id", "model"):
                if meta.get(key) is None and message.get(key) is not None:
                    meta[key] = message[key]
            if isinstance(message.get("usage"), dict):
                raw_usage.update(message["usage"])
                usage.update(_normalize_usage(message["usage"]))
        elif event_type == "content_block_start":
            index = payload.get("index", 0)
            block = payload.get("content_block") or {}
            block_type = block.get("type")
            entry = {
                "type": block_type,
                "text": block.get("text") or "",
                "thinking": block.get("thinking") or "",
                "signature": block.get("signature") or "",
                "data": block.get("data"),
                "id": block.get("id"),
                "name": block.get("name") or "",
                "arguments": "",
            }
            blocks[index] = entry
            if block_type == "text":
                content.append(entry["text"])
            elif block_type == "thinking":
                reasoning.append(entry["thinking"])
            elif block_type == "tool_use":
                tools[index] = {
                    "id": block.get("id"),
                    "type": "function",
                    "function": {
                        "name": block.get("name") or "",
                        "arguments": "",
                    },
                }
        elif event_type == "content_block_delta":
            index = payload.get("index", 0)
            delta = payload.get("delta") or {}
            delta_type = delta.get("type")
            entry = blocks.get(index)
            if delta_type == "text_delta":
                text = delta.get("text") or ""
                content.append(text)
                if entry is not None:
                    entry["text"] += text
            elif delta_type == "thinking_delta":
                think = delta.get("thinking") or ""
                reasoning.append(think)
                if entry is not None:
                    entry["thinking"] += think
            elif delta_type == "signature_delta":
                if entry is not None:
                    entry["signature"] += delta.get("signature") or ""
            elif delta_type == "input_json_delta":
                partial = delta.get("partial_json") or ""
                tool = tools.setdefault(
                    index,
                    {
                        "id": None,
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                tool["function"]["arguments"] += partial
                if entry is not None:
                    entry["arguments"] += partial
        elif event_type == "message_delta":
            delta = payload.get("delta") or {}
            if delta.get("stop_reason"):
                finish_reason = delta["stop_reason"]
            if isinstance(payload.get("usage"), dict):
                raw_usage.update(payload["usage"])
                usage.update(_normalize_usage(payload["usage"]))
        elif event_type == "error":
            finish_reason = finish_reason or "error"
    rebuilt = None
    if saw_event:
        json_blocks = []
        for index in sorted(blocks):
            entry = blocks[index]
            if entry["type"] == "text":
                json_blocks.append(
                    {"type": "text", "text": entry["text"]}
                )
            elif entry["type"] == "thinking":
                block = {
                    "type": "thinking",
                    "thinking": entry["thinking"],
                }
                if entry.get("signature"):
                    block["signature"] = entry["signature"]
                json_blocks.append(block)
            elif entry["type"] == "redacted_thinking":
                json_blocks.append(
                    {
                        "type": "redacted_thinking",
                        "data": entry.get("data"),
                    }
                )
            elif entry["type"] == "tool_use":
                try:
                    arguments = json.loads(entry["arguments"])
                except (ValueError, UnicodeError, RecursionError):
                    arguments = {}
                json_blocks.append(
                    {
                        "type": "tool_use",
                        "id": entry["id"],
                        "name": entry["name"],
                        "input": (
                            arguments
                            if isinstance(arguments, dict)
                            else {}
                        ),
                    }
                )
        if not json_blocks:
            reasoning_text = "".join(reasoning)
            content_text = "".join(content)
            if reasoning_text:
                json_blocks.append(
                    {"type": "thinking", "thinking": reasoning_text}
                )
            if content_text:
                json_blocks.append(
                    {"type": "text", "text": content_text}
                )
        rebuilt = {
            "id": meta.get("id"),
            "type": "message",
            "role": "assistant",
            "model": meta.get("model"),
            "content": json_blocks,
            "stop_reason": finish_reason,
            "stop_sequence": None,
            "usage": raw_usage or usage,
        }
    return {
        "usage": usage,
        "finish_reason": finish_reason,
        "raw": rebuilt,
    }


def _parse_responses_sse(events):
    content, reasoning = [], []
    tools = {}
    finish_reason = None
    usage = {}
    raw_usage = {}
    meta = {}
    final_response = None
    done_items = {}
    saw_event = False
    for _, data in events:
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if not isinstance(payload, dict):
            continue
        saw_event = True
        event_type = payload.get("type")
        if event_type in (
            "response.created",
            "response.in_progress",
            "response.completed",
        ):
            response = payload.get("response") or {}
            for key in ("id", "model", "created_at"):
                if meta.get(key) is None and response.get(key) is not None:
                    meta[key] = response[key]
        if event_type == "response.output_text.delta":
            content.append(payload.get("delta") or "")
        elif event_type in (
            "response.reasoning_summary_text.delta",
            "response.reasoning_text.delta",
        ):
            reasoning.append(payload.get("delta") or "")
        elif event_type == "response.output_item.added":
            item = payload.get("item") or {}
            if item.get("type") == "function_call":
                key = item.get("id") or item.get("call_id")
                tools[key] = {
                    "id": item.get("call_id") or item.get("id"),
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "",
                        "arguments": item.get("arguments") or "",
                    },
                }
        elif event_type == "response.output_item.done":
            item = payload.get("item")
            if isinstance(item, dict):
                key = item.get("id") or item.get("call_id") or len(done_items)
                done_items[key] = item
        elif event_type == "response.function_call_arguments.delta":
            key = payload.get("item_id") or payload.get("call_id")
            entry = tools.get(key)
            if entry is not None:
                entry["function"]["arguments"] += (
                    payload.get("delta") or ""
                )
        elif event_type == "response.function_call_arguments.done":
            key = payload.get("item_id") or payload.get("call_id")
            entry = tools.get(key)
            if entry is not None and payload.get("arguments"):
                entry["function"]["arguments"] = payload["arguments"]
        elif event_type == "response.completed":
            response = payload.get("response") or {}
            final_response = response
            raw_usage = response.get("usage") or raw_usage
            usage = _normalize_usage(response.get("usage")) or usage
            finish_reason = finish_reason or "stop"
        elif event_type == "response.incomplete":
            response = payload.get("response") or {}
            final_response = response
            raw_usage = response.get("usage") or raw_usage
            usage = _normalize_usage(response.get("usage")) or usage
            details = response.get("incomplete_details") or {}
            finish_reason = (
                finish_reason or details.get("reason") or "incomplete"
            )
        elif event_type == "response.failed":
            response = payload.get("response") or {}
            final_response = response
            raw_usage = response.get("usage") or raw_usage
            usage = _normalize_usage(response.get("usage")) or usage
            finish_reason = finish_reason or "error"
        elif event_type == "response.cancelled":
            finish_reason = finish_reason or "cancelled"
        elif event_type == "error":
            finish_reason = finish_reason or "error"
    rebuilt = None
    if final_response is not None and isinstance(
        final_response.get("output"), list
    ):
        rebuilt = final_response
    elif done_items:
        rebuilt = {
            "id": meta.get("id"),
            "object": "response",
            "status": (
                "completed" if finish_reason == "stop" else "incomplete"
            ),
            "model": meta.get("model"),
            "output": list(done_items.values()),
            "usage": raw_usage or usage,
        }
    elif saw_event:
        output = []
        reasoning_text = "".join(reasoning)
        content_text = "".join(content)
        if reasoning_text:
            output.append(
                {
                    "type": "reasoning",
                    "summary": [
                        {
                            "type": "summary_text",
                            "text": reasoning_text,
                        }
                    ],
                }
            )
        if content_text:
            output.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": content_text,
                        }
                    ],
                }
            )
        for entry in tools.values():
            output.append(
                {
                    "type": "function_call",
                    "id": entry["id"],
                    "call_id": entry["id"],
                    "name": entry["function"]["name"],
                    "arguments": entry["function"]["arguments"],
                }
            )
        rebuilt = {
            "id": meta.get("id"),
            "object": "response",
            "status": (
                "completed" if finish_reason == "stop" else "incomplete"
            ),
            "model": meta.get("model"),
            "output": output,
            "usage": raw_usage or usage,
        }
    return {
        "usage": usage,
        "finish_reason": finish_reason,
        "raw": rebuilt,
    }


def _openai_meta(payload):
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return {}
    choice = choices[0] if isinstance(choices[0], dict) else {}
    return {
        "usage": _normalize_usage(payload.get("usage")),
        "finish_reason": choice.get("finish_reason"),
    }


def _anthropic_meta(payload):
    if not isinstance(payload.get("content"), list):
        return {}
    return {
        "usage": _normalize_usage(payload.get("usage")),
        "finish_reason": payload.get("stop_reason"),
    }


def _responses_meta(payload):
    if not isinstance(payload.get("output"), list):
        return {}
    status = payload.get("status")
    if status == "incomplete":
        details = payload.get("incomplete_details") or {}
        finish_reason = details.get("reason") or "incomplete"
    elif status == "failed":
        finish_reason = "error"
    elif status == "cancelled":
        finish_reason = "cancelled"
    else:
        finish_reason = "stop"
    return {
        "usage": _normalize_usage(payload.get("usage")),
        "finish_reason": finish_reason,
    }


def parse_response(path, content_type, raw_text):
    """解析响应文本，并重建完整响应 JSON。

    流式响应把 SSE 片段拼接成与上游同构的完整 JSON；非流式响应直接
    使用原始 JSON。这里只保留 usage / finish_reason 等元数据，助手内容
    不做提取，由前端从完整响应中读取。解析失败时 ``raw`` 为 None，
    由调用方决定是否回退保存原始文本。
    """
    content_type = (content_type or "").lower()
    stripped = raw_text.lstrip()
    is_sse = "text/event-stream" in content_type or stripped.startswith(
        ("data:", "event:")
    )
    if is_sse:
        events = list(_sse_events(raw_text))
        if path.startswith("/v1/messages"):
            parsed = _parse_anthropic_sse(events)
        elif path.startswith("/v1/responses"):
            parsed = _parse_responses_sse(events)
        else:
            parsed = _parse_openai_sse(events)
        parsed["stream"] = True
        return parsed

    try:
        payload = json.loads(raw_text)
    except (ValueError, UnicodeError, RecursionError):
        payload = None
    meta = {}
    if isinstance(payload, dict):
        if path.startswith("/v1/messages"):
            meta = _anthropic_meta(payload)
        elif path.startswith("/v1/responses"):
            meta = _responses_meta(payload)
        else:
            meta = _openai_meta(payload)
    return {
        "usage": meta.get("usage") or {},
        "finish_reason": meta.get("finish_reason"),
        "raw": payload if isinstance(payload, dict) else None,
        "stream": False,
    }


_IMAGE_DATA_URI_RE = re.compile(
    r"^data:(image/[A-Za-z0-9.+-]+);base64,", re.IGNORECASE
)


def _human_bytes(size):
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.1f} KB"
    if size < 1024 ** 3:
        return f"{size / 1024 ** 2:.1f} MB"
    return f"{size / 1024 ** 3:.1f} GB"


def _base64_decoded_size(data):
    return len(data.rstrip("=")) * 3 // 4


def _image_placeholder(media_type, data):
    return (
        f"[image omitted: {media_type}, "
        f"{_human_bytes(_base64_decoded_size(data))}]"
    )


def _strip_image_data(value):
    """把请求体里的 base64 图片替换为占位符，返回 (新值, 替换数量)。

    支持 OpenAI 的 data:image data URI（image_url/input_image）以及
    Anthropic 的 image.source.data 结构。未修改的子树直接复用原对象，
    避免大请求体产生额外复制。
    """
    if isinstance(value, str):
        match = _IMAGE_DATA_URI_RE.match(value)
        if not match:
            return value, 0
        media_type = match.group(1).lower()
        return _image_placeholder(media_type, value[match.end():]), 1
    if isinstance(value, list):
        total = 0
        changed = False
        items = []
        for item in value:
            new_item, count = _strip_image_data(item)
            total += count
            changed = changed or new_item is not item
            items.append(new_item)
        return (items if changed else value), total
    if isinstance(value, dict):
        media_type = value.get("media_type")
        if (
            value.get("type") == "base64"
            and isinstance(media_type, str)
            and media_type.lower().startswith("image/")
            and isinstance(value.get("data"), str)
        ):
            new_value = dict(value)
            new_value["data"] = _image_placeholder(
                media_type.lower(), value["data"]
            )
            return new_value, 1
        total = 0
        changed = False
        items = {}
        for key, item in value.items():
            new_item, count = _strip_image_data(item)
            total += count
            changed = changed or new_item is not item
            items[key] = new_item
        return (items if changed else value), total
    return value, 0


def _request_document(cfg, record):
    payload = None
    body = record.body or b""
    if body:
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            payload = None

    images_stripped = 0
    if payload is not None:
        payload, images_stripped = _strip_image_data(payload)

    # 存储序列包含 Anthropic/Responses 的顶层 system/instructions；
    # 归并序列沿用旧的 messages/input 口径。两者都提取为规范消息，
    # 只保留 role/text/thinking/tool_calls/tool_results。
    protocol = _protocol_from_path(record.path)
    merge_messages = [
        _normalize_message(protocol, message)
        for message in _messages_from_payload(payload, record.path)
    ]
    messages = [
        _normalize_message(protocol, message)
        for message in _message_sequence(payload, record.path)
    ]
    message_bytes = 0
    input_chars = 0
    for message in messages:
        try:
            text = json.dumps(
                message, ensure_ascii=False, separators=(",", ":")
            )
        except (TypeError, ValueError):
            continue
        message_bytes += len(text.encode("utf-8"))
        input_chars += len(text)
    # 阈值按剥离图片后的消息内容判断，避免图片 base64 误触发整轮丢弃。
    request_oversize = bool(
        cfg.max_request_bytes and message_bytes > cfg.max_request_bytes
    )

    title_text = extract_first_user_prompt(merge_messages)
    # 标题会清洗 XML 标签，但会话合并指纹必须保留原始用户内容。
    merge_text = _first_user_text(merge_messages)
    # 匿名请求用客户端 IP 参与指纹，避免不同来源的首条消息相同而串会话。
    identity = record.user or record.client_ip or ""
    return {
        "payload": payload,
        "images_stripped": images_stripped,
        "request_oversize": request_oversize,
        "merge_messages": merge_messages,
        "messages": messages,
        "message_bytes": message_bytes,
        "input_chars": input_chars,
        "title": title_text,
        "fingerprint": _fingerprint(
            identity, merge_text, record.path
        ),
        "session_hint": _body_session_hint(payload),
    }


def _message_sequence(payload, path):
    """构造落库的完整消息序列，保留协议顺序与顶层 system/instructions。"""
    if not isinstance(payload, dict):
        return []
    if path.startswith("/v1/messages"):
        sequence = []
        system = payload.get("system")
        if system not in (None, "", []):
            sequence.append({"role": "system", "content": system})
        messages = payload.get("messages")
        if isinstance(messages, list):
            sequence.extend(messages)
        return sequence
    if path.startswith("/v1/responses"):
        sequence = []
        instructions = payload.get("instructions")
        if instructions not in (None, "", []):
            sequence.append({"role": "system", "content": instructions})
        raw_input = payload.get("input")
        if isinstance(raw_input, str):
            sequence.append({"role": "user", "content": raw_input})
        elif isinstance(raw_input, list):
            sequence.extend(raw_input)
        return sequence
    messages = payload.get("messages")
    if isinstance(messages, list):
        return list(messages)
    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        return [{"role": "user", "content": raw_input}]
    if isinstance(raw_input, list):
        return list(raw_input)
    return []


def _maybe_decompress(data, encoding):
    """按 Content-Encoding 解码采集副本；转发字节不受影响。"""
    encoding = (encoding or "").strip().lower()
    if not encoding or encoding == "identity":
        return data
    try:
        for part in reversed([item.strip() for item in encoding.split(",")]):
            if part == "gzip":
                data = gzip.decompress(data)
            elif part in ("deflate", "zlib"):
                try:
                    data = zlib.decompress(data)
                except zlib.error:
                    data = zlib.decompress(data, -zlib.MAX_WBITS)
            else:
                return data
    except (OSError, EOFError, zlib.error):
        return data
    return data


def _response_completed(raw_text, parsed):
    """判断流式响应是否已经收到正常结束事件。"""
    finish_reason = (parsed or {}).get("finish_reason")
    if finish_reason:
        return finish_reason not in ("error", "failed")
    text = raw_text or ""
    return (
        "response.completed" in text
        or "message_stop" in text
        or "[DONE]" in text
    )


def _estimate_tokens(chars):
    if not chars or chars <= 0:
        return 0
    return max(1, (int(chars) + 2) // 3)


def _replies_chars(replies):
    total = 0
    for reply in replies:
        try:
            total += len(
                json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
            )
        except (TypeError, ValueError):
            continue
    return total


def _extract_replies(path, parsed, raw_text):
    """从重建后的响应 JSON 中提取完整的 assistant 消息。

    只丢弃 SSE 包装和响应元数据，消息内容原样保留（图片按统一规则
    替换为占位符）。解析失败时把原始文本作为一条错误消息保存。
    """
    raw = parsed.get("raw")
    replies = []
    if isinstance(raw, dict):
        if path.startswith("/v1/messages"):
            content = raw.get("content")
            if isinstance(content, list):
                replies = [{"role": "assistant", "content": content}]
        elif path.startswith("/v1/responses"):
            output = raw.get("output")
            if isinstance(output, list):
                replies = [
                    item for item in output if isinstance(item, dict)
                ]
        else:
            choices = raw.get("choices")
            if isinstance(choices, list) and choices:
                first = choices[0] if isinstance(choices[0], dict) else {}
                message = first.get("message")
                if isinstance(message, dict):
                    message = dict(message)
                    message.setdefault("role", "assistant")
                    replies = [message]
    elif raw_text:
        replies = [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": raw_text}],
                "error": True,
            }
        ]
    return [_strip_image_data(reply)[0] for reply in replies]


def build_analysis(cfg, record, raw_bytes):
    raw_bytes = _maybe_decompress(raw_bytes, record.response_encoding)
    request_info = _request_document(cfg, record)
    response_oversize = bool(
        (cfg.max_response_bytes and len(raw_bytes) > cfg.max_response_bytes)
        or record.truncated
        or record.dropped_bytes
    )
    if response_oversize:
        raw_text = raw_bytes[: max(0, cfg.max_response_bytes)].decode(
            "utf-8", errors="replace"
        )
    else:
        raw_text = raw_bytes.decode("utf-8", errors="replace")
    request_content_type = record.headers.get("content-type", "")
    response_content_type = (
        record.response_content_type or request_content_type
    )
    parsed = parse_response(record.path, response_content_type, raw_text)
    aborted = bool(
        record.aborted
        and not _response_completed(raw_text, parsed)
    )
    usage = parsed.get("usage") or {}
    protocol = _protocol_from_path(record.path)
    finish_reason = parsed.get("finish_reason")
    if not finish_reason:
        if record.error:
            finish_reason = "error"
        elif aborted:
            finish_reason = "aborted"
        else:
            finish_reason = "unknown"
    messages = request_info["messages"]
    merge_messages = request_info["merge_messages"]
    messages_hash = _messages_hash(merge_messages)
    replies = (
        []
        if response_oversize
        else [
            _normalize_message(protocol, reply)
            for reply in _extract_replies(
                record.path, parsed, raw_text
            )
        ]
    )

    prompt_tokens = _int_or_none(usage.get("prompt_tokens"))
    completion_tokens = _int_or_none(usage.get("completion_tokens"))
    usage_source = "upstream"
    if prompt_tokens is None:
        prompt_tokens = _estimate_tokens(request_info["input_chars"])
        usage_source = "estimated"
    if completion_tokens is None:
        completion_tokens = _estimate_tokens(_replies_chars(replies))
        usage_source = "estimated"
    if not prompt_tokens and not completion_tokens and not messages and not replies:
        usage_source = "missing"

    request_oversize = bool(request_info["request_oversize"])
    return {
        "request_id": record.request_id,
        "ts": record.start_ts,
        "user": record.user,
        "model": record.model,
        "backend": record.backend,
        "method": record.method,
        "path": record.path,
        "query": record.query,
        "client_ip": record.client_ip,
        "status": record.status,
        "finish_reason": finish_reason,
        "duration_ms": int((time.monotonic() - record.start_mono) * 1000),
        "protocol": _protocol_from_path(record.path),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_read_tokens": usage.get("cache_read_tokens"),
        "cache_creation_tokens": usage.get("cache_creation_tokens"),
        "usage_source": usage_source,
        "request_bytes": len(record.body or b""),
        "response_bytes": len(raw_bytes),
        "stream": bool(parsed.get("stream")),
        "aborted": aborted,
        "error": record.error,
        "request_oversize": request_oversize,
        "response_oversize": response_oversize,
        "oversize": request_oversize or response_oversize,
        "messages": messages,
        "merge_messages": merge_messages,
        "message_bytes": 0 if request_oversize else request_info["message_bytes"],
        "replies": replies,
        "title": request_info["title"],
        "fingerprint": request_info["fingerprint"],
        "messages_hash": messages_hash,
        "messages_count": len(merge_messages),
        "user_turns": _user_turn_count(merge_messages),
        "session_hint": (
            request_info.get("session_hint") or record.session_hint
        ),
    }

