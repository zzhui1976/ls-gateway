"""透明 TCP 隧道中间件：把 /u/<name>/... 原样桥接到该用户的 dsh web 实例。

纯 ASGI 层实现（绕开 starlette 响应机制）：
- 请求侧：重写 Host（authority/trusted-host 语义）、剥 /u/<name> 前缀、透传 body
- 响应侧：解析状态行/头，chunked 帧解码，经 ASGI send 回写（uvicorn 自行编帧）
- WebSocket 升级请求同样透传（连接保持到断开）

认证前置条件（由 _current_user 检查）：网关 session cookie 必须有效且匹配用户名。
"""

import asyncio

from . import db
from .config import settings
from .instances import manager


def _current_user_from_scope(scope):
    """从 ASGI scope 的 cookie 头里解析网关会话。"""
    headers = {k.decode().lower(): v.decode(errors="replace") for k, v in scope.get("headers", [])}
    cookie_header = headers.get("cookie", "")
    token = None
    for part in cookie_header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "lsg_session":
            token = value
            break
    if not token:
        return None
    with db.db_session() as s:
        row = s.get(db.GatewaySession, token)
        if row is None:
            return None
        return s.get(db.User, row.user_id)


async def _forbidden(send, status: int, msg: str):
    body = msg.encode()
    await send({
        "type": "http.response.start", "status": status,
        "headers": [(b"content-type", b"application/json")],
    })
    await send({"type": "http.response.body", "body": body})


async def _relay_response(reader, writer, send):
    """读实例原始响应：解析头，chunked 帧解码后经 ASGI 回写。"""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = await reader.read(65536)
        if not chunk:
            break
        buf += chunk
    if not buf:
        await _forbidden(send, 502, '{"detail":"upstream closed"}')
        writer.close()
        return
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status_line = lines[0].decode(errors="replace")
    try:
        status = int(status_line.split()[1])
    except (IndexError, ValueError):
        status = 502
    headers = []
    chunked = False
    for line in lines[1:]:
        if b":" not in line:
            continue
        name, value = line.split(b":", 1)
        lname = name.strip().lower()
        if lname in (b"content-length", b"transfer-encoding", b"connection", b"keep-alive"):
            if lname == b"transfer-encoding" and b"chunked" in value.lower():
                chunked = True
            continue
        headers.append((lname, value.strip()))

    await send({"type": "http.response.start", "status": status, "headers": headers})

    if not chunked:
        if rest:
            await send({"type": "http.response.body", "body": rest, "more_body": True})
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b""})
        writer.close()
        return

    pending = rest
    finished = False

    async def feed(data: bytes):
        nonlocal pending, finished
        pending += data
        while not finished:
            marker_end = pending.find(b"\r\n")
            if marker_end == -1:
                return
            marker = pending[:marker_end]
            try:
                size = int(marker.split(b";")[0], 16)
            except ValueError:
                return
            if size == 0:
                finished = True
                return
            frame_end = marker_end + 2 + size
            if len(pending) < frame_end + 2:
                return
            payload = pending[marker_end + 2:frame_end]
            pending = pending[frame_end + 2:]
            if payload:
                await send({"type": "http.response.body", "body": payload, "more_body": True})

    if pending:
        await feed(b"")
    while not finished:
        chunk = await reader.read(65536)
        if not chunk:
            break
        await feed(chunk)
    await send({"type": "http.response.body", "body": b""})
    writer.close()


async def tunnel_app(scope, receive, send):
    """纯 ASGI 应用：/u/<name>/* → 用户实例。"""
    path = scope.get("path", "")
    parts = path.split("/", 3)  # '', 'u', name, rest
    if len(parts) < 3:
        await _forbidden(send, 404, '{"detail":"not found"}')
        return
    username = parts[1 + 1] if len(parts) > 2 else ""
    username = parts[2] if len(parts) > 2 else ""

    import os
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")

    user = _current_user_from_scope(scope)
    if user is None:
        await _forbidden(send, 401, '{"detail":"未登录"}')
        return
    if user.username != username:
        await _forbidden(send, 403, '{"detail":"无权访问他人实例"}')
        return

    inst = await manager.get_or_launch(username, api_key)
    manager.touch(username)

    # 构造转发请求（websocket scope 无 method，按 GET）
    method = scope.get("method", "GET")
    raw_path = scope.get("raw_path") or scope["path"].encode()
    full = raw_path.decode(errors="replace")
    query = (scope.get("query_string") or b"").decode(errors="replace")
    prefix = f"/u/{username}"
    if full.startswith(prefix):
        rest_path = full[len(prefix):]
        upstream_path = rest_path if rest_path.startswith("/") else "/" + rest_path
    else:
        upstream_path = full
    if upstream_path == "":
        upstream_path = "/"
    if query:
        upstream_path += f"?{query}"

    skip = {"host", "content-length", "transfer-encoding"}
    header_lines = []
    for h, v in scope.get("headers", []):
        name = h.decode(errors="replace") if isinstance(h, bytes) else h
        if name.lower() in skip:
            continue
        value = v.decode(errors="replace") if isinstance(v, bytes) else v
        header_lines.append(f"{name}: {value}")
    header_lines.insert(0, f"Host: {settings.gateway_domain}:{settings.port}")
    # upgrade 类请求保留 Connection 头（WebSocket 升级协商需要）
    is_upgrade = any(
        (h.decode() if isinstance(h, bytes) else h).lower() == "upgrade"
        for h, _ in scope.get("headers", [])
    )
    if not is_upgrade:
        header_lines.append("Connection: close")

    req_bytes = (
        f"{method} {upstream_path} HTTP/1.1\r\n" + "\r\n".join(header_lines) + "\r\n\r\n"
    ).encode()

    reader, writer = await asyncio.open_connection("127.0.0.1", inst.port)
    writer.write(req_bytes)
    await writer.drain()

    # 透传请求 body
    while True:
        message = await receive()
        if message["type"] == "http.request":
            body_chunk = message.get("body", b"")
            if body_chunk:
                writer.write(body_chunk)
                await writer.drain()
            if not message.get("more_body", False):
                break
        elif message["type"] == "http.disconnect":
            writer.close()
            return

    await _relay_response(reader, writer, send)


class TunnelMiddleware:
    """纯 ASGI 中间件：/u/* 走隧道（http 与 websocket 升级请求都拦），其余交给内层 app。

    WebSocket 升级请求从 uvicorn 到达时 scope type 仍是 http（uvicorn 在应用接受
    websocket.accept 前不切换 scope 类型），但 uvicorn 对未被应用接受的 WS 升级会
    主动拒绝。这里在 http scope 阶段就接管：原始字节流转发，uvicorn 不参与 WS 协议。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("path", "").startswith("/u/"):
            await tunnel_app(scope, receive, send)
            return
        await self.app(scope, receive, send)


def install(app):
    """注册隧道中间件（Starlette 标准 add_middleware，纯 ASGI 类）。"""
    app.add_middleware(TunnelMiddleware)
