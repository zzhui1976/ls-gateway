"""ls-gateway 配置。"""

import os
from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # 网关自身
    host: str = "127.0.0.1"
    port: int = 8200
    data_dir: Path = Path(".data")

    # dsh 可执行文件（ls-gateway 自己的 venv，自带 runtime wheel）
    dsh_bin: Path = Path(__file__).resolve().parent.parent / ".venv" / "bin" / "dsh"

    # 用户实例池
    instance_base_port: int = 18300
    # trusted-host 值 = Host 头去掉端口。非 loopback：dsh 的 directory-picker
    # auto 解析器把 trustedHosts 含远端 authority 视为「远程用户」→ 选
    # browse（in-app 目录浏览器，起始=用户 HOME，可新建文件夹输入项目名），
    # 而不是 native（OS 对话框，服务器上无法弹出）。
    gateway_domain: str = "ls-gateway.local"
    idle_timeout_seconds: int = 900  # 15 分钟无访问回收
    # 共享 API key 的来源文件（refs.DEEPSEEK_API_KEY），环境变量优先于文件
    shared_credentials_file: Path = Path.home() / ".dsh" / ".credentials.yaml"
    # 容器化运行开关：true 时实例在 ls-sandbox 容器里跑（生产形态），
    # false 时 dsh 直跑宿主机（开发形态）。两形态共存，其余代码零改动。
    containerized: bool = False
    # 容器镜像与资源限额（containerized=true 时生效）
    container_image: str = "ls-sandbox:latest"
    container_memory: str = "2g"
    container_cpus: float = 2.0
    container_pids_limit: int = 512

    class Config:
        env_prefix = "LSG_"


settings = Settings()


def load_shared_api_key() -> str:
    """读共享 DeepSeek API key：环境变量 DEEPSEEK_API_KEY 优先，
    否则从 shared_credentials_file 的 refs.DEEPSEEK_API_KEY 读。
    与 dsh credentials-local 的优先级一致（file > env，但这里我们想让
    env 覆盖文件以便测试/换 key，且空值视为未配置）。"""
    env_key = os.environ.get("DEEPSEEK_API_KEY", "")
    if env_key:
        return env_key
    import yaml

    try:
        data = yaml.safe_load(settings.shared_credentials_file.read_text())
        key = (data.get("refs") or {}).get("DEEPSEEK_API_KEY", "")
        return key or ""
    except (OSError, Exception):
        return ""
