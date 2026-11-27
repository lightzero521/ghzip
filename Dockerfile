# ghzip —— GitHub 仓库打包下载服务（支持 LFS）
#
# 容器里是 root，所以 git-lfs 直接从 apt 装到 /usr/bin，并执行
# `git lfs install --system` 写 /etc/gitconfig。
# 裸机部署时那个「PATH 里找不到 ~/.local/bin/git-lfs」的坑在这里天然不存在。

FROM python:3.13-slim

# git-lfs 必须装，并且必须 --system 装一次：
# 少了 filter.lfs 配置，git lfs pull 会静默空转（退出码 0 但什么都不下载）
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git \
        git-lfs \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && git lfs install --system \
    && git lfs version

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py admin_api.py auth.py config.py state.py urls.py watchdog.py worker.py ./
COPY static/ ./static/
COPY config.toml ./

# 运行用户。默认 1000，构建时可用 --build-arg UID=1001 对齐宿主机用户，
# 这样 bind mount 出来的 config.toml / data/ 宿主机用户也能直接读写。
# （UID 与宿主不一致时，管理页改配置会写不进去）
#
# HOME 必须显式指向可写目录：以裸 UID 运行时容器里没有 passwd 条目，
# HOME 会落到 /，git lfs install 之类的命令写配置会失败但不报错。
ARG UID=1000
ARG GID=1000
ENV HOME=/app
RUN mkdir -p /app/data/cache /app/data/work /app/data/lfs \
    && chown -R ${UID}:${GID} /app \
    && (groupadd -g ${GID} ghzip 2>/dev/null || true) \
    && (useradd -u ${UID} -g ${GID} -d /app -s /bin/sh ghzip 2>/dev/null || true)

USER ${UID}:${GID}

# 说明性声明。实际部署用 host 网络时这个不生效，端口完全由 config.toml 决定
EXPOSE 8091

# 健康检查从 config.toml 读端口，避免改端口后健康检查失效
HEALTHCHECK --interval=30s --timeout=6s --start-period=15s --retries=3 \
    CMD python -c "import sys,tomllib,urllib.request; \
cfg=tomllib.load(open('/app/config.toml','rb')); \
p=cfg.get('server',{}).get('port',8091); \
sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{p}/api/health',timeout=4).status==200 else 1)"

CMD ["python", "app.py", "--config", "/app/config.toml"]
