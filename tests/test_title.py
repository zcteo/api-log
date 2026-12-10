import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import make_cfg, make_doc_and_analysis
from api_log.config import TitleConfig
from api_log.context import CaptureContext
from api_log.store import SessionStore
from api_log.title import (
    TITLE_SYSTEM_PROMPT,
    _assistant_text,
    _clean_generated_title,
    _conversation_text,
    _response_title,
    generate_fixed_title,
    generate_title,
)


class CleanTitleTests(unittest.TestCase):
    def test_clean_generated_title(self):
        self.assertEqual(
            _clean_generated_title('"示例项目用途与主要模块"'),
            "示例项目用途与主要模块",
        )
        self.assertEqual(
            _clean_generated_title("标题：登录问题排查。"),
            "登录问题排查",
        )
        self.assertEqual(_clean_generated_title("# 模块总览"), "模块总览")
        self.assertIsNone(_clean_generated_title("   "))
        self.assertEqual(
            _clean_generated_title("一二三四五六七八九十一二三四五六七八九十多"),
            "一二三四五六七八九十一二三四五六七八九十",
        )


class FakeResponse:
    def __init__(self, data=None):
        self.data = data or {
            "choices": [{"message": {"content": "示例项目用途与模块"}}]
        }

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeClient:
    def __init__(self, data=None):
        self.data = data
        self.url = None
        self.kwargs = None

    async def post(self, url, **kwargs):
        self.url = url
        self.kwargs = kwargs
        return FakeResponse(self.data)


class GenerateTitleTests(unittest.IsolatedAsyncioTestCase):
    async def test_generate_title_uses_context_and_strips_system(self):
        with tempfile.TemporaryDirectory(prefix="api-log-title-") as tmp:
            cfg = make_cfg(Path(tmp))
            store = SessionStore(cfg)
            store.initialize()
            self.addCleanup(store.close)

            long_user = (
                "<system-reminder>\nSYSTEM SECRET\n</system-reminder>\n"
                "<unknown>UNKNOWN SECRET</unknown>\n"
                + "请帮我总结一下这个项目的用途和主要模块。" * 20
            )
            body = {
                "messages": [
                    {"role": "system", "content": "SYSTEM SECRET"},
                    {"role": "user", "content": long_user},
                ]
            }
            doc, first = make_doc_and_analysis(
                request_id="r_title_context",
                fingerprint="fp-title",
                status=200,
                body=body,
            )
            doc["response"]["raw"]["choices"][0]["message"]["content"] = (
                "这是一个示例项目，包含路由、日志、会话记录和监控。" * 30
            )
            session_id, _ = store.write_request(doc, first)

            client = FakeClient()
            context = CaptureContext(
                upstream_url="https://upstream.example",
                headers={"Authorization": "Bearer backend-token"},
                path="/v1/chat/completions",
            )
            title = await generate_title(
                client, context, session_id, "test-model", store
            )
            self.assertEqual(title, "示例项目用途与模块")
            payload = client.kwargs["json"]
            prompt = payload["messages"][1]["content"]
            self.assertIn("请帮我总结一下这个项目的用途和主要模块", prompt)
            self.assertNotIn("SYSTEM SECRET", prompt)
            self.assertNotIn("UNKNOWN SECRET", prompt)
            self.assertNotIn("<system-reminder>", prompt)
            self.assertNotIn("<unknown>", prompt)

    def test_first_user_prompt_is_not_truncated(self):
        user = "f" * 500
        doc = {
            "path": "/v1/chat/completions",
            "request": {
                "body": {
                    "messages": [{"role": "user", "content": user}],
                }
            },
            "response": {
                "raw": {"choices": [{"message": {"content": "ok"}}]}
            },
        }
        context = _conversation_text([doc])
        self.assertIn("用户：" + user, context)

    def test_later_users_and_assistant_are_truncated(self):
        first_user = "f" * 20
        first_assistant = "a" * 50
        later_user = "s" * 500
        later_assistant = "b" * 5000
        docs = [
            {
                "path": "/v1/chat/completions",
                "request": {
                    "body": {
                        "messages": [{"role": "user", "content": first_user}],
                    }
                },
                "response": {
                    "raw": {
                        "choices": [{"message": {"content": first_assistant}}]
                    }
                },
            },
            {
                "path": "/v1/chat/completions",
                "request": {
                    "body": {
                        "messages": [{"role": "user", "content": later_user}],
                    }
                },
                "response": {
                    "raw": {
                        "choices": [{"message": {"content": later_assistant}}]
                    }
                },
            },
        ]
        context = _conversation_text(docs)
        self.assertIn("用户：" + first_user, context)
        self.assertIn("助手：" + first_assistant, context)
        self.assertIn("用户：" + "s" * 128, context)
        self.assertNotIn("s" * 129, context)
        self.assertIn("助手：" + "b" * 1024, context)
        self.assertNotIn("b" * 1025, context)

    def test_bootstrap_history_uses_first_normal_user_and_following_assistant(self):
        messages = [
            {
                "role": "user",
                "text": (
                    '<codex_internal_context source="user_goal">'
                    'User set the goal: "整理历史"</codex_internal_context>'
                ),
            },
            {
                "role": "user",
                "text": "# AGENTS.md instructions for /nas/user_data/x",
            },
            {"role": "user", "text": "你为什么没有使用远程服务器？"},
            {"role": "assistant", "text": "因为刚才在本地做对比验证。" + "x" * 300},
        ]
        doc = {"messages": messages, "replies": [], "bootstrap": True}
        context = _conversation_text([doc])
        self.assertIn("用户：你为什么没有使用远程服务器？", context)
        self.assertIn("助手：因为刚才在本地做对比验证。", context)
        self.assertNotIn("AGENTS.md", context)

    def test_responses_assistant_text_skips_reasoning(self):
        doc = {
            "path": "/v1/responses",
            "request": {
                "body": {
                    "input": [{"role": "user", "content": "hi"}],
                }
            },
            "response": {
                "raw": {
                    "output": [
                        {
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": "secret"}],
                        },
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "answer"},
                            ],
                        },
                    ]
                }
            },
        }
        self.assertEqual(_assistant_text(doc), "answer")

    async def test_assistant_content_counts_toward_threshold(self):
        with tempfile.TemporaryDirectory(prefix="api-log-title-assistant-") as tmp:
            cfg = make_cfg(Path(tmp))
            store = SessionStore(cfg)
            store.initialize()
            self.addCleanup(store.close)

            doc, first = make_doc_and_analysis(
                request_id="r_title_assistant",
                fingerprint="fp-assistant",
                status=200,
                body={"messages": [{"role": "user", "content": "你好"}]},
            )
            doc["response"]["raw"]["choices"][0]["message"]["content"] = (
                "这是助手的详细回答。" * 30
            )
            session_id, _ = store.write_request(doc, first)

            client = FakeClient()
            context = CaptureContext(
                upstream_url="https://upstream.example",
                headers={"Authorization": "Bearer backend-token"},
                path="/v1/chat/completions",
            )
            title = await generate_title(
                client, context, session_id, "test-model", store
            )
            self.assertIsNotNone(title)
            self.assertIsNotNone(client.url)

    async def test_short_context_does_not_call_model(self):
        with tempfile.TemporaryDirectory(prefix="api-log-title-short-") as tmp:
            cfg = make_cfg(Path(tmp))
            store = SessionStore(cfg)
            store.initialize()
            self.addCleanup(store.close)

            doc, first = make_doc_and_analysis(
                request_id="r_title_short",
                fingerprint="fp-short",
                status=200,
                body={"messages": [{"role": "user", "content": "你好"}]},
            )
            doc["response"]["raw"]["choices"][0]["message"]["content"] = "你好！"
            session_id, _ = store.write_request(doc, first)

            client = FakeClient()
            context = CaptureContext(
                upstream_url="https://upstream.example",
                headers={"Authorization": "Bearer backend-token"},
                path="/v1/chat/completions",
            )
            title = await generate_title(
                client, context, session_id, "test-model", store
            )
            self.assertIsNone(title)
            self.assertIsNone(client.url)


class ReasoningExclusionTests(unittest.TestCase):
    def test_chat_ignores_reasoning_content(self):
        data = {
            "choices": [
                {
                    "message": {
                        "content": "真实标题",
                        "reasoning_content": "用户要求生成一个简洁的中文标题",
                    }
                }
            ]
        }
        self.assertEqual(_response_title("chat", data), "真实标题")

    def test_messages_ignores_thinking_blocks(self):
        data = {
            "content": [
                {"type": "thinking", "thinking": "用户要求生成一个简洁的中文标题"},
                {"type": "text", "text": "真实标题"},
            ]
        }
        self.assertEqual(_response_title("messages", data), "真实标题")

    def test_responses_ignores_reasoning_items(self):
        data = {
            "output": [
                {
                    "type": "reasoning",
                    "summary": [
                        {
                            "type": "summary_text",
                            "text": "用户要求生成一个简洁的中文标题，大约10个字",
                        }
                    ],
                },
                {
                    "type": "reasoning",
                    "content": [
                        {"type": "reasoning_text", "text": "更多思考内容"}
                    ],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "真实标题"}
                    ],
                },
            ]
        }
        self.assertEqual(_response_title("responses", data), "真实标题")

    def test_responses_prefers_aggregated_output_text(self):
        data = {
            "output_text": "聚合后的标题",
            "output": [
                {
                    "type": "reasoning",
                    "content": [{"type": "reasoning_text", "text": "思考"}],
                }
            ],
        }
        self.assertEqual(_response_title("responses", data), "聚合后的标题")

    def test_assistant_text_ignores_thinking_replies(self):
        doc = {
            "replies": [
                {"role": "assistant", "thinking": "思考内容"},
                {"role": "assistant", "text": "正文内容"},
            ]
        }
        self.assertEqual(_assistant_text(doc), "正文内容")

    def test_conversation_ignores_reasoning_output_item(self):
        doc = {
            "path": "/v1/responses",
            "messages": [{"role": "user", "content": "你好" * 200}],
            "response": {
                "raw": {
                    "output": [
                        {
                            "type": "reasoning",
                            "content": [
                                {"type": "reasoning_text", "text": "思考内容"}
                            ],
                        },
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "正文内容" * 50,
                                }
                            ],
                        },
                    ]
                }
            },
        }
        context = _conversation_text([doc])
        self.assertIn("助手：正文内容", context)
        self.assertNotIn("思考内容", context)


class ProtocolTitleTests(unittest.IsolatedAsyncioTestCase):
    async def _generate(self, path, data, headers=None, query=""):
        with tempfile.TemporaryDirectory(prefix="api-log-title-proto-") as tmp:
            cfg = make_cfg(Path(tmp))
            store = SessionStore(cfg)
            store.initialize()
            self.addCleanup(store.close)

            long_user = "请帮我分析这个项目的结构和主要模块。" * 30
            doc, analysis = make_doc_and_analysis(
                request_id="r_proto",
                body={"messages": [{"role": "user", "content": long_user}]},
            )
            doc["response"]["raw"]["choices"][0]["message"]["content"] = (
                "这是助手的详细回答。" * 30
            )
            session_id, _ = store.write_request(doc, analysis)

            client = FakeClient(data)
            context = CaptureContext(
                upstream_url="https://upstream.example/",
                headers=headers or {},
                model="test-model",
                path=path,
                query=query,
            )
            title = await generate_title(
                client, context, session_id, "test-model", store
            )
            return title, client

    async def test_anthropic_messages_protocol(self):
        title, client = await self._generate(
            "/v1/messages",
            {"content": [{"type": "text", "text": "Anthropic 标题"}]},
            headers={
                "x-api-key": "sk-test",
                "anthropic-version": "2023-06-01",
            },
        )
        self.assertEqual(title, "Anthropic 标题")
        self.assertEqual(client.url, "https://upstream.example/v1/messages")
        payload = client.kwargs["json"]
        self.assertEqual(payload["system"], TITLE_SYSTEM_PROMPT)
        self.assertEqual(payload["messages"][0]["role"], "user")
        self.assertNotIn("instructions", payload)
        self.assertEqual(
            client.kwargs["headers"]["anthropic-version"], "2023-06-01"
        )
        self.assertEqual(client.kwargs["headers"]["x-api-key"], "sk-test")

    async def test_responses_protocol(self):
        title, client = await self._generate(
            "/v1/responses",
            {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "Responses 标题"}
                        ],
                    }
                ]
            },
        )
        self.assertEqual(title, "Responses 标题")
        self.assertEqual(client.url, "https://upstream.example/v1/responses")
        payload = client.kwargs["json"]
        self.assertEqual(payload["instructions"], TITLE_SYSTEM_PROMPT)
        self.assertIn("input", payload)
        self.assertIn("max_output_tokens", payload)

    async def test_legacy_completions_protocol(self):
        title, client = await self._generate(
            "/v1/completions",
            {"choices": [{"text": "Completions 标题"}]},
        )
        self.assertEqual(title, "Completions 标题")
        self.assertEqual(
            client.url, "https://upstream.example/v1/completions"
        )
        self.assertIn("prompt", client.kwargs["json"])

    async def test_query_is_preserved(self):
        title, client = await self._generate(
            "/v1/messages",
            {"content": [{"type": "text", "text": "带查询参数"}]},
            query="beta=true",
        )
        self.assertEqual(title, "带查询参数")
        self.assertEqual(
            client.url, "https://upstream.example/v1/messages?beta=true"
        )

    async def test_unknown_protocol_is_skipped(self):
        title, client = await self._generate(
            "/v1/embeddings",
            {"choices": [{"message": {"content": "不应调用"}}]},
        )
        self.assertIsNone(title)
        self.assertIsNone(client.url)


class FixedTitleTests(unittest.IsolatedAsyncioTestCase):
    async def _setup(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-log-title-fixed-")
        self.addCleanup(self.tmp.cleanup)
        cfg = make_cfg(Path(self.tmp.name))
        store = SessionStore(cfg)
        store.initialize()
        self.addCleanup(store.close)

        long_user = "请帮我分析这个项目的结构和主要模块。" * 30
        doc, analysis = make_doc_and_analysis(
            request_id="r_fixed",
            body={"messages": [{"role": "user", "content": long_user}]},
        )
        doc["response"]["raw"]["choices"][0]["message"]["content"] = (
            "这是助手的详细回答。" * 30
        )
        session_id, _ = store.write_request(doc, analysis)
        return store, session_id

    async def test_fixed_chat_endpoint(self):
        store, session_id = await self._setup()
        title_cfg = TitleConfig(
            mode="fixed",
            model="title-model",
            endpoint="https://title.example/v1/chat/completions",
            key="sk-title",
        )
        client = FakeClient(
            {"choices": [{"message": {"content": "固定标题"}}]}
        )
        title = await generate_fixed_title(
            client, title_cfg, session_id, store
        )
        self.assertEqual(title, "固定标题")
        self.assertEqual(
            client.url,
            "https://title.example/v1/chat/completions",
        )
        self.assertEqual(client.kwargs["json"]["model"], "title-model")
        self.assertEqual(
            client.kwargs["headers"]["Authorization"], "Bearer sk-title"
        )

    async def test_fixed_anthropic_endpoint_uses_x_api_key(self):
        store, session_id = await self._setup()
        title_cfg = TitleConfig(
            mode="fixed",
            model="claude-title",
            endpoint="https://title.example/v1/messages",
            key="sk-ant",
        )
        client = FakeClient(
            {"content": [{"type": "text", "text": "Anthropic 固定标题"}]}
        )
        title = await generate_fixed_title(
            client, title_cfg, session_id, store
        )
        self.assertEqual(title, "Anthropic 固定标题")
        headers = client.kwargs["headers"]
        self.assertEqual(headers["x-api-key"], "sk-ant")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(
            client.kwargs["json"]["system"], TITLE_SYSTEM_PROMPT
        )


if __name__ == "__main__":
    unittest.main()
