"""ghzip —— GitHub 仓库打包下载服务（支持 LFS）

启动： .venv/bin/python app.py [--config config.toml]
"""

import argparse
import json
import logging
import logging.handlers
import os
import re
import sys
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import admin_api
import auth
import config as C
import state
import watchdog
import worker
from urls import RepoRef, RepoUrlError, parse_repo_url

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

log = logging.getLogger("ghzip")


# ---------------------------------------------------------------- 缓存


def resolve_sha(slug: str, ref: str | None, timeout: float = 20) -> str | None:
    """取目标 ref 的最新 commit SHA，用作缓存键。失败返回 None。"""
    url = f"https://api.github.com/repos/{slug}/commits?per_page=1"
    if ref:
        url += f"&sha={urllib.request.quote(ref)}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ghzip/2.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(data, list) and data:
            return data[0]["sha"]
    except Exception:
        return None
    return None


def _tag_for(repo: RepoRef, sha: str | None) -> str:
    tag = sha[:12] if sha else (repo.ref or "HEAD")
    return re.sub(r"[^A-Za-z0-9_.-]", "_", tag)[:40]


def cache_path_for(repo: RepoRef, sha: str | None) -> Path:
    return Path(state.CFG["storage"]["cache_dir"]) / (
        f"{repo.owner}__{repo.repo}__{_tag_for(repo, sha)}.zip"
    )


def cached_zip_name(repo: RepoRef, sha: str | None) -> str:
    return f"{repo.owner}-{repo.repo}-{_tag_for(repo, sha)}.zip"


# ---------------------------------------------------------------- 任务


def prune_jobs() -> None:
    limit = int(state.CFG["limits"]["max_jobs_in_memory"])
    with state.JOBS_LOCK:
        if len(state.JOBS) <= limit:
            return
        finished = sorted(
            (j for j in state.JOBS.values() if j.status in ("done", "failed")),
            key=lambda j: j.finished_at or j.created_at,
        )
        for j in finished[: max(0, len(state.JOBS) - limit)]:
            state.JOBS.pop(j.id, None)


def _run_job(job_id: str, repo: RepoRef) -> None:
    job = state.JOBS.get(job_id)
    if job is None:
        return

    with state.JOBS_LOCK:
        # 排队阶段就被管理页终止了，不必再跑
        if job.killed or job.status == "failed":
            return
        job.status = "running"
        job.stage = "开始"
        job.last_update_ts = time.time()

    job.log(f"开始打包 {job.slug}（来源 {job.client_ip or '未知'}）")
    log.info("任务开始 id=%s slug=%s ip=%s", job.id, job.slug, job.client_ip or "-")

    try:
        worker.run_pack(job, repo, state.CFG, lambda: None, state.JOBS_LOCK)
        with state.JOBS_LOCK:
            if job.killed:
                job.status = "failed"
                job.stage = "已终止"
                job.error = f"任务被终止：{job.kill_reason or '原因未知'}"
            else:
                job.status = "done"
                job.stage = "完成"
            job.last_update_ts = time.time()
            job.finished_at = time.time()
    except worker.JobError as e:
        with state.JOBS_LOCK:
            job.status = "failed"
            job.finished_at = time.time()
            job.last_update_ts = time.time()
            if job.killed:
                job.stage = "已终止"
                job.error = f"任务被终止：{job.kill_reason or '原因未知'}"
            else:
                job.stage = "失败"
                job.error = str(e)
        job.log(f"结束（失败）：{job.error}")
    except Exception as e:  # 兜底，避免线程静默死掉
        with state.JOBS_LOCK:
            job.status = "failed"
            job.stage = "失败"
            job.error = f"内部错误：{type(e).__name__}: {e}"
            job.finished_at = time.time()
        job.log(f"内部错误：{type(e).__name__}: {e}")
        log.exception("任务内部错误 id=%s", job.id)

    if job.status == "done":
        log.info("任务完成 id=%s slug=%s 大小=%s", job.id, job.slug, job.zip_size)


def submit_job(
    repo: RepoRef,
    raw_url: str,
    client_ip: str = "",
    retry_of: str = "",
) -> worker.Job:
    """创建任务并入队。前台提交和管理页重试共用这一条路径。"""
    cfg = state.CFG

    # 缓存命中直接返回一个 done 状态的任务，省掉整条流水线。
    # 只有拿到 SHA 才查缓存 —— 打包时缓存文件是用真实 commit SHA 命名的，
    # 拿不到 SHA 就退化成 HEAD 键，那个键永远对不上。
    sha = resolve_sha(repo.slug, repo.ref)
    hit = cache_path_for(repo, sha) if sha else None
    if hit is not None and hit.exists() and hit.stat().st_size > 0:
        job = worker.Job(
            id=uuid.uuid4().hex,
            raw_url=raw_url,
            slug=repo.slug,
            ref=repo.ref,
            status="done",
            stage="完成（命中缓存）",
            percent=100,
            detail="直接使用已有打包结果",
            zip_path=str(hit),
            zip_name=cached_zip_name(repo, sha),
            zip_size=hit.stat().st_size,
            cached=True,
            client_ip=client_ip,
            finished_at=time.time(),
            retry_of=retry_of,
        )
        job.log(f"命中缓存 {hit.name}")
        with state.JOBS_LOCK:
            state.JOBS[job.id] = job
        prune_jobs()
        return job

    job = worker.Job(
        id=uuid.uuid4().hex,
        raw_url=raw_url,
        slug=repo.slug,
        ref=repo.ref,
        stage="排队中",
        percent=0,
        client_ip=client_ip,
        retry_of=retry_of,
    )
    job.log(f"已入队（来源 {client_ip or '未知'}）{raw_url}")
    with state.JOBS_LOCK:
        state.JOBS[job.id] = job
    prune_jobs()
    assert state.POOL is not None
    state.POOL.submit(_run_job, job.id, repo)
    return job


# ---------------------------------------------------------------- FastAPI

app = FastAPI(title="ghzip", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(admin_api.router)


class CreateReq(BaseModel):
    url: str


@app.get("/api/health")
def health():
    """公开端点。只暴露前台需要的信息，不含任何运维敏感字段。"""
    cfg = state.CFG
    return {
        "ok": True,
        "jobs": len(state.JOBS),
        "version": "2.0",
        "ui": {
            "title": cfg["ui"]["title"],
            "subtitle": cfg["ui"]["subtitle"],
            "show_history": bool(cfg["ui"]["show_history"]),
            "history_limit": int(cfg["ui"]["history_limit"]),
        },
        "limits": {
            "max_repo_size_mb": cfg["limits"]["max_repo_size_mb"],
            "max_concurrent_jobs": cfg["limits"]["max_concurrent_jobs"],
        },
        "admin_enabled": bool(str(cfg["admin"]["password"] or "")),
    }


@app.middleware("http")
async def _static_no_cache(request: Request, call_next):
    """页面和静态资源不做强缓存。

    内网小服务，几十 KB 的 CSS/JS 每次校验一下开销可以忽略；好处是改完
    样式刷新页面就能看到，不用记着给链接加 ?v=3 这种版本号。
    zip 下载保持原样，那个是真需要缓存的。
    """
    resp = await call_next(request)
    path = request.url.path
    if not path.startswith("/api/") and not path.startswith("/download/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.post("/api/jobs")
def create_job(req: CreateReq, request: Request):
    try:
        repo = parse_repo_url(req.url, state.CFG["github"]["allowed_hosts"])
    except RepoUrlError as e:
        raise HTTPException(status_code=400, detail=str(e))
    ip = auth.client_ip(request)
    return submit_job(repo, req.url, client_ip=ip).public()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = state.JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期。")
    return job.public()


@app.get("/api/history")
def history():
    limit = int(state.CFG["ui"]["history_limit"])
    if not state.CFG["ui"]["show_history"]:
        return {"items": []}
    with state.JOBS_LOCK:
        items = sorted(state.JOBS.values(), key=lambda j: j.created_at, reverse=True)
    done = [j for j in items if j.status in ("done", "failed")]
    return {"items": [j.public() for j in done[:limit]]}


# 同时接受 HEAD：不少下载管理器（和浏览器预检）会先发 HEAD 探测文件大小，
# 只注册 GET 会让它们拿到 404 从而放弃下载。
@app.api_route("/download/{job_id}", methods=["GET", "HEAD"])
def download(job_id: str, request: Request):
    job = state.JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期。")
    if job.status != "done" or not job.zip_path:
        raise HTTPException(status_code=409, detail="这个任务还没有打包完成。")

    path = Path(job.zip_path)
    if not path.exists():
        raise HTTPException(
            status_code=410,
            detail="打包文件已被清理，请重新发起一次打包。",
        )
    # 更新访问时间，供缓存淘汰时判断热度
    try:
        os.utime(path, None)
    except OSError:
        pass

    name = job.zip_name or path.name
    return FileResponse(
        path,
        media_type="application/zip",
        filename=name,
        headers={"X-Content-Type-Options": "nosniff"},
    )


# 管理页必须在 StaticFiles 挂载之前注册，否则会被 / 通配抢走
@app.get("/admin")
@app.get("/admin/")
def admin_page():
    page = STATIC_DIR / "admin.html"
    if not page.exists():
        raise HTTPException(status_code=404, detail="管理页面文件缺失。")
    return FileResponse(page, media_type="text/html")


# 静态资源挂载（放最后，避免抢占上面的路由）
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


# ---------------------------------------------------------------- 启动


def setup_logging(cfg: dict) -> Path:
    """日志同时写 stdout 和文件。

    自己写文件而不是靠 systemd/docker 重定向，是为了让管理页能稳定地读到
    日志 —— 容器里 stdout 只有 docker logs 能看，接口读不到。
    """
    level = getattr(logging, str(cfg["logging"]["level"]).upper(), logging.INFO)
    log_path = Path(cfg["_config_path"]).parent / "data" / "server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)

    fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(name)s: %(message)s")

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    fh = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    return log_path


def _die(title: str, detail: str) -> int:
    """启动自检失败时的统一输出。

    这些问题在换机器部署时很常见，但原始报错（PermissionError: ...server.log、
    OCI runtime create failed ... not a directory）对使用者没有一点指向性，
    所以在这里提前拦住，直接给出该执行的命令。
    """
    bar = "=" * 64
    print(f"\n{bar}\n  ghzip 启动失败：{title}\n{bar}\n{detail}\n{bar}\n", flush=True)
    log.error("启动失败：%s", title)
    return 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(BASE_DIR / "config.toml"))
    args = ap.parse_args()

    cfg_path = Path(args.config)

    # 自检 1：配置文件必须是文件。
    # 如果 bind mount 的源文件不存在，Docker 会把它建成一个空目录，容器里的
    # Python 根本读不到配置，启动时报 IsADirectoryError。
    if not cfg_path.exists() or cfg_path.is_dir():
        what = "不存在" if not cfg_path.exists() else "是个目录（不是文件）"
        return _die(
            f"配置文件 {cfg_path} {what}",
            "这通常是 bind mount 的源文件没准备好：Docker 发现源路径不存在时，\n"
            "会自作主张建一个同名空目录挂进去。\n\n"
            "宿主机上修：\n"
            f"    rm -rf {cfg_path}\n"
            "    从部署包里把 config.toml 拷回来，例如\n"
            f"    cp <解压目录>/config.toml {cfg_path}",
        )

    state.CFG = C.load(args.config)
    cfg = state.CFG

    # 自检 2：数据目录必须可写。
    # bind mount 的目录属主和容器运行 UID 不一致时，日志文件一打开就
    # PermissionError，容器陷入重启循环，日志里只有一堆栈。
    uid = os.getuid()
    try:
        log_path = setup_logging(cfg)
        for key in ("cache_dir", "work_dir", "lfs_dir"):
            Path(cfg["storage"][key]).mkdir(parents=True, exist_ok=True)
    except PermissionError as e:
        datadir = Path(cfg["storage"]["cache_dir"]).parent
        return _die(
            f"数据目录 {datadir} 不可写（容器内 UID={uid}）",
            "bind mount 的目录属主和容器里运行的用户不是同一个 UID。\n\n"
            "宿主机上修（把 data 目录交给你的账号）：\n"
            "    sudo chown -R $(id -u):$(id -g) data\n\n"
            "或者启动时把宿主 UID 传给容器：\n"
            "    GHZIP_UID=$(id -u) GHZIP_GID=$(id -g) docker compose up -d\n\n"
            "另外：如果 data/ 是 Docker 自动建的，它的属主会是 root，同样要 chown。\n"
            f"原始报错：{e}",
        )

    worker.set_log_maxlen(int(cfg["logging"]["job_log_lines"]))

    state.POOL = ThreadPoolExecutor(
        max_workers=int(cfg["limits"]["max_concurrent_jobs"]),
        thread_name_prefix="ghzip",
    )
    state.SUBMIT_JOB = submit_job

    watchdog.start()

    host = cfg["server"]["host"]
    port = int(cfg["server"]["port"])
    log.info("配置文件：%s", cfg["_config_path"])
    log.info("日志文件：%s", log_path)
    log.info(
        "监听 http://%s:%s（并发 %s，单仓库上限 %s MB，卡死阈值 %s 秒）",
        host, port,
        cfg["limits"]["max_concurrent_jobs"],
        cfg["limits"]["max_repo_size_mb"],
        cfg["limits"]["stall_threshold_seconds"],
    )

    if cfg["admin"]["password"]:
        log.info("管理页面：http://%s:%s/admin", host, port)
        if str(cfg["admin"]["password"]).strip() == "admin":
            log.warning(
                "管理密码仍是默认值 admin，建议登录管理页后在「配置」标签里改掉。"
            )
    else:
        log.warning("管理功能未启用（admin.password 为空）")

    uvicorn.run(app, host=host, port=port, log_level="info", access_log=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
