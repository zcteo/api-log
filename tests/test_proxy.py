import json
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from api_log import ApiLog, create_app
from api_log.config import ProxyConfig

SSE = (
    b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
    b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
    b"data: [DONE]\n\n"
)


class AsyncBytes(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class MockTransport(httpx.AsyncBaseTransport):
    def __init__(self):
        self.requests = []
        self.fail = False

    async def handle_async_request(self, request):
        body = await request.aread()
        if self.fail:
            raise httpx.ConnectError("boom", request=request)
        self.requests.append((request, body))
        return httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream",
                "x-upstream": "yes",
            },
            stream=AsyncBytes([SSE]),
        )


class TransparentProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-log-proxy-")
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.cfg = ProxyConfig.from_mapping(
            {
                "listen_host": "127.0.0.1",
                "listen_port": 8001,
                "upstream": "http://upstream.test",
                "route_prefix": "/logs",
                "home_url": "/",
                "capture_paths": [
                    "/v1/chat/completions",
                    "/v1/completions",
                    "/v1/messages",
                    "/v1/responses",
                ],
                "dir": str(base / "sessions"),
                "runtime_dir": str(base / "runtime"),
            },
            base_dir=base,
        )
        self.service = ApiLog(self.cfg.session)
        self.store = self.service.store
        await self.service.start()
        self.transport = MockTransport()
        self.upstream_client = httpx.AsyncClient(transport=self.transport)
        self.addAsyncCleanup(self.upstream_client.aclose)
        self.app = create_app(
            self.cfg,
            service=self.service,
            client=self.upstream_client,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://api-log.test",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self):
        await self.service.stop()

    async def test_forwards_transparently_and_captures(self):
        payload = {
            "model": "test-model",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        }
        response = await self.client.post(
            "/v1/chat/completions?trace=1",
            json=payload,
            headers={"Authorization": "Bearer client-key"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, SSE)
        self.assertEqual(response.headers.get("x-upstream"), "yes")

        request, body = self.transport.requests[0]
        self.assertEqual(
            str(request.url),
            "http://upstream.test/v1/chat/completions?trace=1",
        )
        # 透明代理不能剥离客户端鉴权。
        self.assertEqual(
            request.headers.get("authorization"), "Bearer client-key"
        )
        self.assertEqual(json.loads(body), payload)
        self.assertIsNotNone(request.headers.get("x-forwarded-for"))

        await self.service.stop()
        sessions = self.store.list_sessions()
        self.assertEqual(len(sessions["sessions"]), 1)
        session_id = sessions["sessions"][0]["id"]
        data = self.store.get_session(session_id)
        doc = self.store.get_request(data["requests"][0]["id"])
        self.assertEqual(doc["model"], "test-model")
        self.assertEqual(doc["status"], 200)
        self.assertEqual(doc["replies"][0]["text"], "Hello")

    async def test_local_page_and_assets_are_not_forwarded(self):
        page = await self.client.get("/logs")
        self.assertEqual(page.status_code, 200)
        self.assertIn("会话记录", page.text)

        css = await self.client.get("/logs/assets/css/sessions.css")
        self.assertEqual(css.status_code, 200)

        unknown = await self.client.get("/logs/does-not-exist")
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(self.transport.requests, [])

    async def test_non_capture_path_is_forwarded_without_recording(self):
        response = await self.client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.transport.requests), 1)

        await self.service.stop()
        self.assertEqual(self.store.list_sessions()["sessions"], [])

    async def test_models_endpoint_is_forwarded_but_not_captured(self):
        response = await self.client.get("/v1/models")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertEqual(
            str(self.transport.requests[0][0].url),
            "http://upstream.test/v1/models",
        )

        await self.service.stop()
        self.assertEqual(self.store.list_sessions()["sessions"], [])

    async def test_upstream_failure_returns_502(self):
        self.transport.fail = True
        response = await self.client.post(
            "/v1/chat/completions",
            json={"model": "m", "messages": []},
        )
        self.assertEqual(response.status_code, 502)

    async def test_healthz(self):
        response = await self.client.get("/logs/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["upstream"], "http://upstream.test")

    async def test_root_healthz_is_forwarded(self):
        response = await self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            str(self.transport.requests[0][0].url),
            "http://upstream.test/healthz",
        )


if __name__ == "__main__":
    unittest.main()
