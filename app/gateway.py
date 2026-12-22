"""ls-gateway 前置裸 TCP 服务器。

单端口 8200 做所有路由：
- /u/<name>/* → 该用户的 dsh web 实例（纯字节隧道，WS/流式/chunked 原样透传）
- 其余（/api /login /app ...）→ 内部 FastAPI（127.0.0.1:8201）

每个连接处理一个请求：读请求头 → 认证/路由 → 改写（剥前缀、改 Host、加
Connection: close）→ 双向字节管道直到断开。WebSocket 升级请求不加
Connection: close，升级后整条连接变成双向管道。
"""

import asyncio
import os

from . import db
from .config import load_shared_api_key, settings
from .instances import manager

INTERNAL_HOST = "127.0.0.1"
INTERNAL_PORT = 8201


def _parse_head(data: bytes):
    """解析请求头首块。返回 (method, path_with_query, headers_dict, raw_lines)。"""
    text = data.decode("latin-1")
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    method, target = parts[0], parts[1] if len(parts) > 1 else "/"
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return method, target, headers, lines


def _cookie_value(headers: dict[str, str], name: str) -> str | None:
    for part in headers.get("cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


def _current_user(headers: dict[str, str]):
    token = _cookie_value(headers, "lsg_session")
    if not token:
        return None
    with db.db_session() as s:
        row = s.get(db.GatewaySession, token)
        if row is None:
            return None
        return s.get(db.User, row.user_id)


def _rewrite_head(method: str, target: str, header_lines: list[str], new_path: str, host: str) -> bytes:
    """构造转发请求头：替换请求行与 Host，保留 Content-Length（POST body 需要）。

    WebSocket 升级请求必须保留 Connection: Upgrade（Node 只有见到它才触发
    upgrade 事件，否则当普通 GET 处理 → mux 无 HTTP 路由 → 404）。
    非升级请求统一 Connection: close（前置网关按连接转发一个请求）。

    Origin 头改写为与 Host 相同的 authority：dsh 实例的 fence 要求
    Origin == Host（浏览器跨域防御），经代理时两者必须一起改。
    """
    out_lines = [f"{method} {new_path} HTTP/1.1"]
    is_upgrade = any(
        line.lower().startswith("upgrade:") and line.split(":", 1)[1].strip().lower() == "websocket"
        for line in header_lines
    )
    has_origin = any(line.lower().startswith("origin:") for line in header_lines)
    for line in header_lines[1:]:
        if not line:
            continue
        lower = line.lower()
        if lower.startswith("host:") or lower.startswith("origin:"):
            continue
        if lower.startswith("connection:"):
            # 升级请求保留原始 Connection 头（含 Upgrade token）
            if is_upgrade:
                out_lines.append(line)
            continue
        if lower.startswith("transfer-encoding:"):
            continue
        if lower.startswith("content-length:") and is_upgrade:
            continue
        out_lines.append(line)
    out_lines.insert(1, f"Host: {host}")
    if not is_upgrade:
        out_lines.append("Connection: close")
    if has_origin:
        # 浏览器请求带 Origin 时改写为代理 authority（与 Host 一致）
        out_lines.append(f"Origin: http://{host}")
    return ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")


async def _pipe(src_reader, dst_writer):
    try:
        while True:
            chunk = await src_reader.read(65536)
            if not chunk:
                break
            dst_writer.write(chunk)
            await dst_writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        pass
    finally:
        try:
            dst_writer.close()
        except Exception:
            pass


async def handle_client(client_reader, client_writer):
    try:
        # 1. 读到请求头结束
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = await client_reader.read(65536)
            if not chunk:
                client_writer.close()
                return
            head += chunk
        head_part, _, body_rest = head.partition(b"\r\n\r\n")
        method, target, headers, header_lines = _parse_head(head_part)

        # 2. 路由
        path_only = target.split("?", 1)[0]
        if path_only.startswith("/u/"):
            segs = path_only.split("/", 3)  # '', 'u', name, rest
            username = segs[2] if len(segs) > 2 else ""
            user = _current_user(headers)
            if user is None:
                client_writer.write(
                    b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 24\r\nConnection: close\r\n\r\n"
                    b'{"detail":"\xe6\x9c\xaa\xe7\x99\xbb\xe5\xbd\x95"}'
                )
                await client_writer.drain()
                client_writer.close()
                return
            if user.username != username:
                client_writer.write(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 34\r\nConnection: close\r\n\r\n"
                    b'{"detail":"\xe6\x97\xa0\xe6\x9d\x83\xe8\xae\xbf\xe9\x97\xae\xe4\xbb\x96\xe4\xba\xba\xe5\xae\x9e\xe4\xbe\x8b"}'
                )
                await client_writer.drain()
                client_writer.close()
                return

            api_key = load_shared_api_key()
            inst = await manager.get_or_launch(username, api_key)
            manager.touch(username)
            upstream_host, upstream_port = "127.0.0.1", inst.port
            upstream_host_header = f"{settings.gateway_domain}:{settings.port}"

            # 剥 /u/<name> 前缀
            prefix = f"/u/{username}"
            new_path = target[len(prefix):] if target.startswith(prefix) else target
            if not new_path.startswith("/"):
                new_path = "/" + new_path
            if new_path == "/?":
                new_path = "/?" + target.split("?", 1)[1] if "?" in target else "/"
            if new_path == "/":
                if "?" in target:
                    new_path = "/?" + target.split("?", 1)[1]
        else:
            # 网关自身 API → 内部 FastAPI
            upstream_host, upstream_port = INTERNAL_HOST, INTERNAL_PORT
            upstream_host_header = f"{INTERNAL_HOST}:{INTERNAL_PORT}"
            new_path = target

        # 3. 连上游，写改写后的请求头 + 首块 body
        try:
            up_reader, up_writer = await asyncio.open_connection(upstream_host, upstream_port)
        except OSError:
            client_writer.write(
                b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n"
                b"Content-Length: 15\r\nConnection: close\r\n\r\ntarget unreachable"
            )
            await client_writer.drain()
            client_writer.close()
            return

        if path_only.startswith("/u/"):
            fwd_head = _rewrite_head(method, target, header_lines, new_path, upstream_host_header)
        else:
            # 内部 API：仅改 Host，其余原样（保留 keep-alive 也行，但简化用 close）
            fwd_head = _rewrite_head(method, target, header_lines, new_path, upstream_host_header)

        up_writer.write(fwd_head)
        if body_rest:
            up_writer.write(body_rest)
        # 有请求体且未读满 content-length 时，继续读满再进入管道
        try:
            clen = int(headers.get("content-length", "0"))
        except ValueError:
            clen = 0
        while len(body_rest) < clen:
            need = clen - len(body_rest)
            chunk = await client_reader.read(min(need, 65536) or 65536)
            if not chunk:
                break
            body_rest += chunk
            up_writer.write(chunk)
        await up_writer.drain()

        # 4. 响应头嗅探：浏览器导航请求（GET + Accept: text/html）收到实例 401
        #    （dsh cookie 缺失/过期 → dsh 会渲染自己的匿名登录页，网关场景无解）
        #    时改为 302 → /app，由 /app 自动重新注入 token 换新 cookie。
        #    其余情况照常透传（XHR/API 401 保持原样，浏览器自行处理）。
        if path_only.startswith("/u/"):
            wants_html = "text/html" in headers.get("accept", "")
            if method == "GET" and wants_html:
                resp_head = b""
                while b"\r\n\r\n" not in resp_head:
                    chunk = await up_reader.read(65536)
                    if not chunk:
                        break
                    resp_head += chunk
                status = resp_head.split(b" ", 2)[1] if b" " in resp_head else b""
                if status == b"401":
                    client_writer.write(
                        b"HTTP/1.1 302 Found\r\nLocation: /app\r\n"
                        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await client_writer.drain()
                    client_writer.close()
                    up_writer.close()
                    return
                # 非 401：把已读的响应字节先发回客户端，再进管道
                client_writer.write(resp_head)
                await client_writer.drain()

        # 5. 双向管道：client ↔ upstream（WS 帧/请求 body/响应都走这里）
        t1 = asyncio.create_task(_pipe(client_reader, up_writer))
        t2 = asyncio.create_task(_pipe(up_reader, client_writer))
        await asyncio.gather(t1, t2, return_exceptions=True)
    except (ConnectionResetError, BrokenPipeError):
        pass
    except Exception as e:
        print(f"gateway error: {type(e).__name__} {e}")
    finally:
        try:
            client_writer.close()
        except Exception:
            pass


async def start_front_server():
    server = await asyncio.start_server(handle_client, settings.host, settings.port)
    print(f"ls-gateway front tcp server on http://{settings.host}:{settings.port}")
    return server
