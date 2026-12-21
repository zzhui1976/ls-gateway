"""ls-gateway 入口：裸 TCP 前置服务器 + 内部 FastAPI。

前置 TCP（:8200）路由：
- /u/<name>/* → dsh web 实例（纯字节隧道，WS 天然支持）
- 其余 → 内部 FastAPI（:8201，注册/登录/app 入口）
"""

import asyncio
import os
import threading

import uvicorn
from fastapi import FastAPI

from . import db
from .api import router
from .gateway import start_front_server
from .instances import manager


def _run_internal_api():
    """内部 FastAPI 跑在 8201（仅前置服务器可访问）。"""
    internal = FastAPI(title="ls-gateway-internal")
    internal.include_router(router)
    uvicorn.run(internal, host="127.0.0.1", port=8201, log_level="warning", access_log=False)


async def main():
    db.init()
    await manager.start()

    # 内部 API 线程
    api_thread = threading.Thread(target=_run_internal_api, daemon=True)
    api_thread.start()
    await asyncio.sleep(0.5)

    # 前置 TCP 服务器（事件循环共享给实例管理器）
    server = await start_front_server()
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
