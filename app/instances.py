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

        documents = (home / "Documents").resolve()
        block = (
            f"\n# ls-gateway-managed: 网关注入（勿手改，重启实例时自动维护）\n"
            f"- id: workspace-controller\n"
            f"  name: '@deepseek-ai/dsh-api-workspace-controller'\n"
            f"  config:\n"
            f"    documentsDirectory: {documents}\n"
        )
        patch_path.write_text(raw + block, encoding="utf-8")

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
        port = self._next_port()
        trusted = settings.gateway_domain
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
