"""独立部署时的进程内重启控制。

只有 ``python -m api_log`` / ``api-log`` 命令行入口会创建并绑定
``RestartController``；作为包集成到宿主时不会绑定 Server，因此页面上的
重启入口始终不可用，也不会意外重启宿主进程。
"""

from uuid import uuid4

# 重启时等待进行中请求结束的最长时间，与命令行入口的优雅退出时间一致。
RESTART_GRACE_SECONDS = 30


class RestartController:
    """持有 Uvicorn Server，并在收到重启请求后通知其退出。"""

    def __init__(self):
        self.server = None
        self.boot_id = uuid4().hex
        self.requested = False

    @property
    def enabled(self):
        """只有独立入口显式绑定 Server 后才允许重启。"""
        return self.server is not None

    def bind(self, server):
        """由命令行入口在启动 Uvicorn 前调用；集成部署不要调用。"""
        self.server = server
        return self

    async def stop_server(self):
        # 作为响应的后台任务执行：响应体已发出后才通知 Uvicorn 退出。
        self.server.should_exit = True
