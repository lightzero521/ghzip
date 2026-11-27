# Changelog

## 2.0 — 2026-11-27

- 纯 Docker 部署；配置全部集中在 `config.toml`（端口、密码、限额、标题、日志），不使用环境变量传递
- 配置文件与打包过程文件一律 bind mount，不使用 Docker 卷；`down` 后重建容器数据不丢
- 新增同端口管理页 `/admin`：任务列表、实时日志、杀掉 / 重试 / 删除、缓存统计与定期清理、在线修改配置（默认密码 `admin`）
- 看门狗自动处理卡死任务：超过 `stall_threshold_seconds` 标记为疑似卡死，再过 `kill_after` 仍无进度则整进程组 `killpg`，并记录原因
- 容器内不再依赖 `git lfs install`：改用 `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_n` / `GIT_CONFIG_VALUE_n` 直接注入 `filter.lfs.*` 与 `lfs.storage`，绕开 `HOME=/` 与 `GIT_CONFIG_NOSYSTEM=1` 导致 install 静默失败（退出码仍是 0）的坑
- 换机器不必重新构建镜像：容器 UID 在运行时用 `GHZIP_UID` / `GHZIP_GID` 覆盖
- 启动自检：数据目录不可写、`config.toml` 被 Docker 建成目录等部署事故，直接打印该执行的修复命令，不再抛栈
- 修复 `_stream_proc` 的 `read(1)` 阻塞导致子进程超时永不触发
- 修复 `proc.kill()` 不杀进程组，`git-remote-https` / `git-lfs` 会残留

## 1.0

- 首个可用版本：粘贴仓库链接 → `git clone --depth 1` → `git lfs pull` → 打包 zip，网页轮询进度
- 缓存键取 clone 后仓库的真实 commit SHA，重复请求直接命中
- 打包前扫描 LFS 指针，发现残留直接判失败，不把残缺包返回给用户
- SSRF 防护：仅允许 `github.com`，拒绝内网地址、IP 直连与路径穿越
