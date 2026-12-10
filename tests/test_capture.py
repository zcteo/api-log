import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import build_document, make_cfg
from api_log import capture as session_log
from api_log.capture import SessionRecorder, parse_response
from api_log.config import TitleConfig
from api_log.context import CaptureContext
from api_log.store import SessionStore


def fake_request(path="/v1/chat/completions", headers=None):
    return SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path=path, query=""),
        client=SimpleNamespace(host="127.0.0.1"),
        headers=headers or {"content-type": "application/json"},
    )


class ParserTests(unittest.TestCase):
    def test_finish_reason_chat_length(self):
        parsed = parse_response(
            "/v1/chat/completions",
            "text/event-stream",
            'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
            "data: [DONE]\n\n",
        )
        self.assertEqual(parsed["finish_reason"], "length")

    def test_finish_reason_anthropic_max_tokens(self):
        parsed = parse_response(
            "/v1/messages",
            "text/event-stream",
            'data: {"type":"message_start","message":'
            '{"content":[],"usage":{"input_tokens":1}}}\n\n'
            'data: {"type":"message_delta",'
            '"delta":{"stop_reason":"max_tokens"},'
            '"usage":{"output_tokens":2}}\n\n',
        )
        self.assertEqual(parsed["finish_reason"], "max_tokens")

    def test_finish_reason_responses_incomplete_json(self):
        payload = {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "x"}],
                }
            ],
        }
        parsed = parse_response(
            "/v1/responses",
            "application/json",
            json.dumps(payload),
        )
        self.assertEqual(parsed["finish_reason"], "max_output_tokens")

    def test_finish_reason_responses_incomplete_stream(self):
        parsed = parse_response(
            "/v1/responses",
            "text/event-stream",
            'data: {"type":"response.incomplete","response":'
            '{"status":"incomplete",'
            '"incomplete_details":{"reason":"content_filter"},'
            '"output":[],"usage":{}}}\n\n',
        )
        self.assertEqual(parsed["finish_reason"], "content_filter")

    def test_openai_sse(self):
        text = (
            'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"lo"},'
            '"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
            "data: [DONE]\n\n"
        )
        parsed = parse_response(
            "/v1/chat/completions", "text/event-stream", text
        )
        self.assertTrue(parsed["stream"])
        self.assertEqual(
            parsed["raw"]["choices"][0]["message"]["content"], "Hello"
        )
        self.assertEqual(parsed["finish_reason"], "stop")
        self.assertEqual(
            parsed["usage"], {"prompt_tokens": 3, "completion_tokens": 2}
        )

    def test_openai_sse_tool_calls(self):
        text = (
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"id":"call_1","function":{"name":"get_weather",'
            '"arguments":"{\\"city\\":"}}]}}]}\n\n'
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":"\\"Beijing\\"}"}}]},'
            '"finish_reason":"tool_calls"}]}\n\n'
        )
        parsed = parse_response(
            "/v1/chat/completions", "text/event-stream", text
        )
        tools = parsed["raw"]["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["function"]["name"], "get_weather")
        self.assertIn("Beijing", tools[0]["function"]["arguments"])

    def test_anthropic_sse(self):
        text = (
            'event: message_start\n'
            'data: {"type":"message_start","message":{"usage":{"input_tokens":5}}}\n\n'
            'event: content_block_delta\n'
            'data: {"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"Hi"}}\n\n'
            'event: message_delta\n'
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
            '"usage":{"output_tokens":2}}\n\n'
        )
        parsed = parse_response("/v1/messages", "text/event-stream", text)
        self.assertEqual(
            parsed["raw"]["content"][0]["text"], "Hi"
        )
        self.assertEqual(parsed["finish_reason"], "end_turn")
        self.assertEqual(
            parsed["usage"], {"prompt_tokens": 5, "completion_tokens": 2}
        )

    def test_responses_sse(self):
        text = (
            'data: {"type":"response.output_text.delta","delta":"Hi"}\n\n'
            'data: {"type":"response.completed","response":'
            '{"usage":{"input_tokens":1,"output_tokens":2}}}\n\n'
        )
        parsed = parse_response("/v1/responses", "text/event-stream", text)
        self.assertEqual(
            parsed["raw"]["output"][0]["content"][0]["text"], "Hi"
        )
        self.assertEqual(
            parsed["usage"], {"prompt_tokens": 1, "completion_tokens": 2}
        )

    def test_non_stream_json(self):
        payload = {
            "choices": [
                {
                    "message": {
                        "content": "Hello",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "f",
                                    "arguments": "{}",
                                },
                            }
                        ],
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        }
        parsed = parse_response(
            "/v1/chat/completions",
            "application/json",
            json.dumps(payload),
        )
        self.assertFalse(parsed["stream"])
        self.assertEqual(parsed["raw"], payload)
        self.assertEqual(parsed["finish_reason"], "stop")
        self.assertEqual(
            parsed["usage"], {"prompt_tokens": 1, "completion_tokens": 2}
        )

    def test_non_stream_meta_without_content_extraction(self):
        anthropic = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Hi"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 4},
        }
        parsed = parse_response(
            "/v1/messages", "application/json", json.dumps(anthropic)
        )
        self.assertEqual(parsed["raw"], anthropic)
        self.assertEqual(parsed["finish_reason"], "end_turn")
        self.assertEqual(
            parsed["usage"], {"prompt_tokens": 3, "completion_tokens": 4}
        )

        responses = {
            "object": "response",
            "status": "completed",
            "output": [],
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }
        parsed = parse_response(
            "/v1/responses", "application/json", json.dumps(responses)
        )
        self.assertEqual(parsed["raw"], responses)
        self.assertEqual(parsed["finish_reason"], "stop")
        self.assertEqual(
            parsed["usage"], {"prompt_tokens": 1, "completion_tokens": 2}
        )

    def test_title_extraction_ignores_client_system_blocks(self):
        claude = [
            {
                "role": "user",
                "content": (
                    "<system-reminder>\nCLAUDE.md\n</system-reminder>\n"
                    "你好"
                ),
            }
        ]
        self.assertEqual(
            session_log.extract_first_user_prompt(claude), "你好"
        )
        codex = [
            {
                "role": "developer",
                "content": "<permissions instructions>x</permissions instructions>",
            },
            {
                "role": "user",
                "content": (
                    "# AGENTS.md instructions\n\n"
                    "<INSTRUCTIONS>abc</INSTRUCTIONS>\n"
                    "<environment_context>env</environment_context>"
                ),
            },
            {"role": "user", "content": "你好"},
        ]
        self.assertEqual(
            session_log.extract_first_user_prompt(codex), "你好"
        )
        self.assertEqual(
            session_log.extract_first_user_prompt(
                [{"role": "user", "content": "Generate a title.\n\nUser prompt:\n帮我看看登录问题。"}]
            ),
            "帮我看看登录问题",
        )
        codex_goal = [
            {
                "role": "user",
                "content": (
                    '<codex_internal_context source="user_goal">\n'
                    'User set the goal: "使用远程服务器4xA800 做消融实验"\n'
                    'User set goal status: "active".\n'
                    "</codex_internal_context>"
                ),
            }
        ]
        self.assertEqual(
            session_log.extract_first_user_prompt(codex_goal),
            "使用远程服务器4xA800 做",
        )
        self.assertEqual(
            session_log.extract_first_user_prompt(
                [
                    {
                        "role": "user",
                        "content": [{"type": "tool_result", "content": "ok"}],
                    },
                    {"role": "user", "content": "继续"},
                ]
            ),
            "继续",
        )
        self.assertEqual(
            session_log.extract_first_user_prompt(
                [{"role": "user", "content": "帮我修复登录问题。然后再跑测试。"}]
            ),
            "帮我修复登录问题。然后再跑测试",
        )
        self.assertEqual(
            session_log.extract_first_user_prompt(
                [{"role": "user", "content": "一二三四五六七八九十十一"}]
            ),
            "一二三四五六七八九十十一",
        )
        self.assertEqual(
            session_log.extract_first_user_prompt(
                [{"role": "user", "content": "<unknown>SECRET</unknown> 你好"}]
            ),
            "你好",
        )
        self.assertEqual(
            session_log.extract_first_user_prompt(
                [{"role": "user", "content": "<unknown>你好</unknown>"}]
            ),
            "你好",
        )

    def test_request_fingerprint_helpers(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "second"},
        ]
        extracted = session_log._messages_from_payload(
            {"messages": messages}, "/v1/chat/completions"
        )
        self.assertEqual(extracted, messages)
        self.assertEqual(session_log._first_user_text(messages), "first")
        self.assertEqual(
            session_log._fingerprint("alice", "first"),
            session_log._fingerprint("alice", "first"),
        )
        self.assertNotEqual(
            session_log._fingerprint("alice", "first"),
            session_log._fingerprint("bob", "first"),
        )
        self.assertNotEqual(
            session_log._fingerprint("alice", "你好", "/v1/messages"),
            session_log._fingerprint("alice", "你好", "/v1/responses"),
        )
        self.assertEqual(
            session_log._path_family("/v1/messages?beta=true"),
            "anthropic",
        )
        self.assertEqual(
            session_log._path_family("/v1/responses"), "responses"
        )
        self.assertEqual(
            session_log._session_hint({"session_id": "abc"}), "abc"
        )
        self.assertEqual(
            session_log._session_hint({"x-session-affinity": "aff"}),
            "aff",
        )
        self.assertEqual(
            session_log._body_session_hint({"prompt_cache_key": "pc"}),
            "pc",
        )
        self.assertEqual(
            session_log._body_session_hint({"metadata": {"user_id": "uid"}}),
            "uid",
        )
        self.assertEqual(
            session_log._body_session_hint(
                {
                    "prompt_cache_key": "pc",
                    "metadata": {"user_id": "uid"},
                }
            ),
            "pc",
        )
        self.assertIsNone(session_log._body_session_hint({}))

        self.assertIsNotNone(session_log._messages_hash(messages))
        self.assertNotEqual(
            session_log._messages_hash(messages),
            session_log._messages_hash(messages[:-1]),
        )
        # 下一轮请求会把上一轮 messages 作为前缀回传。
        first_turn = [{"role": "user", "content": "q1"}]
        assistant = {"role": "assistant", "content": "a1"}
        next_turn = first_turn + [assistant, {"role": "user", "content": "q2"}]
        self.assertEqual(
            session_log._messages_hash(next_turn[:len(first_turn)]),
            session_log._messages_hash(first_turn),
        )

    def test_response_completion_markers(self):
        self.assertTrue(
            session_log._response_completed(
                'data: {"type":"response.completed"}\n\n', {}
            )
        )
        self.assertTrue(
            session_log._response_completed("event: message_stop\n\n", {})
        )
        self.assertTrue(
            session_log._response_completed("data: [DONE]\n\n", {})
        )
        self.assertFalse(
            session_log._response_completed(
                'data: {"choices":[{"delta":{"content":"x"}}]}\n\n', {}
            )
        )
        self.assertFalse(
            session_log._response_completed("partial", {"finish_reason": "error"})
        )

    def test_stream_response_is_rebuilt_as_json(self):
        with tempfile.TemporaryDirectory(prefix="api-log-stream-json-") as tmp:
            base = dict(
                request_id="r_stream_json",
                start_ts=time.time(),
                start_mono=time.monotonic(),
                method="POST",
                path="/v1/chat/completions",
                query="",
                client_ip="127.0.0.1",
                user="alice",
                model="test-model",
                backend="fake",
                body=json.dumps({"messages": []}).encode(),
                headers={"content-type": "application/json"},
                session_hint=None,
                response_content_type="text/event-stream",
                response_encoding="",
                status=200,
                error=None,
                aborted=False,
                truncated=False,
                dropped_bytes=0,
            )
            cfg = make_cfg(Path(tmp))
            raw = (
                b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk",'
                b'"model":"m","choices":[{"delta":{"content":"Hi"}}]}\n\n'
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":1,"completion_tokens":2}}\n\n'
                b"data: [DONE]\n\n"
            )
            doc, _ = build_document(
                cfg, SimpleNamespace(**base), raw
            )
            self.assertTrue(doc["stream"])
            self.assertNotIn("assistant", doc["response"])
            self.assertIsNone(doc["response"]["text"])
            payload = doc["response"]["raw"]
            self.assertEqual(payload["id"], "chatcmpl-1")
            self.assertEqual(payload["object"], "chat.completion")
            self.assertEqual(payload["model"], "m")
            self.assertEqual(
                payload["choices"][0]["message"]["content"], "Hi"
            )
            self.assertEqual(payload["choices"][0]["finish_reason"], "stop")
            self.assertEqual(
                payload["usage"],
                {"prompt_tokens": 1, "completion_tokens": 2},
            )

    def test_non_json_response_falls_back_to_text(self):
        with tempfile.TemporaryDirectory(prefix="api-log-text-fallback-") as tmp:
            base = dict(
                request_id="r_text_fallback",
                start_ts=time.time(),
                start_mono=time.monotonic(),
                method="POST",
                path="/v1/chat/completions",
                query="",
                client_ip="127.0.0.1",
                user="alice",
                model="test-model",
                backend="fake",
                body=json.dumps({"messages": []}).encode(),
                headers={"content-type": "application/json"},
                session_hint=None,
                response_content_type="text/html",
                response_encoding="",
                status=502,
                error=None,
                aborted=False,
                truncated=False,
                dropped_bytes=0,
            )
            cfg = make_cfg(Path(tmp))
            doc, _ = build_document(
                cfg, SimpleNamespace(**base), b"<html>502 Bad Proxy</html>"
            )
            self.assertIsNone(doc["response"]["raw"])
            self.assertEqual(
                doc["response"]["text"], "<html>502 Bad Proxy</html>"
            )

    def test_error_json_is_stored_as_json(self):
        with tempfile.TemporaryDirectory(prefix="api-log-error-json-") as tmp:
            base = dict(
                request_id="r_error_json",
                start_ts=time.time(),
                start_mono=time.monotonic(),
                method="POST",
                path="/v1/chat/completions",
                query="",
                client_ip="127.0.0.1",
                user="alice",
                model="test-model",
                backend="fake",
                body=json.dumps({"messages": []}).encode(),
                headers={"content-type": "application/json"},
                session_hint=None,
                response_content_type="application/json",
                response_encoding="",
                status=500,
                error=None,
                aborted=False,
                truncated=False,
                dropped_bytes=0,
            )
            cfg = make_cfg(Path(tmp))
            doc, _ = build_document(
                cfg, SimpleNamespace(**base), b'{"error":"boom"}'
            )
            self.assertEqual(doc["response"]["raw"], {"error": "boom"})
            self.assertIsNone(doc["response"]["text"])

    def test_completed_stream_is_not_marked_aborted(self):
        with tempfile.TemporaryDirectory(prefix="api-log-abort-") as tmp:
            cfg = make_cfg(Path(tmp))
            base = dict(
                request_id="r_abort_test",
                start_ts=time.time(),
                start_mono=time.monotonic(),
                method="POST",
                path="/v1/chat/completions",
                query="",
                client_ip="127.0.0.1",
                user="alice",
                model="test-model",
                backend="fake",
                body=json.dumps({"messages": []}).encode(),
                headers={"content-type": "application/json"},
                session_hint=None,
                response_content_type="text/event-stream",
                response_encoding="",
                status=200,
                error=None,
                truncated=False,
                dropped_bytes=0,
            )
            completed = SimpleNamespace(aborted=True, **base)
            doc, analysis = build_document(
                cfg, completed, b"data: [DONE]\n\n"
            )
            self.assertFalse(doc["aborted"])
            self.assertFalse(analysis["aborted"])

            partial = SimpleNamespace(aborted=True, **base)
            doc, analysis = build_document(
                cfg,
                partial,
                b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n',
            )
            self.assertTrue(doc["aborted"])
            self.assertTrue(analysis["aborted"])

    def test_merge_fingerprint_keeps_xml_content(self):
        with tempfile.TemporaryDirectory(prefix="api-log-fp-xml-") as tmp:
            cfg = make_cfg(Path(tmp))
            raw_user = "<unknown>SECRET</unknown>\n你好"
            record = SimpleNamespace(
                request_id="r_fp_xml",
                start_ts=time.time(),
                start_mono=time.monotonic(),
                method="POST",
                path="/v1/chat/completions",
                query="",
                client_ip="127.0.0.1",
                user="alice",
                model="test-model",
                backend="fake",
                body=json.dumps(
                    {"messages": [{"role": "user", "content": raw_user}]}
                ).encode(),
                headers={"content-type": "application/json"},
                session_hint=None,
                response_content_type="application/json",
                response_encoding="",
                status=200,
                error=None,
                aborted=False,
                truncated=False,
                dropped_bytes=0,
            )
            _, analysis = build_document(cfg, record, b"{}")
            self.assertEqual(analysis["title"], "你好")
            self.assertEqual(
                analysis["fingerprint"],
                session_log._fingerprint(
                    "alice", raw_user, "/v1/chat/completions"
                ),
            )
            self.assertNotEqual(
                analysis["fingerprint"],
                session_log._fingerprint(
                    "alice", "你好", "/v1/chat/completions"
                ),
            )

    def test_body_session_hint_overrides_header_hint(self):
        with tempfile.TemporaryDirectory(prefix="api-log-hint-") as tmp:
            cfg = make_cfg(Path(tmp))
            now = time.time()
            record = SimpleNamespace(
                request_id="r_hint",
                start_ts=now,
                start_mono=time.monotonic(),
                method="POST",
                path="/v1/responses",
                query="",
                client_ip="127.0.0.1",
                user="alice",
                model="test-model",
                backend="fake",
                body=json.dumps(
                    {"prompt_cache_key": "body-key", "input": "hi"}
                ).encode(),
                headers={"content-type": "application/json"},
                session_hint="header-key",
                response_content_type="application/json",
                response_encoding="",
                status=200,
                error=None,
                aborted=False,
                truncated=False,
                dropped_bytes=0,
            )
            _, analysis = build_document(cfg, record, b"{}")
            self.assertEqual(analysis["session_hint"], "body-key")

class RecorderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-log-session-capture-")
        self.addCleanup(self.tmp.cleanup)

    async def _start(self, **overrides):
        self.cfg = make_cfg(Path(self.tmp.name), **overrides)
        self.store = SessionStore(self.cfg)
        self.recorder = SessionRecorder(self.cfg, store=self.store)
        await self.recorder.start()

    async def test_no_runtime_dir_skips_backup_task(self):
        await self._start(runtime_dir="")
        self.assertFalse(self.store.backup_enabled)
        self.assertIsNone(self.recorder._backup_task)
        await self.recorder.stop()

    async def test_finish_reason_is_persisted(self):
        await self._start()
        body = json.dumps(
            {
                "model": "test-model",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }
        ).encode()
        record = self.recorder.begin(
            fake_request(), body, "test-model", "fake", "alice"
        )
        record.feed(
            b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
        )
        record.feed(b"data: [DONE]\n\n")
        record.finish(200, "text/event-stream")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertEqual(doc["finish_reason"], "length")

    async def test_streaming_request_is_persisted(self):
        await self._start()
        body = json.dumps(
            {
                "model": "test-model",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": True,
            }
        ).encode()
        record = self.recorder.begin(
            fake_request(), body, "test-model", "fake", "alice"
        )
        record.feed(
            b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
        )
        record.feed(
            b'data: {"choices":[{"delta":{"content":"!"},'
            b'"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":2,"completion_tokens":3}}\n\n'
        )
        record.finish(200, "text/event-stream")
        await self.recorder.stop()

        sessions = self.store.list_sessions()
        self.assertEqual(len(sessions["sessions"]), 1)
        session_id = sessions["sessions"][0]["id"]
        data = self.store.get_session(session_id)
        self.assertEqual(len(data["requests"]), 1)
        request_id = data["requests"][0]["id"]
        doc = self.store.get_request(request_id)
        self.assertEqual(doc["replies"][0]["text"], "Hi!")
        self.assertEqual(doc["status"], 200)
        self.assertEqual(doc["user"], "alice")
        self.assertTrue(doc["stream"])
        self.assertEqual(doc["usage"]["completion_tokens"], 3)
        count = self.store._read_conn().execute(
            "SELECT COUNT(*) FROM request_messages WHERE request_id=?",
            (request_id,),
        ).fetchone()[0]
        self.assertGreater(count, 0)

    async def test_client_abort_is_recorded(self):
        await self._start()
        body = json.dumps(
            {"messages": [{"role": "user", "content": "x"}]}
        ).encode()
        record = self.recorder.begin(
            fake_request(), body, "test-model", "fake", "alice"
        )
        record.feed(
            b'data: {"choices":[{"delta":{"content":"par"}}]}\n\n'
        )
        record.mark_aborted()
        record.finish(200, "text/event-stream")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertTrue(doc["aborted"])
        self.assertEqual(doc["replies"][0]["text"], "par")

    async def test_queue_limit_drops_without_blocking(self):
        await self._start(queue_max_bytes=1024 * 1024)
        body = b'{"messages":[{"role":"user","content":"x"}]}'
        record = self.recorder.begin(
            fake_request(), body, "test-model", "fake", "alice"
        )
        # 直接超过队列预算，必须立即返回而不是等待写盘。
        record.feed(b"x" * (2 * 1024 * 1024))
        self.assertGreater(record.dropped_bytes, 0)
        record.finish(200, "text/event-stream")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertTrue(doc["oversize"])
        self.assertTrue(doc["truncated"])

    async def test_gzip_response_is_decoded_for_capture(self):
        import gzip

        await self._start()
        payload = {
            "choices": [
                {"message": {"content": "zip"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        record = self.recorder.begin(
            fake_request(), b'{"messages":[]}', "test-model", "fake", "alice"
        )
        record.feed(gzip.compress(json.dumps(payload).encode()))
        record.finish(200, "application/json", "gzip")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertFalse(doc["stream"])
        self.assertEqual(doc["replies"][0]["text"], "zip")

    async def test_client_ip_from_nginx_headers(self):
        await self._start()
        body = json.dumps(
            {"messages": [{"role": "user", "content": "x"}]}
        ).encode()
        record = self.recorder.begin(
            fake_request(headers={
                "content-type": "application/json",
                "x-real-ip": "203.0.113.7",
                "x-forwarded-for": "198.51.100.9, 127.0.0.1",
            }),
            body,
            "test-model",
            "fake",
            "alice",
        )
        record.finish(200, "application/json")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertEqual(doc["client_ip"], "203.0.113.7")

    async def test_request_image_data_uri_is_replaced(self):
        import base64

        await self._start(max_request_bytes=4096)
        encoded = base64.b64encode(b"x" * 4096).decode()
        body = json.dumps(
            {
                "model": "test-model",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "look"},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:image/png;base64," + encoded,
                                },
                            },
                        ],
                    }
                ],
            }
        ).encode()
        record = self.recorder.begin(
            fake_request(), body, "test-model", "fake", "alice"
        )
        record.finish(200, "application/json")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertIn(
            "[image omitted: image/png,", doc["messages"][0]["text"]
        )
        self.assertNotIn(encoded, json.dumps(doc))
        # 剥离图片后的请求体小于上限，不应再标记为截断。
        self.assertFalse(doc["truncated"])

    async def test_anthropic_base64_image_is_replaced(self):
        import base64

        await self._start()
        encoded = base64.b64encode(b"y" * 100).decode()
        body = json.dumps(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/jpeg",
                                    "data": encoded,
                                },
                            },
                            {"type": "text", "text": "hi"},
                        ],
                    }
                ]
            }
        ).encode()
        record = self.recorder.begin(
            fake_request("/v1/messages"), body, "test-model", "fake", "alice"
        )
        record.finish(200, "application/json")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertIn(
            "[image omitted: image/jpeg,", doc["messages"][0]["text"]
        )
        self.assertNotIn(encoded, json.dumps(doc))

    async def test_truncated_preview_uses_stripped_body(self):
        import base64

        await self._start(max_request_bytes=2048)
        encoded = base64.b64encode(b"z" * 8192).decode()
        body = json.dumps(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": "data:image/png;base64," + encoded,
                            },
                            {"type": "text", "text": "w" * 4096},
                        ],
                    }
                ]
            }
        ).encode()
        record = self.recorder.begin(
            fake_request(), body, "test-model", "fake", "alice"
        )
        record.finish(200, "application/json")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertTrue(doc["oversize"])
        self.assertTrue(doc["truncated"])
        self.assertEqual(doc["messages"], [])
        row = self.store._read_conn().execute(
            "SELECT message_count FROM requests WHERE id=?",
            (data["requests"][0]["id"],),
        ).fetchone()
        self.assertEqual(row["message_count"], 0)

    async def test_error_before_response_still_records_metadata(self):
        await self._start()
        body = b'{"messages":[{"role":"user","content":"x"}]}'
        record = self.recorder.begin(
            fake_request(), body, "test-model", "fake", "alice"
        )
        record.fail("upstream connection timeout")
        await self.recorder.stop()

        session = self.store.list_sessions()["sessions"][0]
        data = self.store.get_session(session["id"])
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertEqual(doc["error"], "upstream connection timeout")
        self.assertIsNone(doc["status"])

    async def test_builtin_title_uses_session_context(self):
        await self._start()

        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "上下文标题"}}]}

        class FakeClient:
            def __init__(self):
                self.url = None
                self.kwargs = None

            async def post(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return FakeResponse()

        fake_client = FakeClient()
        self.recorder._title_client = fake_client

        long_user = "请帮我分析这个项目的结构和主要模块。" * 20
        body = json.dumps(
            {
                "model": "test-model",
                "messages": [{"role": "user", "content": long_user}],
                "stream": True,
            }
        ).encode()
        record = self.recorder.begin(
            fake_request(),
            body,
            "test-model",
            "fake",
            "alice",
            context=CaptureContext(
                upstream_url="http://upstream.test/",
                headers={"Authorization": "Bearer session-key"},
                model="test-model",
                path="/v1/chat/completions",
            ),
        )
        record.feed(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
        record.feed(b"data: [DONE]\n\n")
        record.finish(200, "text/event-stream")

        title = None
        session_id = None
        for _ in range(100):
            await asyncio.sleep(0.05)
            sessions = self.store.list_sessions()["sessions"]
            # 会话创建时已有根据首条用户消息提取的兜底标题，这里要等
            # 模型生成的标题覆盖它。
            if sessions and sessions[0].get("title") == "上下文标题":
                session_id = sessions[0]["id"]
                title = sessions[0]["title"]
                break
        # 标题写入后协程才会释放内存中的 API key，稍等这半个调度周期。
        for _ in range(100):
            if session_id and self.recorder._title_context(session_id) is None:
                break
            await asyncio.sleep(0.01)
        # 标题生成完成后不再在内存里保留 API key。
        self.assertIsNone(self.recorder._title_context(session_id))
        await self.recorder.stop()

        self.assertEqual(title, "上下文标题")
        self.assertEqual(
            fake_client.url, "http://upstream.test/v1/chat/completions"
        )
        self.assertEqual(
            fake_client.kwargs["headers"]["Authorization"],
            "Bearer session-key",
        )
        self.assertEqual(fake_client.kwargs["json"]["model"], "test-model")


    async def test_fixed_title_mode_uses_configured_endpoint(self):
        await self._start(
            title=TitleConfig(
                mode="fixed",
                model="title-model",
                endpoint="http://title.test/v1/chat/completions",
                key="sk-title",
            )
        )

        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "固定标题"}}]}

        class FakeClient:
            def __init__(self):
                self.url = None
                self.kwargs = None

            async def post(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return FakeResponse()

        fake_client = FakeClient()
        self.recorder._title_client = fake_client

        long_user = "请帮我分析这个项目的结构和主要模块。" * 20
        body = json.dumps(
            {
                "model": "request-model",
                "messages": [{"role": "user", "content": long_user}],
                "stream": True,
            }
        ).encode()
        record = self.recorder.begin(
            fake_request(),
            body,
            "request-model",
            "fake",
            "alice",
            context=CaptureContext(
                upstream_url="http://upstream.test/",
                headers={"Authorization": "Bearer client-key"},
                model="request-model",
                path="/v1/chat/completions",
            ),
        )
        record.feed(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
        record.feed(b"data: [DONE]\n\n")
        record.finish(200, "text/event-stream")

        title = None
        session_id = None
        for _ in range(100):
            await asyncio.sleep(0.05)
            sessions = self.store.list_sessions()["sessions"]
            if sessions and sessions[0].get("title") == "固定标题":
                session_id = sessions[0]["id"]
                title = sessions[0]["title"]
                break

        self.assertEqual(title, "固定标题")
        self.assertEqual(
            fake_client.url, "http://title.test/v1/chat/completions"
        )
        self.assertEqual(
            fake_client.kwargs["json"]["model"], "title-model"
        )
        self.assertEqual(
            fake_client.kwargs["headers"]["Authorization"],
            "Bearer sk-title",
        )
        # fixed 模式不使用请求凭据，因此不会在内存里保留客户端 key。
        self.assertIsNone(self.recorder._title_context(session_id))
        await self.recorder.stop()


if __name__ == "__main__":
    unittest.main()
