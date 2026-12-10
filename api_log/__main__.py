"""命令行入口：独立运行透明代理。"""

import argparse
import json
import os
import sys
from pathlib import Path

from .config import ConfigError, ProxyConfig
from .proxy import create_app
from .restart import RESTART_GRACE_SECONDS, RestartController
from .version import __version__


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="api-log", description="api-log 透明代理")
    parser.add_argument(
        "-c",
        "--config",
        default="config.json",
        help="配置文件路径（可选；文件不存在时使用包内默认值）",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="覆盖配置中的 listen_host",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="覆盖配置中的 listen_port",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="显示版本号后退出",
    )
    parser.add_argument(
        "--print-example-config",
        action="store_true",
        help="输出包内示例配置后退出",
    )
    return parser.parse_args(argv)


def print_example_config():
    path = Path(__file__).resolve().parent / "config.example.json"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"读取示例配置失败：{exc}")
    sys.stdout.write(text if text.endswith("\n") else text + "\n")


def load_config(path):
    """读取配置文件；文件不存在时使用包内默认值。"""
    config_path = Path(path).expanduser().resolve()
    raw = {}
    if config_path.exists():
        try:
            with open(config_path, encoding="utf-8") as f:
                raw = json.load(f)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"配置文件不是合法 JSON：{exc}")
        except OSError as exc:
            raise SystemExit(f"配置文件读取失败：{exc}")
    try:
        return ProxyConfig.from_mapping(raw, base_dir=config_path.parent)
    except ConfigError as exc:
        raise SystemExit(f"配置错误：{exc}")


def _restart_argv():
    """返回重启后应执行的命令行，保留解释器参数、脚本参数与环境。"""
    orig = getattr(sys, "orig_argv", None)
    if orig and len(orig) > 1:
        return [sys.executable, *orig[1:]]
    # Python 3.8 没有 sys.orig_argv；用模块入口等价重建。
    return [sys.executable, "-m", "api_log", *sys.argv[1:]]


def run(cfg):
    """启动独立代理；收到页面重启请求时优雅退出并原样重新执行。"""
    import uvicorn

    restart = RestartController()
    app = create_app(cfg, restart=restart)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=cfg.listen_host,
            port=cfg.listen_port,
            timeout_graceful_shutdown=RESTART_GRACE_SECONDS,
        )
    )
    # 只有独立入口绑定 Server；集成部署不会走到这里。
    restart.bind(server)
    try:
        server.run()
    except KeyboardInterrupt:
        return
    if restart.requested and not server.force_exit:
        print("[api-log] restarting Python process", flush=True)
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, _restart_argv())


def main(argv=None):
    args = _parse_args(argv)
    if args.print_example_config:
        print_example_config()
        return
    cfg = load_config(args.config)
    if args.host:
        cfg.listen_host = args.host
    if args.port:
        cfg.listen_port = args.port
    run(cfg)


if __name__ == "__main__":
    main(sys.argv[1:])
