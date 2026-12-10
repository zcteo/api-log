import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api_log
from api_log.__main__ import _restart_argv, main, run
from api_log.config import (
    DEFAULT_CAPTURE_PATHS,
    ConfigError,
    ProxyConfig,
    SessionConfig,
    TitleConfig,
    default_data_dir,
    default_sessions_dir,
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
    """包内 config.example.json 必须与代码默认值保持一致。"""

    def test_example_matches_builtin_defaults(self):
        root = Path(__file__).resolve().parents[1]
        example = json.loads(
            (
                Path(api_log.__file__).resolve().parent
                / "config.example.json"
            ).read_text(encoding="utf-8")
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
            "runtime_dir",
            "backup_interval_seconds",
        ):
            self.assertEqual(getattr(session, key), example[key], key)

        # 示例里的 dir 留空，表示使用平台默认数据目录。
        self.assertEqual(example["dir"], "")
        self.assertEqual(session.dir, default_sessions_dir())
        self.assertEqual(example["runtime_dir"], "")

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


class DefaultDirectoryTests(unittest.TestCase):
    def test_default_dir_is_absolute_user_data_dir(self):
        expected = Path(default_sessions_dir())
        cfg = SessionConfig.from_mapping({})
        self.assertTrue(Path(cfg.dir).is_absolute())
        self.assertEqual(Path(cfg.dir), expected)
        self.assertEqual(expected.parent.name, "api-log")
        self.assertEqual(expected.name, "sessions")
        self.assertNotIn("site-packages", cfg.dir)

    def test_empty_or_null_dir_uses_default(self):
        for value in ("", "  ", None):
            cfg = SessionConfig.from_mapping({"dir": value})
            self.assertEqual(Path(cfg.dir), Path(default_sessions_dir()))

    def test_api_log_data_dir_override(self):
        old = os.environ.get("API_LOG_DATA_DIR")
        os.environ["API_LOG_DATA_DIR"] = "/tmp/api-log-data"
        try:
            cfg = SessionConfig.from_mapping({})
            expected = Path("/tmp/api-log-data/sessions")
            self.assertEqual(Path(cfg.dir), expected)
            self.assertEqual(Path(default_sessions_dir()), expected)
        finally:
            if old is None:
                del os.environ["API_LOG_DATA_DIR"]
            else:
                os.environ["API_LOG_DATA_DIR"] = old

    @unittest.skipIf(
        os.name == "nt" or sys.platform == "darwin",
        "XDG 仅适用于 Linux/其他 POSIX 平台",
    )
    def test_xdg_data_home_is_used_on_linux(self):
        old_xdg = os.environ.get("XDG_DATA_HOME")
        old_override = os.environ.get("API_LOG_DATA_DIR")
        os.environ.pop("API_LOG_DATA_DIR", None)
        os.environ["XDG_DATA_HOME"] = "/tmp/xdg-data"
        try:
            cfg = SessionConfig.from_mapping({})
            self.assertEqual(
                Path(cfg.dir), Path("/tmp/xdg-data/api-log/sessions")
            )
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_DATA_HOME", None)
            else:
                os.environ["XDG_DATA_HOME"] = old_xdg
            if old_override is not None:
                os.environ["API_LOG_DATA_DIR"] = old_override

    def test_tilde_and_env_are_expanded(self):
        os.environ["API_LOG_TEST_DIR"] = "/tmp/api-log-test"
        try:
            cfg = SessionConfig.from_mapping(
                {
                    "dir": "${API_LOG_TEST_DIR}/sessions",
                    "runtime_dir": "~/api-log-shm",
                }
            )
        finally:
            del os.environ["API_LOG_TEST_DIR"]
        self.assertEqual(cfg.dir, "/tmp/api-log-test/sessions")
        self.assertEqual(
            cfg.runtime_dir, os.path.expanduser("~/api-log-shm")
        )

    def test_relative_dir_stays_relative(self):
        cfg = SessionConfig.from_mapping({"dir": "./data"})
        self.assertEqual(cfg.dir, "./data")


class SessionConfigFromMappingTests(unittest.TestCase):
    def test_parses_only_the_given_mapping(self):
        cfg = SessionConfig.from_mapping(
            {"enabled": False, "access_key": "k", "dir": "./data"}
        )
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.access_key, "k")
        self.assertEqual(cfg.dir, "./data")
        self.assertIsNone(cfg.base_dir)

    def test_host_fields_can_be_assigned_after_parse(self):
        cfg = SessionConfig.from_mapping({})
        cfg.access_key = "secret"
        cfg.base_dir = "/srv/app"
        self.assertEqual(cfg.access_key, "secret")
        self.assertEqual(cfg.base_dir, "/srv/app")


class ProxyConfigTests(unittest.TestCase):
    def test_defaults_are_usable_without_config(self):
        cfg = ProxyConfig.from_mapping({})
        self.assertEqual(cfg.upstream, "http://127.0.0.1:8002")
        self.assertEqual(cfg.session.home_url, "/")
        self.assertTrue(cfg.session.enabled)

    def test_standalone_is_always_enabled(self):
        cfg = ProxyConfig.from_mapping({"enabled": False})
        self.assertTrue(cfg.session.enabled)

    def test_flat_storage_and_access_key(self):
        cfg = ProxyConfig.from_mapping(
            {
                "upstream": "http://upstream.test",
                "access_key": "secret",
                "dir": "./data",
                "runtime_dir": "/tmp/api-log",
                "title": {"mode": "auto"},
            }
        )
        self.assertTrue(cfg.session.enabled)
        self.assertEqual(cfg.session.dir, "./data")
        self.assertEqual(cfg.session.runtime_dir, "/tmp/api-log")
        self.assertEqual(cfg.session.access_key, "secret")
        self.assertEqual(cfg.session.title.mode, "auto")

    def test_missing_access_key_is_anonymous(self):
        cfg = ProxyConfig.from_mapping({"upstream": "http://upstream.test"})
        self.assertEqual(cfg.session.access_key, "")


class RestartEntrypointTests(unittest.TestCase):
    def test_restart_argv_uses_original_interpreter_and_arguments(self):
        original = ["/usr/bin/python3", "-u", "-m", "api_log", "--config", "x"]
        with mock.patch.object(sys, "orig_argv", original):
            self.assertEqual(
                _restart_argv(),
                [sys.executable, "-u", "-m", "api_log", "--config", "x"],
            )

    def test_restart_argv_falls_back_for_python_38(self):
        with mock.patch.object(sys, "orig_argv", None, create=True), \
                mock.patch.object(sys, "argv", ["api-log", "--port", "9000"]):
            self.assertEqual(
                _restart_argv(),
                [sys.executable, "-m", "api_log", "--port", "9000"],
            )

    def test_run_reexecs_only_after_restart_requested(self):
        controller = SimpleNamespace(
            requested=False,
            bind=lambda server: None,
        )

        class FakeServer:
            def __init__(self, config):
                self.config = config
                self.force_exit = False

            def run(self):
                controller.requested = True

        cfg = SimpleNamespace(listen_host="127.0.0.1", listen_port=8001)
        with mock.patch(
            "api_log.__main__.RestartController", return_value=controller
        ), mock.patch("uvicorn.Server", FakeServer), mock.patch(
            "uvicorn.Config"
        ), mock.patch(
            "api_log.__main__.create_app", return_value=object()
        ), mock.patch(
            "api_log.__main__._restart_argv",
            return_value=["python3", "-m", "api_log"],
        ), mock.patch(
            "api_log.__main__.os.execv"
        ) as execv:
            run(cfg)
        execv.assert_called_once_with(
            sys.executable, ["python3", "-m", "api_log"]
        )

    def test_integrated_style_exit_does_not_reexec(self):
        controller = SimpleNamespace(
            requested=False,
            bind=lambda server: None,
        )

        class FakeServer:
            def __init__(self, config):
                self.force_exit = False

            def run(self):
                pass

        cfg = SimpleNamespace(listen_host="127.0.0.1", listen_port=8001)
        with mock.patch(
            "api_log.__main__.RestartController", return_value=controller
        ), mock.patch("uvicorn.Server", FakeServer), mock.patch(
            "uvicorn.Config"
        ), mock.patch(
            "api_log.__main__.create_app", return_value=object()
        ), mock.patch("api_log.__main__.os.execv") as execv:
            run(cfg)
        execv.assert_not_called()


class VersionFlagTests(unittest.TestCase):
    def test_version_flag(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as ctx:
            main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(buf.getvalue().strip(), f"api-log {api_log.__version__}")


class PackagedExampleTests(unittest.TestCase):
    def test_print_example_config(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["--print-example-config"])
        data = json.loads(buf.getvalue())
        self.assertEqual(data["backend_name"], "upstream")
        self.assertIn("capture_paths", data)


if __name__ == "__main__":
    unittest.main()
