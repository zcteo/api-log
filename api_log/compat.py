"""Python 3.8 兼容辅助。

``asyncio.to_thread`` 是 Python 3.9 才有的 API；这里在 3.8 上用
``run_in_executor`` 提供等价实现。
"""

import asyncio
import functools
import sys

if sys.version_info >= (3, 9):
    to_thread = asyncio.to_thread
else:

    async def to_thread(func, *args, **kwargs):
        loop = asyncio.get_running_loop()
        call = functools.partial(func, *args, **kwargs)
        return await loop.run_in_executor(None, call)
