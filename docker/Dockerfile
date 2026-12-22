FROM python:3.13-slim

# ls-sandbox：dsh 运行时容器镜像
# deepseek-harness-sdk 的 runtime wheel 自带 Node 侧 dsh 可执行文件，
# 无需 Node 安装。
RUN pip install --no-cache-dir deepseek-harness-sdk

# 容器内以非 root 运行
RUN useradd -m -u 1000 dsh
WORKDIR /home/dsh

# 入口透传给 dsh（docker-dsh 包装脚本以 "$@" 传参）
ENTRYPOINT ["/usr/local/bin/dsh"]
