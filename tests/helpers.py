import time
import json

import api_log
from api_log import capture as session_log
from api_log.config import SessionConfig
from datetime import datetime
from api_log.store import _messages_hash


def make_cfg(tmpdir, **overrides):
    values = dict(
        enabled=True,
        directory=str(tmpdir / "sessions"),
        runtime_dir=str(tmpdir / "runtime"),
        access_key="",
        max_request_bytes=1024 * 1024,
        max_response_bytes=1024 * 1024,
        queue_max_bytes=16 * 1024 * 1024,
        session_window_seconds=6 * 3600,
        retention_days=14,
        max_total_bytes=100 * 1024**3,
        auth_ttl_seconds=3600,
        open_files=64,
        backup_interval_seconds=300,
    )
    values.update(overrides)
    return SessionConfig(**values)


def make_doc_and_analysis(
    request_id="r_test",
    ts=None,
    user="alice",
    model="test-model",
    backend="fake",
    status=200,
    prompt_tokens=10,
    completion_tokens=20,
    messages=None,
    messages_hash=None,
    fingerprint=None,
    session_hint=None,
    title="hello",
    body=None,
    response_body=b"data: [DONE]\n\n",
):
    ts = time.time() if ts is None else ts
    if messages is None and isinstance(body, dict):
        raw_messages = body.get("messages")
        if isinstance(raw_messages, list):
            messages = raw_messages
        elif isinstance(body.get("input"), list):
            messages = body.get("input")
    if messages is None:
        messages = [{"role": "user", "content": "hi"}]
    if body is None:
        body = {"messages": messages}
    if messages_hash is None:
        messages_hash = _messages_hash(messages)
    doc = {
        "request_id": request_id,
        "session_id": None,
        "ts": "2026-01-01T00:00:00.000+08:00",
        "duration_ms": 12,
        "method": "POST",
        "path": "/v1/chat/completions",
        "query": "",
        "user": user,
        "model": model,
        "backend": backend,
        "client_ip": "127.0.0.1",
        "status": status,
        "stream": True,
        "aborted": False,
        "truncated": False,
        "dropped_bytes": 0,
        "request": {
            "content_type": "application/json",
            "headers": {},
            "body": body,
        },
        "response": {
            "content_type": "text/event-stream",
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            },
            "finish_reason": "stop",
            "raw": {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "ok",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                },
            },
            "text": None,
        },
        "error": None,
    }
    analysis = {
        "request_id": request_id,
        "ts": ts,
        "user": user,
        "model": model,
        "backend": backend,
        "method": "POST",
        "path": "/v1/chat/completions",
        "query": "",
        "client_ip": "127.0.0.1",
        "status": status,
        "duration_ms": 12,
        "finish_reason": "stop",
        "protocol": "chat",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_read_tokens": None,
        "cache_creation_tokens": None,
        "usage_source": "upstream",
        "request_bytes": 100,
        "response_bytes": len(response_body),
        "request_oversize": False,
        "response_oversize": False,
        "oversize": False,
        "truncated": False,
        "aborted": False,
        "stream": True,
        "error": None,
        "title": title,
        "fingerprint": fingerprint,
        "messages_hash": messages_hash,
        "messages_count": len(messages),
        "merge_messages": messages,
        "messages": messages,
        "message_bytes": sum(
            len(
                json.dumps(
                    item, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            )
            for item in messages
        ),
        "replies": _replies_from_doc(doc),
        "user_turns": 1,
        "session_hint": session_hint,
    }
    return doc, analysis


def _replies_from_doc(doc):
    raw = (doc.get("response") or {}).get("raw")
    if not isinstance(raw, dict):
        return []
    choices = raw.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message")
        if isinstance(message, dict):
            return [message]
    content = raw.get("content")
    if isinstance(content, list):
        return [{"role": "assistant", "content": content}]
    output = raw.get("output")
    if isinstance(output, list):
        return [item for item in output if isinstance(item, dict)]
    return []

def build_document(cfg, record, raw_bytes):
    """测试辅助：构造完整请求/响应文档与分析结果。"""
    analysis = session_log.build_analysis(cfg, record, raw_bytes)
    request_info = session_log._request_document(cfg, record)
    raw_decoded = session_log._maybe_decompress(
        raw_bytes, record.response_encoding
    )
    response_truncated = bool(
        cfg.max_response_bytes
        and len(raw_decoded) > cfg.max_response_bytes
    )
    raw_text = (
        raw_decoded[: cfg.max_response_bytes]
        if response_truncated
        else raw_decoded
    ).decode("utf-8", errors="replace")
    response_content_type = (
        record.response_content_type
        or record.headers.get("content-type", "")
    )
    parsed = session_log.parse_response(
        record.path, response_content_type, raw_text
    )
    body = request_info["payload"]
    if request_info["request_oversize"]:
        body = {
            "truncated": True,
            "bytes": len(record.body or b""),
            "preview": (record.body or b"")[: cfg.max_request_bytes]
            .decode("utf-8", errors="replace"),
        }
    doc = {
        "request_id": record.request_id,
        "session_id": None,
        "ts": datetime.fromtimestamp(record.start_ts)
        .astimezone()
        .isoformat(timespec="milliseconds"),
        "duration_ms": analysis["duration_ms"],
        "method": record.method,
        "path": record.path,
        "query": record.query,
        "user": record.user,
        "model": record.model,
        "backend": record.backend,
        "client_ip": record.client_ip,
        "status": record.status,
        "stream": bool(parsed.get("stream")),
        "aborted": analysis["aborted"],
        "truncated": analysis["oversize"],
        "dropped_bytes": record.dropped_bytes,
        "request": {
            "content_type": record.headers.get("content-type", ""),
            "headers": record.headers,
            "body": body,
            "images_stripped": request_info["images_stripped"],
        },
        "response": {
            "content_type": response_content_type,
            "content_encoding": record.response_encoding or "",
            "usage": {
                key: analysis.get(key)
                for key in (
                    "prompt_tokens", "completion_tokens",
                    "cache_read_tokens", "cache_creation_tokens",
                )
                if analysis.get(key) is not None
            },
            "finish_reason": parsed.get("finish_reason"),
            "raw": parsed.get("raw"),
            "text": (
                None
                if parsed.get("raw") is not None
                else (raw_text or None)
            ),
        },
        "error": record.error,
    }
    return doc, analysis
