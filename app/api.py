"""API：注册/登录/登出 + 反代透传 + token 注入。"""

import asyncio
import os

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from . import db
from .config import settings
from .instances import manager

router = APIRouter()

COOKIE_NAME = "lsg_session"

# 网关共享 API key：环境变量优先，否则读 ~/.dsh/.credentials.yaml 的 refs
from app.config import load_shared_api_key

API_KEY = load_shared_api_key()


def _current_user(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    with db.db_session() as s:
        row = s.get(db.GatewaySession, token)
        if row is None:
            return None
        return s.get(db.User, row.user_id)


class AuthIn(BaseModel):
    username: str
    password: str


LOGIN_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<title>ls-gateway 登录</title><style>
body{font-family:system-ui,sans-serif;background:#f5f5f4;display:grid;place-items:center;height:100vh;margin:0}
.card{background:#fff;padding:2rem 2.5rem;border-radius:12px;border:1px solid #e7e5e4;min-width:320px}
h2{margin:0 0 1.5rem;font-size:18px}
input{display:block;width:100%;box-sizing:border-box;padding:8px 10px;margin:4px 0 12px;border:1px solid #d6d3d1;border-radius:6px}
button{width:100%;padding:9px;background:#18181b;color:#fff;border:0;border-radius:6px;cursor:pointer}
.msg{color:#b91c1c;font-size:13px;margin-bottom:8px;min-height:1em}
.toggle{font-size:12px;color:#57534e;text-align:center;margin-top:10px}
</style></head><body><div class="card">
<h2>ls-gateway</h2>
<div class="msg" id="msg"></div>
<form onsubmit="return go(event,'login')">
<input id="u" placeholder="用户名" required>
<input id="p" type="password" placeholder="密码" required>
<button>登录</button>
</form>
<div class="toggle" id="mode">没有账号？<a href="#" onclick="switchMode();return false">注册</a></div>
</div><script>
let mode='login';
function switchMode(){mode=mode==='login'?'register':'login';
 document.querySelector('h2').textContent=mode==='login'?'ls-gateway':'注册（首个账号为管理员）';
 document.querySelector('button').textContent=mode==='login'?'登录':'注册';
 document.getElementById('mode').innerHTML=mode==='login'?'没有账号？<a href="#" onclick="switchMode();return false">注册</a>':'已有账号？<a href="#" onclick="switchMode();return false">登录</a>';}
async function go(e,act){e.preventDefault();
 const r=await fetch('/api/'+mode,{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({username:u.value,password:p.value})});
 const j=await r.json();
 if(!r.ok){msg.textContent=j.detail||'失败';return false}
 location.href='/app';return false}
</script></body></html>"""


@router.get("/", response_class=HTMLResponse)
def index():
    return RedirectResponse("/login")


@router.get("/login", response_class=HTMLResponse)
def login_page():
    return LOGIN_PAGE


@router.post("/api/register")
def register(body: AuthIn):
    first = db.count_users() == 0
    try:
        db.create_user(body.username, body.password, is_admin=first)
    except ValueError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    return {"ok": True, "admin": first}


@router.post("/api/login")
def login(body: AuthIn):
    user = db.login(body.username, body.password)
    if user is None:
        return JSONResponse({"detail": "用户名或密码错误"}, status_code=401)
    token = db.new_session_token()
    with db.db_session() as s:
        s.add(db.GatewaySession(token=token, user_id=user.id))
        s.commit()
    resp = JSONResponse({"ok": True, "username": user.username})
    resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax", max_age=7 * 86400)
    return resp


@router.get("/api/logout")
def logout(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    if token:
        with db.db_session() as s:
            s.delete(s.get(db.GatewaySession, token)) if s.get(db.GatewaySession, token) else None
            s.commit()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE_NAME)
    return resp


@router.get("/app", response_class=HTMLResponse)
async def app_entry(request: Request):
    user = _current_user(request)
    if user is None:
        return RedirectResponse("/login")
    # 已登录：拉起/复用实例，重定向到 /u/<name>/
    inst = await manager.get_or_launch(user.username, API_KEY)
    return RedirectResponse(f"/u/{user.username}/?token={_token_of(inst)}")


def _token_of(inst) -> str:
    from .instances import TOKEN_RE
    m = TOKEN_RE.search(inst.token_url or "")
    return m.group(2) if m else (inst.token_url.rsplit("=", 1)[-1] if inst.token_url else "")
