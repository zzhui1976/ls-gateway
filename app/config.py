"""ls-gateway 配置。"""

from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # 网关自身
    host: str = "127.0.0.1"
    port: int = 8200
    data_dir: Path = Path(".data")

    # dsh 可执行文件与共享 API key
    dsh_bin: Path = Path("/Users/zhangzhihui/file/llms/dsh/ls-platform/.venv/bin/dsh")

    # 用户实例池
    instance_base_port: int = 18300
    gateway_domain: str = "127.0.0.1"  # trusted-host 值 = Host 头去掉端口
    idle_timeout_seconds: int = 900  # 15 分钟无访问回收

    class Config:
        env_prefix = "LSG_"


settings = Settings()
