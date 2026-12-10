"""一次请求的采集上下文。

只保存在内存中，用于标题生成时复用当前会话的模型、请求路径、上游地址
与鉴权头；这些字段刻意不写入 SQLite，避免把 API key 持久化到磁盘。
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CaptureContext:
    upstream_url: str = ""
    headers: dict = field(default_factory=dict)
    model: str = ""
    path: str = ""
    query: str = ""
