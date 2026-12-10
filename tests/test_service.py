import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import make_cfg
from api_log import ApiLog, NULL_RECORD
from api_log.config import TitleConfig


def fake_request(path="/v1/chat/completions", headers=None):
    return SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path=path, query=""),
        client=SimpleNamespace(host="127.0.0.1"),
        headers=headers or {"content-type": "application/json"},
    )


class ApiLogServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-log-service-")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(
            Path(self.tmp.name),
            title=TitleConfig(enabled=False),
        )
        self.service = ApiLog(self.cfg)
        await self.service.start()
        self.addAsyncCleanup(self.service.stop)

    async def test_begin_captures_supported_path_and_builds_context(self):
        body = json.dumps(
            {
                "model": "test-model",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": True,
            }
        ).encode()
        record = await self.service.begin(
            fake_request(),
            body,
            "test-model",
            "fake-backend",
            upstream_url="http://upstream.test/",
            auth_headers={"Authorization": "Bearer backend-key"},
        )
        self.assertIsNot(record, NULL_RECORD)
        self.assertEqual(record.user, "anonymous")
        self.assertEqual(record.context.upstream_url, "http://upstream.test/")
        self.assertEqual(record.context.model, "test-model")
        self.assertEqual(record.context.path, "/v1/chat/completions")
        self.assertEqual(
            record.context.headers["Authorization"], "Bearer backend-key"
        )

        record.feed(b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n')
        record.feed(b"data: [DONE]\n\n")
        record.finish(200, "text/event-stream")
        await self.service.stop()

        sessions = self.service.store.list_sessions()["sessions"]
        self.assertEqual(len(sessions), 1)
        data = self.service.store.get_session(sessions[0]["id"])
        doc = self.service.store.get_request(data["requests"][0]["id"])
        self.assertEqual(doc["model"], "test-model")
        self.assertEqual(doc["replies"][0]["text"], "Hi")

    async def test_non_conversation_path_returns_null_record(self):
        record = await self.service.begin(
            fake_request(path="/v1/models"),
            b"",
            None,
            "fake-backend",
            upstream_url="http://upstream.test/",
        )
        self.assertIs(record, NULL_RECORD)

    async def test_install_uses_session_config_prefix(self):
        from fastapi import FastAPI
        import httpx

        app = FastAPI()
        self.service.install(app)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api-log.test",
        ) as client:
            page = await client.get(self.cfg.route_prefix)
            self.assertEqual(page.status_code, 200)
            self.assertIn("返回首页", page.text)

    async def test_integrated_install_disables_restart(self):
        from fastapi import FastAPI
        import httpx

        self.cfg.access_key = "secret-key"
        app = FastAPI()
        self.service.install(app)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api-log.test",
        ) as client:
            status = await client.get(self.cfg.route_prefix + "/status")
            self.assertFalse(status.json()["restart_enabled"])
            login = await client.post(
                self.cfg.route_prefix + "/auth", json={"key": "secret-key"}
            )
            self.assertEqual(login.status_code, 200)
            response = await client.post(
                self.cfg.route_prefix + "/restart", json={}
            )
            self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
