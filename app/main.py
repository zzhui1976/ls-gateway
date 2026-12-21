"""ls-gateway：多用户会话隔离网关。

架构：注册/登录 → 按需拉起每用户一个 `dsh --profile web` 实例
（独立 DSH_HOME + 独立端口）→ 反代透传 → 空闲回收。
认证双栈：网关自己的 session cookie + dsh 实例的 token 注入。
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import db
from .api import router
from .instances import manager
from .tunnel import install as tunnel_install


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    await manager.start()
    yield
    await manager.stop()


app = FastAPI(title="ls-gateway", lifespan=lifespan)
app.include_router(router)

# /u/* 透明 TCP 隧道（纯 ASGI 层，支持 WebSocket 升级/流式）
tunnel_install(app)
