"""命令行入口：独立运行透明代理。"""

import argparse
import json
import sys
from pathlib import Path

from .config import ConfigError, ProxyConfig
from .proxy import create_app


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="api-log 透明代理")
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

    import uvicorn

    app = create_app(cfg)
    uvicorn.run(
        app,
        host=cfg.listen_host,
        port=cfg.listen_port,
        timeout_graceful_shutdown=30,
    )


if __name__ == "__main__":
    main(sys.argv[1:])
