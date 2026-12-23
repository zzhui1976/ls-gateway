# ls-gateway

多用户 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)（dsh）会话隔离网关：一台服务器上，让每个用户拥有自己独立、持久、互相隔离的 dsh web 实例，共用一个入口端口。

**形态**：单进程 Python 网关（裸 TCP 前置 + 内部 FastAPI），dsh 本体**零改动**，实例可选宿主机直跑或容器化运行（`LSG_CONTAINERIZED`），两形态共存、其余代码零改动。

## 架构

```text
浏览器
  │  http://<host>:8200
  ▼
┌────────────────────────── ls-gateway :8200 ──────────────────────────┐
│  裸 TCP 前置服务器（app/gateway.py，纯字节路由）                        │
│    /u/<name>/*  ──字节隧道──▶  用户 dsh web 实例（127.0.0.1:1830x）   │
│    其余         ──转发──▶     内部 FastAPI :8201（注册/登录/app）     │
└──────────────────────────────────────────────────────────────────────┘
                                          │ 每用户一个实例
                     ┌────────────────────┴────────────────────┐
                     │ 本地形态：宿主机 dsh 进程                  │
                     │ 容器形态：docker ls-sandbox 容器            │
                     │ DSH_HOME=.data/users/<name>（数据持久化）  │
                     └───────────────────────────────────────────┘
```

- **入口**：`GET /login`（注册/登录）、`GET /app`（拉起或复用本用户实例并 307 注入 token）。
- **隧道**：`/u/<name>/*` 剥前缀后透传到用户实例，Host/Origin 改写，WebSocket 升级请求保留 `Connection: Upgrade`。
- **认证双栈**：网关自己的 `lsg_session` cookie（网关层鉴权）+ dsh 实例的 authority cookie（token 登录换发）。dsh cookie 失效时导航请求自动 302 回 `/app` 自愈。
- **生命周期**：实例按需拉起，空闲（默认 15 分钟）自动回收进程/容器；`DSH_HOME` 落盘保留，回收后再访问自动重拉，会话/工作区数据无损。
- **共享 API key**：网关自动注入 `DEEPSEEK_API_KEY`（环境变量优先，否则读 `~/.dsh/.credentials.yaml` 的 `refs.DEEPSEEK_API_KEY`）；用户在实例内自配凭据时优先生效（dsh 凭据优先级 file > env）。

## 快速开始

### 前置

- Python ≥ 3.12，能访问 Docker（容器形态）或不需 Docker（本地形态）
- 一份 DeepSeek API key（环境变量 `DEEPSEEK_API_KEY`，或 `~/.dsh/.credentials.yaml`）

### 安装

```bash
git clone https://github.com/zzhui1976/ls-gateway.git
cd ls-gateway
python3 -m venv .venv
.venv/bin/pip install -e .
# dsh 运行时由 deepseek-harness-sdk 的 runtime wheel 提供（.venv/bin/dsh），无需 Node
```

### 运行（本地形态，开发用）

```bash
.venv/bin/python -m app
```

### 运行（容器形态，生产用）

```bash
# 构建沙箱镜像（每用户一容器）
docker build -t ls-sandbox:latest - < docker/Dockerfile

LSG_CONTAINERIZED=true .venv/bin/python -m app
```

打开 `http://127.0.0.1:8200/login`，注册首个账号（自动成为管理员）→ 登录 → 进入 `/app` 即可使用。

## 配置

全部环境变量（前缀 `LSG_`），见 `app/config.py`：

| 变量 | 默认 | 说明 |
|---|---|---|
| `LSG_HOST` / `LSG_PORT` | `127.0.0.1` / `8200` | 网关监听地址/端口 |
| `LSG_DATA_DIR` | `.data` | 数据根目录（用户 DSH_HOME、SQLite） |
| `LSG_GATEWAY_DOMAIN` | `ls-gateway.local` | 对外域名（trusted-host/Host 改写/Origin 改写用；非 loopback 值让 dsh 用 in-app 目录浏览器选工作区） |
| `LSG_INSTANCE_BASE_PORT` | `18300` | 实例端口池起点 |
| `LSG_IDLE_TIMEOUT_SECONDS` | `900` | 实例空闲回收阈值 |
| `LSG_CONTAINERIZED` | `false` | 容器形态开关 |
| `LSG_CONTAINER_IMAGE` | `ls-sandbox:latest` | 沙箱镜像 |
| `LSG_CONTAINER_MEMORY` / `LSG_CONTAINER_CPUS` / `LSG_CONTAINER_PIDS_LIMIT` | `2g` / `2.0` / `512` | 每用户容器资源限额 |

`DEEPSEEK_API_KEY` 环境变量优先于 `~/.dsh/.credentials.yaml` 文件。

## 项目结构

```text
app/
  __main__.py   # 入口：裸 TCP 前置服务器 + 内部 FastAPI(:8201)
  gateway.py    # TCP 前置：请求头解析/改写、字节隧道、401 自愈
  tunnel.py     # /u/<name> 纯 ASGI 层隧道（含 WebSocket）
  instances.py  # 每用户实例生命周期（拉起/回收/容器化/路径迁移）
  api.py        # 注册/登录/app 路由
  db.py         # SQLite（用户/网关会话）
  config.py     # 配置（LSG_* 环境变量）
docker/Dockerfile  # ls-sandbox 沙箱镜像
```

## 容器形态要点（实现者须知）

- dsh 拒绝绑定 `0.0.0.0`（RCE 防护）：容器 entrypoint 改 `sh`，先 `hostname -i` 取容器 IP 再 `exec dsh` 绑具体地址。
- Docker Desktop 的 gRPC-FUSE 会把宿主 home 映射进容器：必须 `-v /dev/null:/Users` 掩蔽，实测不可穿越。Linux 生产无此问题。
- 数据落宿主 `.data/users/<name>` 挂载为容器 `/dsh-home`；本地↔容器切换时 `workspace.json`/`session_projcache` 内的绝对路径自动双向翻译。
- **会话目录不迁移**：dsh 会话日志（zstd header）存注册时的绝对 cwd，目录改名即判定 corrupt——切换形态后老会话不可 resume 是 dsh 的设计约束，选定部署形态后不再切换即可。

## 局限与路线

- 单机单进程；水平扩展（多网关/实例调度）未做。
- 用户工作区默认落服务器用户目录；无每用户磁盘配额（可叠 Docker volume 限额）。
- 无 HTTPS 终结（建议前置 Nginx/Caddy）。

## License

MIT
