"""管理 API。

全部端点都在 /api/admin 下，需要先登录（单密码，HttpOnly Cookie）。
配置里 admin.password 为空时整个管理面禁用，返回 404 —— 不留「没密码就能进」
的口子。
"""

import logging
import os
import shutil
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

import auth
import config as C
import state
import worker

router = APIRouter(prefix="/api/admin")

# 管理员可改的配置项白名单。
# 刻意排除 server.*（改了要重启，且可能把自己锁在门外）、storage.*（运行中换
# 路径会和内存里的任务记录对不上）、github.allowed_hosts（安全边界不该从网页改）。
EDITABLE = {
    ("ui", "title"),
    ("ui", "subtitle"),
    ("ui", "show_history"),
    ("ui", "history_limit"),
    ("limits", "max_repo_size_mb"),
    ("limits", "max_concurrent_jobs"),
    ("limits", "job_timeout_seconds"),
    ("limits", "clone_timeout_seconds"),
    ("limits", "lfs_timeout_seconds"),
    ("limits", "max_jobs_in_memory"),
    ("limits", "stall_threshold_seconds"),
    ("storage", "cache_ttl_hours"),
    ("storage", "max_cache_gb"),
    ("admin", "password"),
    ("admin", "session_hours"),
    ("admin", "max_login_fails"),
    ("admin", "lockout_minutes"),
    ("admin", "allow_retry"),
    ("admin", "allow_purge"),
    ("logging", "level"),
    ("logging", "job_log_lines"),
}


# ---------------------------------------------------------------- 认证依赖


def require_admin(request: Request) -> auth.Session:
    expected = str(state.CFG.get("admin", {}).get("password") or "")
    if not expected:
        # 没配密码 = 管理功能关闭，对外表现成「不存在」
        raise HTTPException(status_code=404, detail="管理功能未启用。")
    token = request.cookies.get(auth.COOKIE_NAME)
    sess = state.SESSIONS.get(token)
    if sess is None:
        raise HTTPException(status_code=401, detail="请先登录。")
    return sess


def admin_enabled() -> bool:
    return bool(str(state.CFG.get("admin", {}).get("password") or ""))


# ---------------------------------------------------------------- 登录


class LoginReq(BaseModel):
    password: str


@router.post("/login")
def login(req: LoginReq, request: Request, response: Response):
    if not admin_enabled():
        raise HTTPException(status_code=404, detail="管理功能未启用。")

    ip = auth.client_ip(request)
    acfg = state.CFG["admin"]

    left = state.SESSIONS.locked_remaining(ip)
    if left > 0:
        raise HTTPException(
            status_code=429,
            detail=f"登录失败次数过多，请 {int(left // 60) + 1} 分钟后再试。",
        )

    if not auth.check_password(str(acfg["password"]), req.password):
        locked = state.SESSIONS.note_failure(
            ip, int(acfg["max_login_fails"]), float(acfg["lockout_minutes"])
        )
        if locked > 0:
            raise HTTPException(
                status_code=429,
                detail=f"失败次数过多，已锁定 {int(locked // 60)} 分钟。",
            )
        remain = int(acfg["max_login_fails"]) - state.SESSIONS.fail_count(ip)
        raise HTTPException(
            status_code=401,
            detail=f"密码不正确。{'还可尝试 %d 次。' % remain if remain > 0 else ''}",
        )

    state.SESSIONS.note_success(ip)
    sess = state.SESSIONS.create(ip, float(acfg["session_hours"]))
    max_age = int(max(60, float(acfg["session_hours"]) * 3600))
    # HttpOnly：JS 读不到 token，降低 XSS 影响
    # SameSite=Strict：跨站请求不携带 cookie，挡住 CSRF
    response.set_cookie(
        auth.COOKIE_NAME,
        sess.token,
        max_age=max_age,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return {"ok": True, "expires_in": max_age}


@router.post("/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(auth.COOKIE_NAME)
    state.SESSIONS.drop(token)
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/session")
def session_info(request: Request):
    """给前端判断是否需要跳登录页。不需要认证。"""
    if not admin_enabled():
        return {"enabled": False, "logged_in": False}
    sess = state.SESSIONS.get(request.cookies.get(auth.COOKIE_NAME))
    return {
        "enabled": True,
        "logged_in": sess is not None,
        "expires_at": sess.expires_at if sess else None,
    }


# ---------------------------------------------------------------- 任务队列


@router.get("/jobs")
def list_jobs(_: auth.Session = Depends(require_admin)):
    cfg = state.CFG
    threshold = float(cfg["limits"]["stall_threshold_seconds"])
    with state.JOBS_LOCK:
        items = sorted(state.JOBS.values(), key=lambda j: j.created_at, reverse=True)
        views = [j.admin_view(threshold) for j in items]
    running = sum(1 for v in views if v["status"] == "running")
    return {
        "items": views,
        "total": len(views),
        "running": running,
        "stalled": sum(1 for v in views if v["stalled"]),
        "queued": sum(1 for v in views if v["status"] == "queued"),
        "concurrency": int(cfg["limits"]["max_concurrent_jobs"]),
        "stall_threshold": threshold,
    }


@router.get("/jobs/{job_id}")
def job_detail(job_id: str, _: auth.Session = Depends(require_admin)):
    job = state.JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在。")
    threshold = float(state.CFG["limits"]["stall_threshold_seconds"])
    with state.JOBS_LOCK:
        view = job.admin_view(threshold)
        view["logs"] = job.logs
    return view


@router.post("/jobs/{job_id}/kill")
def kill_job(job_id: str, _: auth.Session = Depends(require_admin)):
    """强制终止任务：杀掉整个进程组，而不只是标记状态。"""
    job = state.JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在。")
    if job.status not in ("running", "queued"):
        raise HTTPException(status_code=409, detail=f"任务已经结束（{job.status}），无需终止。")

    with state.JOBS_LOCK:
        job.killed = True
        job.kill_reason = "管理员在后台手动终止"
        job.last_update_ts = time.time()
        pgid = job.pgid

    killed_group = False
    if pgid > 0:
        worker._kill_group(pgid, force=False)
        killed_group = True

    job.log(
        f"管理员终止任务（进程组 {pgid} {'已发送终止信号' if killed_group else '尚未建立'}）"
    )
    if job.status == "queued":
        # 还没轮到执行，直接标记失败即可，线程池里的任务会自行跳过
        with state.JOBS_LOCK:
            job.status = "failed"
            job.stage = "已终止"
            job.error = "任务在排队阶段被管理员终止。"
            job.finished_at = time.time()
    return {"ok": True, "pgid": pgid, "killed_group": killed_group}


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: str, _: auth.Session = Depends(require_admin)):
    """重试任务。会先删掉对应的缓存 zip，否则一提交就命中缓存原样返回。"""
    if not state.CFG["admin"].get("allow_retry", True):
        raise HTTPException(status_code=403, detail="配置里已关闭任务重试。")

    job = state.JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在。")
    if job.status in ("running", "queued"):
        raise HTTPException(status_code=409, detail="任务还在进行中，先终止再重试。")
    if state.SUBMIT_JOB is None:
        raise HTTPException(status_code=503, detail="服务未就绪。")

    from urls import RepoUrlError, parse_repo_url

    try:
        repo = parse_repo_url(job.raw_url, state.CFG["github"]["allowed_hosts"])
    except RepoUrlError as e:
        raise HTTPException(status_code=400, detail=f"原链接已失效：{e}")

    # 清掉旧缓存，否则请求一进来就命中缓存
    removed = []
    if job.zip_path:
        p = Path(job.zip_path)
        if p.exists():
            try:
                p.unlink()
                removed.append(p.name)
            except OSError:
                pass

    new_job = state.SUBMIT_JOB(
        repo, job.raw_url, job.client_ip or "", retry_of=job.id
    )
    return {"ok": True, "new_job": new_job.public(), "removed_cache": removed}


@router.delete("/jobs/{job_id}")
def delete_job(job_id: str, _: auth.Session = Depends(require_admin)):
    """只删任务记录，不动缓存文件（清缓存用存储管理那套）。"""
    job = state.JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在。")
    if job.status == "running":
        raise HTTPException(status_code=409, detail="任务正在运行，先终止再删除。")
    with state.JOBS_LOCK:
        state.JOBS.pop(job_id, None)
    return {"ok": True}


@router.post("/jobs/clear-finished")
def clear_finished(_: auth.Session = Depends(require_admin)):
    with state.JOBS_LOCK:
        ids = [j.id for j in state.JOBS.values() if j.status in ("done", "failed")]
        for i in ids:
            state.JOBS.pop(i, None)
    return {"ok": True, "removed": len(ids)}


# ---------------------------------------------------------------- 存储 / 清理


def _dir_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += (Path(root) / f).stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _inside(child: Path, root: Path) -> bool:
    """确认 child 在 root 之内，防止配置写错时删到别处。"""
    try:
        child.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


@router.get("/storage")
def storage_info(_: auth.Session = Depends(require_admin)):
    cfg = state.CFG
    cache_dir = Path(cfg["storage"]["cache_dir"])
    work_dir = Path(cfg["storage"]["work_dir"])
    lfs_dir = Path(cfg["storage"]["lfs_dir"])

    with state.JOBS_LOCK:
        active_ids = {j.id for j in state.JOBS.values() if j.status in ("running", "queued")}

    cache_items = []
    if cache_dir.exists():
        for p in sorted(cache_dir.iterdir()):
            if not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            cache_items.append(
                {
                    "name": p.name,
                    "bytes": st.st_size,
                    "mtime": st.st_mtime,
                    "partial": p.suffix == ".part",
                }
            )

    work_items = []
    if work_dir.exists():
        for p in sorted(work_dir.iterdir()):
            if not p.is_dir():
                continue
            work_items.append(
                {
                    "id": p.name,
                    "bytes": _dir_bytes(p),
                    "orphan": p.name not in active_ids,
                }
            )

    lfs_objects = 0
    lfs_bytes = 0
    obj_dir = lfs_dir / "objects"
    if obj_dir.exists():
        for p in obj_dir.rglob("*"):
            if p.is_file():
                lfs_objects += 1
                try:
                    lfs_bytes += p.stat().st_size
                except OSError:
                    pass

    du = shutil.disk_usage(str(cache_dir if cache_dir.exists() else Path.cwd()))

    return {
        "cache": {
            "path": str(cache_dir),
            "count": len([i for i in cache_items if not i["partial"]]),
            "partial_count": len([i for i in cache_items if i["partial"]]),
            "bytes": sum(i["bytes"] for i in cache_items),
            "items": cache_items,
        },
        "work": {
            "path": str(work_dir),
            "count": len(work_items),
            "orphan_count": len([i for i in work_items if i["orphan"]]),
            "bytes": sum(i["bytes"] for i in work_items),
            "items": work_items,
        },
        "lfs": {
            "path": str(lfs_dir),
            "objects": lfs_objects,
            "bytes": lfs_bytes,
        },
        "disk": {"total": du.total, "used": du.used, "free": du.free},
        "limits": {
            "max_cache_gb": cfg["storage"]["max_cache_gb"],
            "cache_ttl_hours": cfg["storage"]["cache_ttl_hours"],
        },
    }


class PurgeReq(BaseModel):
    # cache = 已打包的 zip；work = 临时工作区；lfs = LFS 对象存储；all = 三者
    target: str = Field(pattern="^(cache|work|lfs|all)$")
    # all = 全清；orphans = 只清没有任务在用的；older_than = 按时间
    mode: str = Field(default="orphans", pattern="^(all|orphans|older_than)$")
    hours: float = 24.0


@router.post("/storage/purge")
def purge(req: PurgeReq, _: auth.Session = Depends(require_admin)):
    if not state.CFG["admin"].get("allow_purge", True):
        raise HTTPException(status_code=403, detail="配置里已关闭清理功能。")

    cfg = state.CFG
    cache_dir = Path(cfg["storage"]["cache_dir"])
    work_dir = Path(cfg["storage"]["work_dir"])
    lfs_dir = Path(cfg["storage"]["lfs_dir"])

    with state.JOBS_LOCK:
        active_ids = {j.id for j in state.JOBS.values() if j.status in ("running", "queued")}

    now = time.time()
    cutoff = now - max(0.0, req.hours) * 3600.0
    removed_files = 0
    freed = 0
    affected_jobs: list[str] = []

    targets = ["cache", "work", "lfs"] if req.target == "all" else [req.target]

    for tgt in targets:
        if tgt == "cache" and cache_dir.exists():
            for p in list(cache_dir.iterdir()):
                if not p.is_file() or not _inside(p, cache_dir):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if req.mode == "older_than" and st.st_mtime > cutoff:
                    continue
                if req.mode == "orphans":
                    # zip 缓存没有「被占用」概念，orphans 模式下保留仍能对应到
                    # 某个已完成任务的缓存，其余（对应记录已被清掉的）删掉
                    if p.suffix == ".part":
                        pass  # 半截文件一律清
                    else:
                        names = {j.zip_path for j in state.JOBS.values() if j.zip_path}
                        if str(p) in names:
                            continue
                try:
                    freed += st.st_size
                    p.unlink()
                    removed_files += 1
                except OSError:
                    pass

            # 清掉指向已删文件的 zip_path，避免下载时 410 困惑
            for j in list(state.JOBS.values()):
                if j.zip_path and not Path(j.zip_path).exists():
                    j.zip_path = ""
                    affected_jobs.append(j.id)

        elif tgt == "work" and work_dir.exists():
            for p in list(work_dir.iterdir()):
                if not _inside(p, work_dir):
                    continue
                if req.mode == "orphans" and p.name in active_ids:
                    continue
                if req.mode == "older_than":
                    try:
                        if p.stat().st_mtime > cutoff:
                            continue
                    except OSError:
                        continue
                try:
                    size = _dir_bytes(p) if p.is_dir() else p.stat().st_size
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink()
                    freed += size
                    removed_files += 1
                except OSError:
                    pass

        elif tgt == "lfs" and lfs_dir.exists():
            obj_dir = lfs_dir / "objects"
            if obj_dir.exists() and _inside(obj_dir, lfs_dir):
                size = _dir_bytes(obj_dir)
                try:
                    shutil.rmtree(obj_dir, ignore_errors=True)
                    freed += size
                    removed_files += 1
                except OSError:
                    pass

    return {
        "ok": True,
        "target": req.target,
        "mode": req.mode,
        "removed": removed_files,
        "freed_bytes": freed,
        "jobs_affected": len(affected_jobs),
    }


# ---------------------------------------------------------------- 日志 / 统计


@router.get("/logs")
def tail_logs(lines: int = 200, _: auth.Session = Depends(require_admin)):
    """读服务日志文件尾部。行数上限 2000，避免一次拉爆内存。"""
    lines = max(1, min(2000, lines))
    cfg_path = Path(state.CFG["_config_path"])
    candidates = [
        cfg_path.parent / "data" / "server.log",
        Path(state.CFG["storage"]["work_dir"]).parent / "server.log",
    ]
    log_path = next((p for p in candidates if p.exists()), None)
    if log_path is None:
        return {"path": None, "lines": [], "note": "还没有日志文件。"}
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            block = min(size, 256 * 1024)
            fh.seek(size - block)
            raw = fh.read().decode("utf-8", "replace")
    except OSError as e:
        return {"path": str(log_path), "lines": [], "note": f"读取失败：{e}"}

    all_lines = raw.splitlines()[-lines:]
    return {"path": str(log_path), "lines": all_lines, "size": size}


@router.get("/stats")
def stats(_: auth.Session = Depends(require_admin)):
    cfg = state.CFG
    with state.JOBS_LOCK:
        jobs = list(state.JOBS.values())
    cache_dir = Path(cfg["storage"]["cache_dir"])
    du = shutil.disk_usage(str(cache_dir if cache_dir.exists() else Path.cwd()))

    running = [j for j in jobs if j.status == "running"]
    threshold = float(cfg["limits"]["stall_threshold_seconds"])

    return {
        "uptime": round(time.time() - state.SERVER_START, 1),
        "started_at": state.SERVER_START,
        "jobs": {
            "total": len(jobs),
            "running": len(running),
            "queued": len([j for j in jobs if j.status == "queued"]),
            "done": len([j for j in jobs if j.status == "done"]),
            "failed": len([j for j in jobs if j.status == "failed"]),
            "stalled": len([j for j in running if j.is_stalled(threshold)]),
        },
        "concurrency": int(cfg["limits"]["max_concurrent_jobs"]),
        "sessions": state.SESSIONS.count(),
        "disk": {"total": du.total, "used": du.used, "free": du.free},
        "version": "2.0",
    }


# ---------------------------------------------------------------- 配置读写


@router.get("/config")
def get_config(_: auth.Session = Depends(require_admin)):
    return {
        "config": C.redacted(state.CFG),
        "editable": sorted(f"{s}.{k}" for s, k in EDITABLE),
        "config_path": state.CFG["_config_path"],
    }


class ConfigPatch(BaseModel):
    changes: dict[str, dict]


@router.post("/config")
def patch_config(req: ConfigPatch, _: auth.Session = Depends(require_admin)):
    """改配置：校验 → 写回 config.toml → 立即生效。"""
    changes: dict[str, dict] = {}
    rejected: list[str] = []

    for section, kv in req.changes.items():
        if not isinstance(kv, dict):
            rejected.append(section)
            continue
        for key, val in kv.items():
            if (section, key) not in EDITABLE:
                rejected.append(f"{section}.{key}")
                continue
            default = C.DEFAULTS.get(section, {}).get(key, None)
            expected_type = type(default) if default is not None else str
            # 布尔要单独判，因为 bool 是 int 的子类
            if isinstance(default, bool):
                if not isinstance(val, bool):
                    rejected.append(f"{section}.{key}")
                    continue
            elif expected_type is int:
                if isinstance(val, bool) or not isinstance(val, int):
                    rejected.append(f"{section}.{key}")
                    continue
            elif expected_type is str:
                if not isinstance(val, str):
                    rejected.append(f"{section}.{key}")
                    continue
            changes.setdefault(section, {})[key] = val

    if not changes:
        raise HTTPException(
            status_code=400,
            detail=f"没有可应用的改动。被拒绝的项：{', '.join(rejected) or '无'}",
        )

    # 密码不允许设成空（等于关掉管理页却又不告诉别人）
    if "password" in changes.get("admin", {}):
        new_pwd = str(changes["admin"]["password"])
        if not new_pwd.strip():
            raise HTTPException(status_code=400, detail="管理密码不能为空。")
        if len(new_pwd) < 6:
            raise HTTPException(status_code=400, detail="管理密码至少 6 位。")

    path = state.CFG["_config_path"]
    changed = C.set_many(path, changes)
    if not changed:
        raise HTTPException(
            status_code=500,
            detail=f"写入配置文件失败（{path} 不可写？注意 Docker 挂载不能是只读）。",
        )

    # 立即生效
    for section, kv in changes.items():
        state.CFG.setdefault(section, {}).update(kv)

    # 影响运行时行为的项要顺带处理
    extra: dict = {}
    restart_needed: list[str] = []

    if "job_log_lines" in changes.get("logging", {}):
        worker.set_log_maxlen(changes["logging"]["job_log_lines"])
        extra["log_maxlen"] = changes["logging"]["job_log_lines"]

    if "level" in changes.get("logging", {}):
        lvl = getattr(logging, str(changes["logging"]["level"]).upper(), None)
        if isinstance(lvl, int):
            logging.getLogger().setLevel(lvl)
            extra["log_level"] = changes["logging"]["level"]
        else:
            restart_needed.append("logging.level")

    # 线程池大小在进程启动时就固定了，改配置不会让已经在跑的池子扩容/缩容。
    # 不能假装它立刻生效，否则用户以为调了并发其实没调。
    if "max_concurrent_jobs" in changes.get("limits", {}):
        restart_needed.append("limits.max_concurrent_jobs")

    if "password" in changes.get("admin", {}):
        n = state.SESSIONS.drop_all()
        extra["sessions_dropped"] = n

    return {
        "ok": True,
        "changed": changed,
        "rejected": rejected,
        "extra": extra,
        "restart_needed": restart_needed,
    }
