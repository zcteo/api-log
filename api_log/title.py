"""根据已有对话上下文生成短标题。

标题生成完全由本项目负责：使用当前会话的模型和该会话请求自带的
API key 调用上游 ``/v1/chat/completions``，不需要额外配置标题模型。
"""

import re
from urllib.parse import urlsplit

from .compat import to_thread
from . import capture as session_log

TITLE_SYSTEM_PROMPT = (
    "你是会话标题生成助手。根据对话内容生成一个简洁的中文标题，"
    "大约10个字，最多16个字。只输出标题本身，不要引号、标点、解释或前缀。"
)
TITLE_CONTEXT_MIN_CHARS = 256
MAX_USER_CHARS = 128
MAX_ASSISTANT_CHARS = 1024
MAX_TITLE_CHARS = 20

# 只有这些 block 类型算正文；thinking / reasoning / summary 一律忽略。
TEXT_BLOCK_TYPES = ("text", "input_text", "output_text")


def _block_text(value):
    """从 content block 中只提取正文，忽略思考/推理内容。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for block in value:
            if not isinstance(block, dict):
                continue
            if (
                block.get("type") in TEXT_BLOCK_TYPES
                and isinstance(block.get("text"), str)
            ):
                parts.append(block["text"])
        return "".join(parts)
    if isinstance(value, dict):
        if (
            value.get("type") in TEXT_BLOCK_TYPES
            and isinstance(value.get("text"), str)
        ):
            return value["text"]
    return ""


def _truncate(text, limit):
    return " ".join(str(text or "").split())[:limit]


def _user_prompt(messages, last=False):
    candidates, goals = session_log._user_prompt_candidates(
        messages, reverse=last
    )
    for text in candidates + goals:
        cleaned = session_log._clean_user_text(text)
        cleaned = " ".join(cleaned.split())
        if cleaned:
            return cleaned
    for text in candidates:
        cleaned = session_log._clean_user_text(text, fallback=True)
        cleaned = " ".join(cleaned.split())
        if cleaned:
            return cleaned
    return ""


def _assistant_text(doc):
    """从本轮回复中提取助手正文，thinking/reasoning 不计入。"""
    replies = doc.get("replies")
    if isinstance(replies, list) and replies:
        parts = []
        for reply in replies:
            if not isinstance(reply, dict):
                continue
            # 规范化消息把正文和思考分开存放，只取 text。
            text = reply.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
                continue
            text = _block_text(reply.get("content"))
            if text:
                parts.append(text)
                continue
            output = reply.get("output")
            if isinstance(output, list):
                for item in output:
                    if not isinstance(item, dict):
                        continue
                    # Responses 的 reasoning 项不是 message，直接跳过。
                    if item.get("type") != "message":
                        continue
                    text = _block_text(item.get("content"))
                    if text:
                        parts.append(text)
        text = "".join(parts)
        if text:
            return text
    # 兼容仍返回旧结构（response.raw）的调用方。
    response = doc.get("response") or {}
    raw = response.get("raw")
    if isinstance(raw, dict):
        choices = raw.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") if isinstance(
                choices[0], dict
            ) else None
            if isinstance(message, dict):
                text = _block_text(message.get("content"))
                if text:
                    return text
        output = raw.get("output")
        if isinstance(output, list):
            parts = []
            for item in output:
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                text = _block_text(item.get("content"))
                if text:
                    parts.append(text)
            text = "".join(parts)
            if text:
                return text
        content = raw.get("content")
        if isinstance(content, list):
            text = _block_text(content)
            if text:
                return text
    text = response.get("text")
    if isinstance(text, str):
        return text
    return ""


def _conversation_text(docs):
    parts = []
    total = 0
    started = False
    has_assistant = False
    for index, doc in enumerate(docs):
        messages = doc.get("messages")
        if not isinstance(messages, list):
            body = (doc.get("request") or {}).get("body") or {}
            messages = session_log._messages_from_payload(
                body, doc.get("path") or ""
            )
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "user":
                if session_log._is_tool_result_message(message):
                    continue
                raw = session_log._message_text(message)
                if not raw or session_log._is_internal_user_text(raw):
                    continue
                cleaned = session_log._clean_user_text(raw)
                cleaned = " ".join(cleaned.split())
                if not cleaned:
                    continue
                if not started:
                    # 首条正常用户输入完整保留，作为标题的主要依据。
                    started = True
                    parts.append("用户：" + cleaned)
                    total += len(cleaned)
                else:
                    part = _truncate(cleaned, MAX_USER_CHARS)
                    parts.append("用户：" + part)
                    total += len(part)
            elif (role == "assistant" and started and index == 0):
                # 首请求可能自带完整历史；只取首条正常用户之后的助手正文，
                # 后续请求的回传历史不重复计入。
                text = message.get("text")
                if not isinstance(text, str) or not text:
                    text = _block_text(message.get("content"))
                if text:
                    part = _truncate(text, MAX_ASSISTANT_CHARS)
                    parts.append("助手：" + part)
                    total += len(part)
                    has_assistant = True
            if (started and has_assistant
                    and total >= TITLE_CONTEXT_MIN_CHARS):
                return "\n\n".join(parts)

        if started:
            assistant_text = _assistant_text(doc)
            if assistant_text:
                part = _truncate(
                    assistant_text, MAX_ASSISTANT_CHARS
                )
                parts.append("助手：" + part)
                total += len(part)
                has_assistant = True
        if (started and has_assistant
                and total >= TITLE_CONTEXT_MIN_CHARS):
            break

    if (not started or not has_assistant
            or total < TITLE_CONTEXT_MIN_CHARS):
        return ""
    return "\n\n".join(parts)


def _clean_generated_title(text):
    value = str(text or "").strip()
    if not value:
        return None
    value = value.splitlines()[0].strip()
    value = value.strip(" \t\"'“”‘’`")
    value = re.sub(
        r"^(标题|title)\s*[:：]\s*", "", value, flags=re.IGNORECASE
    )
    value = re.sub(r"^[#>*\-\s]+", "", value)
    value = value.strip(" \t\"'“”‘’`")
    value = value.rstrip("。！？.!?：:；;")
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        return None
    return value[:MAX_TITLE_CHARS]


def _protocol_for_path(path):
    path = path or ""
    if path.startswith("/v1/messages"):
        return "messages"
    if path.startswith("/v1/responses"):
        return "responses"
    if path.startswith("/v1/chat/completions"):
        return "chat"
    if path.startswith("/v1/completions"):
        return "completions"
    return None


def _title_payload(protocol, model, conversation):
    """按会话最近一次请求的协议构造标题请求体。"""
    prompt = "对话内容：\n" + conversation + "\n\n请生成标题。"
    if protocol == "chat":
        return {
            "model": model,
            "messages": [
                {"role": "system", "content": TITLE_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 256,
            "temperature": 0.2,
            "stream": False,
        }
    if protocol == "messages":
        return {
            "model": model,
            "max_tokens": 256,
            "temperature": 0.2,
            "system": TITLE_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
        }
    if protocol == "responses":
        return {
            "model": model,
            "instructions": TITLE_SYSTEM_PROMPT,
            "input": prompt,
            "max_output_tokens": 256,
            "temperature": 0.2,
            "stream": False,
        }
    if protocol == "completions":
        return {
            "model": model,
            "prompt": TITLE_SYSTEM_PROMPT + "\n\n" + prompt,
            "max_tokens": 256,
            "temperature": 0.2,
            "stream": False,
        }
    return None


def _response_title(protocol, data):
    """从不同协议的响应体中只提取最终标题，忽略思考/推理。"""
    if not isinstance(data, dict):
        return ""
    if protocol == "messages":
        content = data.get("content")
        if isinstance(content, str):
            return content
        return _block_text(content)
    if protocol == "responses":
        text = data.get("output_text")
        if isinstance(text, str) and text.strip():
            return text
        output = data.get("output")
        if not isinstance(output, list):
            return ""
        parts = []
        for item in output:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "output_text" and isinstance(
                item.get("text"), str
            ):
                parts.append(item["text"])
                continue
            # reasoning / reasoning_summary 等不是 message，跳过。
            if item.get("type") != "message":
                continue
            text = _block_text(item.get("content"))
            if text:
                parts.append(text)
        return "".join(parts)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0] if isinstance(choices[0], dict) else {}
    if protocol == "completions":
        text = choice.get("text")
        return text if isinstance(text, str) else ""
    message = choice.get("message")
    if not isinstance(message, dict):
        return ""
    # chat 协议只读 message.content；reasoning_content 不参与标题。
    return _block_text(message.get("content"))


async def _load_conversation(store, session_id):
    info = await to_thread(store.get_session, session_id)
    if not info:
        return None, None
    docs = []
    for item in info.get("requests") or []:
        doc = await to_thread(store.get_request, item["id"])
        if doc:
            docs.append(doc)
    return info, (_conversation_text(docs) or None)


async def generate_title(client, context, session_id, model, store, *, timeout=30.0):
    """auto 模式：沿用当前会话最近一次请求的模型、路径和凭据。

    ``context`` 提供 ``upstream_url``、``headers``、``path`` 与 ``query``，
    标题请求会使用同一路径和协议（chat / messages / responses /
    completions），避免上游不支持另一种协议。模型优先使用本轮请求的
    模型，其次使用会话的首个模型。
    """
    upstream_url = (getattr(context, "upstream_url", "") or "").rstrip("/")
    if not upstream_url:
        return None

    path = getattr(context, "path", "") or ""
    protocol = _protocol_for_path(path)
    if protocol is None:
        # 不认识的路径不猜测协议，避免把标题请求发到不存在的接口。
        return None

    info, conversation = await _load_conversation(store, session_id)
    if not info or not conversation:
        return None

    title_model = model or (info.get("session") or {}).get("first_model")
    if not title_model:
        return None

    payload = _title_payload(protocol, title_model, conversation)
    if payload is None:
        return None

    headers = dict(getattr(context, "headers", None) or {})
    headers.setdefault("Content-Type", "application/json")
    if protocol == "messages":
        # Anthropic 兼容接口要求版本头；原请求通常会带，缺失时补默认值。
        headers.setdefault("anthropic-version", "2023-06-01")

    target = path if path.startswith("/") else "/" + path
    query = getattr(context, "query", "") or ""
    if query:
        target += "?" + query

    response = await client.post(
        upstream_url + target,
        headers=headers,
        json=payload,
        timeout=timeout,
    )
    response.raise_for_status()
    return _clean_generated_title(_response_title(protocol, response.json()))


def _fixed_headers(title_cfg, protocol):
    headers = {"Content-Type": "application/json"}
    key = (getattr(title_cfg, "key", "") or "").strip()
    if key:
        if key.lower().startswith("bearer "):
            headers["Authorization"] = key
        elif protocol == "messages":
            headers["x-api-key"] = key
        else:
            headers["Authorization"] = "Bearer " + key
    if protocol == "messages":
        headers.setdefault("anthropic-version", "2023-06-01")
    return headers


async def generate_fixed_title(client, title_cfg, session_id, store):
    """fixed 模式：使用配置里的模型、端点和 key 生成标题。"""
    endpoint = (getattr(title_cfg, "endpoint", "") or "").strip()
    model = (getattr(title_cfg, "model", "") or "").strip()
    if not endpoint or not model:
        return None

    _, conversation = await _load_conversation(store, session_id)
    if not conversation:
        return None

    # 端点路径能识别协议就沿用；自定义端点默认按 chat 处理。
    protocol = _protocol_for_path(urlsplit(endpoint).path or "") or "chat"
    payload = _title_payload(protocol, model, conversation)
    if payload is None:
        return None

    response = await client.post(
        endpoint,
        headers=_fixed_headers(title_cfg, protocol),
        json=payload,
        timeout=float(getattr(title_cfg, "timeout_seconds", 30)),
    )
    response.raise_for_status()
    return _clean_generated_title(_response_title(protocol, response.json()))

