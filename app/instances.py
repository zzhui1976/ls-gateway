"""每用户一个 dsh web 实例的生命周期管理。

拉起：DSH_HOME=<data>/users/<name>，--trusted-host 网关域名，
端口从池里分配。stdout 解析 token URL 存内存。
回收：空闲超时杀进程；DSH_HOME 保留（会话持久化）。
"""

import asyncio
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import settings

TOKEN_RE = re.compile(r"dsh web: (https?://\S+/\?token=(\S+))")


@dataclass
class Instance:
    username: str
    port: int
    process: asyncio.subprocess.Process
    token_url: str = ""
    started_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    ready: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class InstanceManager:
    def __init__(self) -> None:
        self._instances: dict[str, Instance] = {}
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None

    async def start(self) -> None:
        self._reaper = asyncio.create_task(self._reap_loop())

    async def stop(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        for inst in list(self._instances.values()):
            inst.process.terminate()
        self._instances.clear()

    def _user_home(self, username: str) -> Path:
        return settings.data_dir / "users" / username

    PATCH_MARKER = "ls-gateway-managed"

    def _ensure_profile_patch(self, home: Path) -> None:
        """给用户的 web profile 注入网关管理的配置覆盖。

        workspace-controller.documentsDirectory 指到用户专属目录，让
        默认工作区（Documents/deepseek-harness/default-workspace）落在
        服务器上该用户的目录，而不是宿主账号 ~/Documents。

        幂等：标记块已存在则先剥掉再追加（保留用户自己的其他 patch 条目）。
        """
        import re as _re

        profile_dir = home / "profiles" / "web"
        profile_dir.mkdir(parents=True, exist_ok=True)
        patch_path = profile_dir / "cordis.patch.yml"
        raw = patch_path.read_text(encoding="utf-8") if patch_path.is_file() else ""

        # 剥掉旧的托管块（从标记注释到下一个顶级 '- ' 之间）
        pattern = _re.compile(
            r"\n?# ls-gateway-managed.*?(?=\n- id:|\Z)", _re.DOTALL
        )
        raw = pattern.sub("", raw).rstrip() + "\n"

        # 容器模式下 DSH_HOME 挂在容器 /dsh-home，documentsDirectory
        # 必须写容器内视角的路径，否则 dsh 在容器里找不到目录
        if settings.containerized:
            documents = "/dsh-home/Documents"
        else:
            documents = (home / "Documents").resolve()
        block = (
            f"\n# ls-gateway-managed: 网关注入（勿手改，重启实例时自动维护）\n"
            f"- id: workspace-controller\n"
            f"  name: '@deepseek-ai/dsh-api-workspace-controller'\n"
            f"  config:\n"
            f"    documentsDirectory: {documents}\n"
        )
        patch_path.write_text(raw + block, encoding="utf-8")

    def _migrate_workspace_paths(self, home: Path) -> None:
        """容器形态下把工作区注册表里的宿主路径翻译成容器路径。

        storages/workspace.json 的 workspaces.path、session_projcache 的
        cwd、sessions/ 的按-cwd-分目录名——三处都存了注册时的绝对路径。
        本地形态写的宿主路径（.data/users/<name>/...），容器里必须翻译
        成 /dsh-home/...，否则 resume/新建会话时解析失败（「a parent
        path segment is not a directory」）。反向（容器→本地）同样翻译。
        幂等：已是目标前缀的路径/目录不动。
        """
        import json

        reg = home / "storages" / "workspace.json"
        host_prefix = str(home) + "/"
        ctr_prefix = "/dsh-home/"
        if settings.containerized:
            src, dst = host_prefix, ctr_prefix
        else:
            src, dst = ctr_prefix, host_prefix
        changed = False

        def translate(path: str) -> str:
            nonlocal changed
            if path.startswith(src):
                changed = True
                return dst + path[len(src):]
            return path

        if reg.is_file():
            try:
                data = json.loads(reg.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                data = None
            if data is not None:
                tables = data.get("tables") or {}
                for ws in (tables.get("workspaces") or {}).values():
                    if isinstance(ws.get("path"), str):
                        ws["path"] = translate(ws["path"])
                if changed:
                    reg.write_text(
                        json.dumps(data, indent=2), encoding="utf-8"
                    )

        # 会话级 projcache 同样存绝对路径（record.identity.cwd、
        # record.rows.workingDirectory.val 等，结构可能演化），递归翻译
        proj = home / "storages" / "session_projcache" / "sessions"
        if proj.is_dir():
            for f in proj.glob("session-*.json"):
                try:
                    d = json.loads(f.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    continue

                def walk2(obj):
                    if isinstance(obj, dict):
                        for k, v in list(obj.items()):
                            if isinstance(v, str) and v.startswith(src):
                                obj[k] = translate(v)
                            else:
                                walk2(v)
                    elif isinstance(obj, list):
                        for x in obj:
                            walk2(x)

                walk2(d)
                f.write_text(json.dumps(d, indent=2), encoding="utf-8")

        # 会话存储目录（sessions/--<encoded-cwd>--/）不做改名迁移：
        # zstd 日志 header 里存了注册时的绝对 cwd（assertStoredIdentity
        # 校验 id+cwd 一致），目录改名会让 dsh 判定日志 corrupt。老会话
        # 保留原目录（本地↔容器切换后不可 resume，dsh 设计约束，与
        # spikes/sdk_docker_test.py 结论一致），新会话按当前形态的 cwd
        # 落新目录。workspace.json / projcache 的翻译只保证 UI 列表
        # 正常、新会话创建正常。

    def _next_port(self) -> int:
        used = {i.port for i in self._instances.values()}
        port = settings.instance_base_port
        while port in used:
            port += 1
        return port

    async def get_or_launch(self, username: str, api_key: str) -> Instance:
        async with self._lock:
            inst = self._instances.get(username)
            if inst and inst.process.returncode is None:
                inst.last_used = time.time()
                return inst
            inst = await self._launch(username, api_key)
            return inst

    async def _launch(self, username: str, api_key: str) -> Instance:
        home = self._user_home(username).resolve()
        home.mkdir(parents=True, exist_ok=True)
        self._ensure_profile_patch(home)
        self._migrate_workspace_paths(home)
        port = self._next_port()
        trusted = settings.gateway_domain
        if settings.containerized:
            return await self._launch_container(username, api_key, home, port, trusted)
        env = {
            "DSH_HOME": str(home),
            "DEEPSEEK_API_KEY": api_key,
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(home),
        }
        # 先直接探测 dsh 报错（进程可能瞬间退出）
        proc = await asyncio.create_subprocess_exec(
            str(settings.dsh_bin), "web",
            "--host", "127.0.0.1", "--port", str(port),
            "--no-open",
            "--trusted-host", trusted,
            "--public-url", f"http://{trusted}:{settings.port}/u/{username}/",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
        )
        return await self._await_ready(username, port, proc)

    async def _launch_container(
        self, username: str, api_key: str, home: Path, port: int, trusted: str
    ) -> Instance:
        """容器形态：dsh web 跑在 ls-sandbox 容器里。

        - DSH_HOME/HOME 都是容器内路径 /dsh-home，volume 挂宿主
          .data/users/<name>——数据持久化与本地形态同一路径，回收重拉
          /形态切换后老会话仍可 resume（前提是路径语义一致）。
        - -p 端口映射回宿主 127.0.0.1，网关隧道/cookie 自愈逻辑零改动。
        - 普通 bridge 网络：容器要出网调模型 API（--internal 会断）。
        - 资源限额（memory/cpus/pids）防多用户互相抢占。
        - --host 绑容器 eth0 的具体 IP（dsh 拒绝 wildcard 0.0.0.0，这是
          它的 RCE 防护设计）：entrypoint 换 sh，先 hostname -i 再 exec dsh。
        """
        # 注意 --entrypoint sh 后镜像原 ENTRYPOINT(dsh) 被绕过，cmd 首词
        # 必须是 sh 的 -c 脚本，dsh 得写全路径 /usr/local/bin/dsh
        cmd = (
            f"exec /usr/local/bin/dsh web "
            f"--host $(hostname -i) --port {port} "
            f"--no-open "
            f"--trusted-host {trusted} "
            f"--public-url 'http://{trusted}:{settings.port}/u/{username}/'"
        )
        argv = [
            "docker", "run", "-i", "--rm",
            "--name", f"lsg-{username}",
            "-p", f"127.0.0.1:{port}:{port}",
            "--network", "bridge",
            "--memory", settings.container_memory,
            "--cpus", str(settings.container_cpus),
            "--pids-limit", str(settings.container_pids_limit),
            "-v", f"{home}:/dsh-home",
            # Docker Desktop 的 gRPC-FUSE 文件共享会把宿主 home 映射进
            # 容器（/Users/zhangzhihui 可读）——多用户场景等于把所有用户
            # 数据暴露给每个 agent。用 /dev/null 掩蔽 /Users（实测有效：
            # 掩蔽后 /Users 成空文件，无法穿越）。
            "-v", "/dev/null:/Users",
            "-e", "DSH_HOME=/dsh-home",
            "-e", "HOME=/dsh-home",
            "-e", f"DEEPSEEK_API_KEY={api_key}",
            "--entrypoint", "sh", settings.container_image,
            "-c", cmd,
        ]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
        )
        return await self._await_ready(username, port, proc)

    async def _await_ready(self, username: str, port: int, proc) -> Instance:
        inst = Instance(username=username, port=port, process=proc)
        self._instances[username] = inst

        # 读 stdout 直到 token URL 出现（或进程死掉）
        reader_task = asyncio.create_task(self._read_token(inst))
        try:
            await asyncio.wait_for(inst.ready.wait(), timeout=45)
        except asyncio.TimeoutError:
            reader_task.cancel()
            await asyncio.sleep(0)
            raise RuntimeError(
                f"dsh web 启动超时（{username}, rc={proc.returncode}, "
                f"out={inst.token_url or '未捕获输出'}）"
            )
        return inst

    async def _read_token(self, inst: Instance) -> None:
        assert inst.process.stdout is not None
        captured: list[str] = []
        try:
            while True:
                line = await inst.process.stdout.readline()
                if not line:
                    break
                text = line.decode(errors="replace")
                captured.append(text.strip())
                m = TOKEN_RE.search(text)
                if m:
                    inst.token_url = m.group(1)
                    inst.ready.set()
                    return
        finally:
            if not inst.token_url:
                # 进程退出也没吐 token：把捕获的输出塞进 token_url 字段用于诊断
                inst.token_url = "STDOUT: " + " | ".join(captured[-5:]) if captured else "(无输出)"
                inst.ready.set()  # 让等待方解开，随后 _launch 的超时/调用方会看到异常状态

    def peek_token(self, username: str) -> str | None:
        inst = self._instances.get(username)
        return inst.token_url if inst else None

    def touch(self, username: str) -> None:
        inst = self._instances.get(username)
        if inst:
            inst.last_used = time.time()

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.time()
            dead: list[Instance] = []
            for inst in list(self._instances.values()):
                if inst.process.returncode is not None:
                    dead.append(inst)
                    continue
                if now - inst.last_used > settings.idle_timeout_seconds:
                    inst.process.terminate()
                    dead.append(inst)
            for inst in dead:
                self._instances.pop(inst.username, None)


manager = InstanceManager()
