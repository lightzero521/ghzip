# ghzip

把 GitHub 仓库打包成 zip 下载，并保证 **Git LFS 文件是真实内容**——GitHub 网页的 Download ZIP 只会给你一个 131 字节的 LFS 指针文件。粘贴仓库链接，后台 clone + `git lfs pull` + 打包，网页上看进度，完成后下载完整 zip。

快速开始（已有镜像时）：

```bash
docker load -i ghzip-2.0-legacy.tar
GHZIP_UID=$(id -u) GHZIP_GID=$(id -g) docker compose up -d
```

访问 `http://<主机IP>:8091/`，管理页 `/admin`（默认密码 `admin`，可在页内改）。所有配置集中在 `config.toml`，不使用环境变量，改完 `docker compose restart` 生效。

离线部署 / 换机器见 [部署说明.md](部署说明.md)，实现细节和踩过的坑见 [技术说明.md](技术说明.md)。
