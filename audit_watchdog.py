"""看门狗自动杀卡死任务的验证脚本（在开发机上用项目 venv 跑）。

不依赖 Web 服务，直接构造一个真实的卡死进程组，然后手动触发扫描，
确认「先标记 → 再自动杀 → 记录原因」按顺序发生，并验证恢复的任务不被误杀。
"""

import os
import subprocess
import time

import config as C
import state
import watchdog
import worker

THRESHOLD = 2.0


def group_procs(pgid: int) -> list[tuple[str, str, str]]:
    """列出进程组内的存活进程，返回 (pid, 状态, 命令)。

    剔除僵尸(Z)：进程组杀干净后，孤儿 shell 会短暂以僵尸状态留在进程表里
    等回收，那不算「没杀干净」。
    """
    out = subprocess.run(
        ["ps", "-g", str(pgid), "-o", "pid=,stat=,comm="],
        capture_output=True, text=True,
    ).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and not parts[1].startswith("Z"):
            rows.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
    return rows


cfg = C.load("config.toml")
state.CFG.update(cfg)
state.CFG["limits"]["stall_threshold_seconds"] = THRESHOLD

job = worker.Job(
    id="sim0001",
    slug="fake/hung-repo",
    ref="",
    raw_url="https://github.com/fake/hung-repo",
)
job.status = "running"
job.client_ip = "192.168.31.44"
job.stage = "正在克隆仓库"

# 起一个真进程组，模拟卡住的 git（shell 再 fork 两个 sleep）
proc = subprocess.Popen(["sh", "-c", "sleep 300 & sleep 300 & wait"], start_new_session=True)
job.pgid = os.getpgid(proc.pid)
with state.JOBS_LOCK:
    state.JOBS[job.id] = job

before = group_procs(job.pgid)
print(f"模拟卡死任务: pgid={job.pgid}, 存活进程 {len(before)} 个: {[c for _, _, c in before]}")

now = time.time()
job.last_update_ts = now - 10  # 假装 10 秒没进度

print()
print("--- 第 1 次扫描：刚发现超阈值，应只标记、不动手 ---")
watchdog._sweep_stalls(now)
alive1 = group_procs(job.pgid)
print(f"  stall_since 已标记 = {job.stall_since is not None}")
print(f"  killed             = {job.killed}   (期望 False)")
print(f"  存活进程           = {len(alive1)}   (期望 {len(before)})")

print()
print("--- 第 2 次扫描：标记后又过了一个阈值窗口，应自动杀掉整组 ---")
now2 = now + THRESHOLD + 0.1
watchdog._sweep_stalls(now2)
time.sleep(0.5)
alive2 = group_procs(job.pgid)
print(f"  killed             = {job.killed}   (期望 True)")
print(f"  kill_reason        = {job.kill_reason}")
print(f"  存活进程           = {len(alive2)}   (期望 0)")

print()
print("--- 恢复了进度的任务不应被误杀 ---")
job2 = worker.Job(
    id="sim0002", slug="fake/alive-repo", ref="",
    raw_url="https://github.com/fake/alive-repo",
)
job2.status = "running"
job2.last_update_ts = now2   # 刚刚还在更新
job2.stall_since = now       # 之前被标记过
with state.JOBS_LOCK:
    state.JOBS[job2.id] = job2
watchdog._sweep_stalls(now2)
print(f"  stalled 标记已清除 = {job2.stall_since is None}   (期望 True)")
print(f"  killed             = {job2.killed}   (期望 False)")

print()
print("--- 写进任务日志的内容（管理页日志弹层看到的就是这些）---")
for line in job.logs:
    print(f"  {line}")

first_ok = len(alive1) == len(before)
second_ok = job.killed and len(alive2) == 0 and bool(job.kill_reason)
recover_ok = job2.stall_since is None and not job2.killed

print()
print(f"  第一次只标记:   {'✅' if first_ok else '❌'}")
print(f"  第二次自动杀:   {'✅' if second_ok else '❌'}")
print(f"  恢复不误杀:     {'✅' if recover_ok else '❌'}")
print("结果:", "✅ 三个环节全部正常" if (first_ok and second_ok and recover_ok) else "❌ 有环节未通过")

try:
    os.killpg(job.pgid, 9)
except Exception:
    pass
try:
    proc.wait(timeout=5)
except Exception:
    pass
