"""看门狗：卡死任务自动终止 + 缓存定期淘汰。

之所以需要它，是因为单靠子进程超时不够可靠：worker 线程可能卡在别的地方
（比如 zip 打包遇到坏文件、磁盘 IO hang），这种情况没人清理就会永久占着
并发槽位 —— max_concurrent_jobs=2 时卡死一个，服务就只剩一半能力。

判定分两档，避免误杀：
  1. 超过 stall_threshold_seconds 没有进度更新  → 标记「疑似卡死」并告警
  2. 超过 2 倍阈值                              → 杀整个进程组并记录原因
"""

import logging
import shutil
import threading
import time
from pathlib import Path

import state
import worker

log = logging.getLogger("ghzip.watchdog")

# 卡死扫描间隔（秒）。要远小于最小阈值，否则判定精度差
STALL_SCAN_INTERVAL = 10.0
# 缓存淘汰扫描间隔（秒）
CACHE_SCAN_INTERVAL = 600.0


def _sweep_stalls(now: float) -> None:
    cfg = state.CFG
    try:
        threshold = float(cfg["limits"]["stall_threshold_seconds"])
    except (KeyError, TypeError, ValueError):
        return
    if threshold <= 0:
        # 配 0 表示关闭卡死检测
        return
    kill_after = threshold * 2

    with state.JOBS_LOCK:
        running = [j for j in state.JOBS.values() if j.status == "running"]

    for job in running:
        idle = now - job.last_update_ts

        # 恢复正常了就把标记清掉
        if idle < threshold:
            if job.stall_since is not None:
                with state.JOBS_LOCK:
                    job.stall_since = None
                job.log("进度已恢复，解除卡死标记")
            continue

        if job.stall_since is None:
            with state.JOBS_LOCK:
                job.stall_since = now
            job.log(f"⚠ 已 {int(idle)} 秒没有进度更新，标记为疑似卡死（阈值 {int(threshold)} 秒）")
            log.warning(
                "任务疑似卡死 id=%s slug=%s 阶段=%s 无更新=%ds",
                job.id, job.slug, job.stage, int(idle),
            )
            # 本轮只标记，不动手。下一轮才算「标记之后又过了多久」。
            # 早先用 now - last_update_ts 判断，导致第一次发现时 idle 已经
            # 超过 2 倍阈值，两档设计退化成「发现即杀」，没有缓冲。
            continue

        # 从标记时刻开始再等一个阈值窗口，仍然没有进度才终止
        stalled_for = now - job.stall_since
        if stalled_for < threshold:
            continue

        # ---- 自动终止 ----
        reason = f"超过 {int(idle)} 秒没有任何进度更新，看门狗自动终止"
        with state.JOBS_LOCK:
            if job.killed:
                continue  # 管理页已经处理过了
            job.killed = True
            job.kill_reason = reason
            pgid = job.pgid
        job.log(f"✖ {reason}（进程组 {pgid}）")
        log.error("看门狗终止任务 id=%s slug=%s pgid=%s 无更新=%ds",
                  job.id, job.slug, pgid, int(idle))

        if pgid > 0:
            worker._kill_group(pgid, force=False)

        # worker 线程会因为子进程被杀而抛异常并收尾。万一它自己也卡住了，
        # 下面的兜底扫描会强制改状态。
        _force_fail_zombie(job, now, kill_after)


def _force_fail_zombie(job, now: float, kill_after: float) -> None:
    """被杀之后仍然长时间停在 running 的任务，直接强制标记失败。"""
    grace = min(60.0, max(15.0, kill_after * 0.1))
    with state.JOBS_LOCK:
        still_running = job.status == "running"
    if not still_running:
        return
    if not hasattr(job, "_kill_marked_at"):
        job._kill_marked_at = now  # type: ignore[attr-defined]
        return
    if now - job._kill_marked_at < grace:  # type: ignore[attr-defined]
        return

    with state.JOBS_LOCK:
        if job.status != "running":
            return
        job.status = "failed"
        job.stage = "已终止"
        job.error = f"任务被终止：{job.kill_reason or '无响应'}"
        job.finished_at = time.time()
        pgid = job.pgid
        job.pgid = 0
    if pgid > 0:
        worker._kill_group(pgid, force=True)
    job.log("worker 线程未正常收尾，已强制标记为失败")


def _sweep_cache(now: float) -> None:
    """按 TTL 和总容量淘汰 zip 缓存。"""
    cfg = state.CFG
    cache_dir = Path(cfg["storage"]["cache_dir"])
    if not cache_dir.exists():
        return

    try:
        ttl_hours = float(cfg["storage"]["cache_ttl_hours"])
        max_gb = float(cfg["storage"]["max_cache_gb"])
    except (KeyError, TypeError, ValueError):
        return

    entries: list[tuple[Path, int, float]] = []
    for p in cache_dir.iterdir():
        if not p.is_file():
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        entries.append((p, st.st_size, st.st_mtime))

    # 正在被任务引用的 zip 先留着，避免用户点了下载拿不到文件
    with state.JOBS_LOCK:
        referenced = {j.zip_path for j in state.JOBS.values() if j.zip_path}

    removed = 0
    freed = 0

    def drop(path: Path, size: int) -> None:
        nonlocal removed, freed
        try:
            path.unlink()
            removed += 1
            freed += size
        except OSError:
            pass
        # 同步清掉指向它的任务引用，避免下载时收到 410
        with state.JOBS_LOCK:
            for j in state.JOBS.values():
                if j.zip_path == str(path):
                    j.zip_path = ""

    # 1) TTL
    if ttl_hours > 0:
        cutoff = now - ttl_hours * 3600.0
        for path, size, mtime in entries:
            if mtime < cutoff and str(path) not in referenced:
                drop(path, size)

    # 2) 总容量（按最久未访问淘汰 —— 下载时会更新 atime/mtime）
    if max_gb > 0:
        limit = max_gb * 1024**3
        alive = [(p, s, m) for p, s, m in entries if p.exists()]
        total = sum(s for _p, s, _m in alive)
        if total > limit:
            for path, size, _mtime in sorted(alive, key=lambda x: x[2]):
                if total <= limit:
                    break
                if str(path) in referenced:
                    continue
                drop(path, size)
                total -= size

    if removed:
        log.info("缓存淘汰：删除 %d 个文件，释放 %.1f MB", removed, freed / 1048576)


def _loop() -> None:
    last_cache = 0.0
    while True:
        try:
            time.sleep(STALL_SCAN_INTERVAL)
            now = time.time()
            _sweep_stalls(now)
            if now - last_cache >= CACHE_SCAN_INTERVAL:
                last_cache = now
                _sweep_cache(now)
        except Exception:
            # 看门狗自己绝不能死，否则卡死就没人管了
            log.exception("看门狗循环异常，继续运行")


def start() -> threading.Thread:
    t = threading.Thread(target=_loop, name="ghzip-watchdog", daemon=True)
    t.start()
    state.WATCHDOG = t
    log.info(
        "看门狗已启动（卡死阈值 %.0fs，扫描间隔 %.0fs）",
        float(state.CFG["limits"]["stall_threshold_seconds"]),
        STALL_SCAN_INTERVAL,
    )
    return t
