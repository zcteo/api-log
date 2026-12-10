import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api_log
from api_log.__main__ import main
from api_log.config import (
    DEFAULT_CAPTURE_PATHS,
    ConfigError,
    ProxyConfig,
    SessionConfig,
    TitleConfig,
    should_capture_path,
)


class TitleConfigTests(unittest.TestCase):
    def test_default_is_auto(self):
        cfg = SessionConfig.from_mapping({})
        self.assertTrue(cfg.title.enabled)
        self.assertEqual(cfg.title.mode, "auto")
        self.assertEqual(cfg.title.timeout_seconds, 30)

    def test_fixed_requires_model_and_endpoint(self):
        with self.assertRaises(ConfigError):
            SessionConfig.from_mapping(
                {"title": {"mode": "fixed", "model": "m"}}
            )
        with self.assertRaises(ConfigError):
            SessionConfig.from_mapping(
                {
                    "title": {
                        "mode": "fixed",
                        "endpoint": "https://x/v1/chat/completions",
                    }
                }
            )

    def test_fixed_is_parsed(self):
        cfg = SessionConfig.from_mapping(
            {
                "title": {
                    "mode": "fixed",
                    "model": "title-model",
                    "endpoint": "https://x/v1/chat/completions",
                    "key": "sk-title",
                    "timeout_seconds": 10,
                }
            }
        )
        self.assertEqual(cfg.title.mode, "fixed")
        self.assertEqual(cfg.title.model, "title-model")
        self.assertEqual(cfg.title.endpoint, "https://x/v1/chat/completions")
        self.assertEqual(cfg.title.key, "sk-title")
        self.assertEqual(cfg.title.timeout_seconds, 10)

    def test_invalid_mode(self):
        with self.assertRaises(ConfigError):
            TitleConfig(mode="other")

    def test_legacy_flags_still_work(self):
        cfg = SessionConfig.from_mapping(
            {"title_enabled": False, "title_timeout_seconds": 5}
        )
        self.assertFalse(cfg.title.enabled)
        self.assertEqual(cfg.title.timeout_seconds, 5)
        self.assertEqual(cfg.title.mode, "auto")

    def test_title_object_overrides_legacy_flags(self):
        cfg = SessionConfig.from_mapping(
            {
                "title_enabled": False,
                "title_timeout_seconds": 5,
                "title": {"enabled": True, "timeout_seconds": 12},
            }
        )
        self.assertTrue(cfg.title.enabled)
        self.assertEqual(cfg.title.timeout_seconds, 12)


class CapturePathTests(unittest.TestCase):
    def test_default_paths_are_the_supported_protocols(self):
        self.assertEqual(
            DEFAULT_CAPTURE_PATHS,
            (
                "/v1/chat/completions",
                "/v1/completions",
                "/v1/messages",
                "/v1/responses",
            ),
        )

    def test_exact_matching_excludes_models_and_subpaths(self):
        paths = DEFAULT_CAPTURE_PATHS
        self.assertTrue(
            should_capture_path(paths, "/v1/chat/completions")
        )
        self.assertTrue(should_capture_path(paths, "/v1/messages"))
        self.assertTrue(should_capture_path(paths, "/v1/responses"))
        self.assertTrue(should_capture_path(paths, "/v1/completions"))
        self.assertFalse(should_capture_path(paths, "/v1/models"))
        self.assertFalse(
            should_capture_path(paths, "/v1/messages/count_tokens")
        )
        self.assertFalse(should_capture_path(paths, "/v1/embeddings"))

    def test_trailing_slash_means_prefix(self):
        paths = ("/v1/",)
        self.assertTrue(should_capture_path(paths, "/v1/models"))
        self.assertTrue(
            should_capture_path(paths, "/v1/chat/completions")
        )
        self.assertFalse(should_capture_path(paths, "/v2/chat"))


class ExampleDefaultsTests(unittest.TestCase):
    """config.example.json 必须与包内默认值保持一致。"""

    def test_example_matches_builtin_defaults(self):
        root = Path(__file__).resolve().parents[1]
        example = json.loads(
            (root / "config.example.json").read_text(encoding="utf-8")
        )
        proxy = ProxyConfig.from_mapping({}, base_dir=root)
        session = proxy.session

        self.assertEqual(proxy.upstream, example["upstream"].rstrip("/"))
        self.assertEqual(proxy.listen_host, example["listen_host"])
        self.assertEqual(proxy.listen_port, example["listen_port"])
        self.assertEqual(proxy.session.route_prefix, example["route_prefix"])
        self.assertEqual(proxy.session.home_url, example["home_url"])
        self.assertEqual(proxy.session.access_key, example["access_key"])
        self.assertEqual(
            proxy.session.capture_paths, tuple(example["capture_paths"])
        )
        self.assertEqual(proxy.backend_name, example["backend_name"])
        self.assertEqual(
            proxy.forward_client_ip, example["forward_client_ip"]
        )
        self.assertEqual(
            proxy.request_timeout_seconds,
            example["request_timeout_seconds"],
        )
        self.assertEqual(
            proxy.connect_timeout_seconds,
            example["connect_timeout_seconds"],
        )
        self.assertEqual(
            proxy.session.newapi_dsn, example["newapi"]["dsn"]
        )
        self.assertEqual(
            proxy.session.newapi_miss_ttl_seconds,
            example["newapi"]["miss_ttl_seconds"],
        )
        self.assertEqual(
            proxy.session.newapi_connect_timeout_seconds,
            example["newapi"]["connect_timeout_seconds"],
        )

        for key in (
            "dir",
            "max_request_bytes",
            "max_response_bytes",
            "max_capture_bytes",
            "queue_max_bytes",
            "session_window_seconds",
            "retention_days",
            "max_total_bytes",
            "auth_ttl_seconds",
            "open_files",
            "trust_proxy_headers",
            "backup_interval_seconds",
        ):
            self.assertEqual(getattr(session, key), example[key], key)

        # 示例配置显式启用 shm；代码默认不启用（直接写 dir）。
        self.assertEqual(session.shm_dir, "")
        self.assertEqual(example["shm_dir"], "/dev/shm/api-log-sessions")

        for key in ("enabled", "mode", "model", "endpoint", "key",
                    "timeout_seconds"):
            self.assertEqual(
                getattr(session.title, key), example["title"][key], key
            )

    def test_partial_title_override_keeps_defaults(self):
        cfg = SessionConfig.from_mapping(
            {
                "title": {
                    "mode": "fixed",
                    "model": "m",
                    "endpoint": "https://x/v1/chat/completions",
                }
            }
        )
        self.assertEqual(cfg.title.timeout_seconds, 30)
        self.assertTrue(cfg.title.enabled)
        self.assertEqual(cfg.title.key, "")


class ProxyConfigTests(unittest.TestCase):
    def test_defaults_are_usable_without_config(self):
        cfg = ProxyConfig.from_mapping({})
        self.assertEqual(cfg.upstream, "http://127.0.0.1:8002")
        self.assertEqual(cfg.session.home_url, "/")
        self.assertTrue(cfg.session.enabled)

    def test_flat_storage_and_access_key(self):
        cfg = ProxyConfig.from_mapping(
            {
                "upstream": "http://upstream.test",
                "access_key": "secret",
                "dir": "./data",
                "shm_dir": "/tmp/api-log",
                "title": {"mode": "auto"},
            }
        )
        self.assertTrue(cfg.session.enabled)
        self.assertEqual(cfg.session.dir, "./data")
        self.assertEqual(cfg.session.shm_dir, "/tmp/api-log")
        self.assertEqual(cfg.session.access_key, "secret")
        self.assertEqual(cfg.session.title.mode, "auto")

    def test_missing_access_key_is_anonymous(self):
        cfg = ProxyConfig.from_mapping({"upstream": "http://upstream.test"})
        self.assertEqual(cfg.session.access_key, "")


class PackagedExampleTests(unittest.TestCase):
    def test_packaged_example_matches_root(self):
        root = Path(__file__).resolve().parents[1] / "config.example.json"
        packaged = (
            Path(api_log.__file__).resolve().parent / "config.example.json"
        )
        self.assertEqual(
            packaged.read_text(encoding="utf-8"),
            root.read_text(encoding="utf-8"),
        )

    def test_print_example_config(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["--print-example-config"])
        data = json.loads(buf.getvalue())
        self.assertEqual(data["backend_name"], "upstream")
        self.assertIn("capture_paths", data)


if __name__ == "__main__":
    unittest.main()
