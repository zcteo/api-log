import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import make_cfg, make_doc_and_analysis
from api_log import (
    RESTART_GRACE_SECONDS,
    RestartController,
    SessionCapture,
    __version__,
    install_session_api,
)
from api_log.store import SessionStore


class SessionApiTests(unittest.IsolatedAsyncioTestCase):
    prefix = "/api-log"
    home_url = "/home"

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-log-api-")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(
            Path(self.tmp.name),
            access_key="secret-key",
            route_prefix=self.prefix,
            home_url=self.home_url,
        )
        self.store = SessionStore(self.cfg)
        self.store.initialize()
        self.capture = SessionCapture(self.cfg, store=self.store)
        self.app = FastAPI()
        install_session_api(self.app, self.capture)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://api-log.test",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self):
        self.store.close()

    async def login(self):
        response = await self.client.post(
            self.prefix + "/auth", json={"key": "secret-key"}
        )
        self.assertEqual(response.status_code, 200)
        return response

    async def test_page_and_assets_use_configured_prefix(self):
        page = await self.client.get(self.prefix)
        self.assertEqual(page.status_code, 200)
        self.assertIn("会话记录", page.text)
        self.assertIn(f"v{__version__}", page.text)
        self.assertIn(self.prefix + "/assets/css/sessions.css", page.text)
        self.assertIn(
            f'window.API_LOG_PREFIX = "{self.prefix}"', page.text
        )
        self.assertNotIn("{{", page.text)

        css = await self.client.get(self.prefix + "/assets/css/sessions.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("text/css", css.headers["content-type"])

        status = await self.client.get(self.prefix + "/status")
        self.assertEqual(
            status.json(),
            {
                "enabled": True,
                "access_required": True,
                "auth_ttl_seconds": 3600,
                "prefix": self.prefix,
                "boot_id": "",
                "restart_enabled": False,
                "restart_grace_seconds": RESTART_GRACE_SECONDS,
            },
        )

    async def test_home_link_uses_configured_url(self):
        page = await self.client.get(self.prefix)
        self.assertIn("返回首页", page.text)
        self.assertIn(f'href="{self.home_url}"', page.text)
        self.assertNotIn("返回监控", page.text)

    async def test_auth_required_and_cookie(self):
        unauthorized = await self.client.get(self.prefix + "/api/sessions")
        self.assertEqual(unauthorized.status_code, 401)

        wrong = await self.client.post(
            self.prefix + "/auth", json={"key": "wrong"}
        )
        self.assertEqual(wrong.status_code, 403)

        login = await self.login()
        self.assertIn("api_log_session", login.cookies)
        self.assertIn("HttpOnly", login.headers.get("set-cookie", ""))

        ok = await self.client.get(self.prefix + "/api/sessions")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["sessions"], [])

        bearer = await self.client.get(
            self.prefix + "/api/sessions",
            headers={"Authorization": "Bearer secret-key"},
        )
        self.assertEqual(bearer.status_code, 200)

    async def test_anonymous_when_access_key_empty(self):
        self.cfg.access_key = ""
        status = await self.client.get(self.prefix + "/status")
        self.assertFalse(status.json()["access_required"])
        response = await self.client.get(self.prefix + "/api/sessions")
        self.assertEqual(response.status_code, 200)

    async def test_session_crud_and_export(self):
        doc, analysis = make_doc_and_analysis(request_id="r_api")
        session_id, _ = self.store.write_request(doc, analysis)
        await self.login()

        listing = await self.client.get(self.prefix + "/api/sessions")
        self.assertEqual(len(listing.json()["sessions"]), 1)

        detail = await self.client.get(
            f"{self.prefix}/api/sessions/{session_id}"
        )
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(len(detail.json()["requests"]), 1)

        request = await self.client.get(
            self.prefix + "/api/requests/r_api"
        )
        self.assertEqual(request.json()["messages"][0]["text"], "hi")

        export = await self.client.get(
            f"{self.prefix}/api/sessions/{session_id}/export"
        )
        self.assertEqual(export.status_code, 200)
        self.assertEqual(json.loads(export.text)["session"]["id"], session_id)

        deleted = await self.client.delete(
            f"{self.prefix}/api/sessions/{session_id}"
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json(), {"deleted": 1})

    async def test_gzip_only_for_api_log_paths(self):
        page = await self.client.get(
            self.prefix, headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(page.headers.get("content-encoding"), "gzip")

        # 非本次安装前缀的路径不经过 gzip。
        other = await self.client.get(
            "/other", headers={"Accept-Encoding": "gzip"}
        )
        self.assertIsNone(other.headers.get("content-encoding"))


class RestartApiTests(unittest.IsolatedAsyncioTestCase):
    """独立入口绑定 Server 后才允许重启。"""

    prefix = "/api-log"

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-log-restart-")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(
            Path(self.tmp.name),
            access_key="secret-key",
            route_prefix=self.prefix,
        )
        self.store = SessionStore(self.cfg)
        self.store.initialize()
        self.capture = SessionCapture(self.cfg, store=self.store)
        self.restart = RestartController()
        self.server = SimpleNamespace(should_exit=False)
        self.app = FastAPI()
        install_session_api(
            self.app, self.capture, restart=self.restart
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://api-log.test",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self):
        self.store.close()

    async def login(self):
        response = await self.client.post(
            self.prefix + "/auth", json={"key": "secret-key"}
        )
        self.assertEqual(response.status_code, 200)

    async def test_unbound_or_unauthenticated_restart_is_disabled(self):
        status = await self.client.get(self.prefix + "/status")
        self.assertEqual(status.json()["boot_id"], self.restart.boot_id)
        self.assertFalse(status.json()["restart_enabled"])

        # 未登录时先返回 401；登录后未绑定 Server 才返回 503。
        unauthorized = await self.client.post(
            self.prefix + "/restart", json={}
        )
        self.assertEqual(unauthorized.status_code, 401)

        await self.login()
        disabled = await self.client.post(self.prefix + "/restart", json={})
        self.assertEqual(disabled.status_code, 503)
        self.assertFalse(self.server.should_exit)

        self.restart.bind(self.server)
        status = await self.client.get(self.prefix + "/status")
        self.assertTrue(status.json()["restart_enabled"])

        # 没有访问密钥时即使已绑定也不允许重启。
        self.cfg.access_key = ""
        status = await self.client.get(self.prefix + "/status")
        self.assertFalse(status.json()["restart_enabled"])
        disabled = await self.client.post(self.prefix + "/restart", json={})
        self.assertEqual(disabled.status_code, 503)
        self.assertFalse(self.server.should_exit)

    async def test_restart_requires_json_and_stops_bound_server_once(self):
        self.restart.bind(self.server)
        await self.login()

        wrong_type = await self.client.post(
            self.prefix + "/restart",
            content="{}",
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(wrong_type.status_code, 415)
        self.assertFalse(self.server.should_exit)

        response = await self.client.post(self.prefix + "/restart", json={})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.json(),
            {"status": "restarting", "boot_id": self.restart.boot_id},
        )
        self.assertTrue(self.server.should_exit)
        self.assertTrue(self.restart.requested)

        status = await self.client.get(self.prefix + "/status")
        self.assertFalse(status.json()["restart_enabled"])

        again = await self.client.post(self.prefix + "/restart", json={})
        self.assertEqual(again.status_code, 202)
        self.assertTrue(self.server.should_exit)


class CustomPrefixTests(SessionApiTests):
    prefix = "/observe/logs"


class EmptyHomeUrlTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_home_url_hides_link(self):
        with tempfile.TemporaryDirectory(prefix="api-log-no-home-") as tmp:
            cfg = make_cfg(Path(tmp), home_url="")
            store = SessionStore(cfg)
            store.initialize()
            self.addCleanup(store.close)
            capture = SessionCapture(cfg, store=store)
            app = FastAPI()
            install_session_api(app, capture)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://api-log.test",
            ) as client:
                page = await client.get("/api-log")
                self.assertEqual(page.status_code, 200)
                self.assertNotIn("返回首页", page.text)
                self.assertNotIn("{{HOME_LINK}}", page.text)


if __name__ == "__main__":
    unittest.main()
