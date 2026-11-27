"""打包工作流：检查仓库 → clone → lfs pull → 验证 → 打 zip。

进度来源是 git 写在 stderr 上的 \\r 刷新行，必须逐字节读，不能按行读。
"""

import json
import os
import re
import select
import shutil
import signal
import subprocess
import time
import urllib.request
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from urls import RepoRef

# git clone: "Receiving objects:  45% (1234/2740), 142.00 MiB | 4.50 MiB/s"
_RE_RECEIVING = re.compile(r"Receiving objects:\s+(\d+)%")
_RE_RESOLVING = re.compile(r"Resolving deltas:\s+(\d+)%")
_RE_COMPRESSING = re.compile(r"Compressing objects:\s+(\d+)%")
# git lfs: "Downloading LFS objects:  60% (9/15), 123 MB | 4.5 MB/s"
_RE_LFS_DL = re.compile(r"Downloading LFS objects:\s+(\d+)%")
_RE_LFS_SIZE = re.compile(r"([\d.]+)\s*(B|KB|MB|GB)\s*\|")
# 一次读取里按 \r 或 \n 切分（git 进度是 \r 刷新，普通输出是 \n）
_RE_LINE_SPLIT = re.compile(rb"[\r\n]+")

# 每个任务保留多少行日志，由 app 启动时按配置设置
_LOG_MAXLEN = 500


def set_log_maxlen(n: int) -> None:
    global _LOG_MAXLEN
    _LOG_MAXLEN = max(50, int(n))


class JobError(Exception):
    """可展示给用户的错误。"""


class JobKilled(JobError):
    """任务被管理页或看门狗主动终止。"""


@dataclass
class Job:
    id: str
    raw_url: str
    slug: str
    ref: str | None
    status: str = "queued"  # queued | running | done | failed
    stage: str = "排队中"
    percent: int = 0
    detail: str = ""
    error: str = ""
    zip_path: str = ""
    zip_name: str = ""
    zip_size: int = 0
    cached: bool = False
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    # ---- 管理面需要的字段 ----
    client_ip: str = ""
    last_update_ts: float = field(default_factory=time.time)
    pgid: int = 0              # 当前子进程的进程组 ID，用于强制杀掉
    killed: bool = False       # 是否被管理页或看门狗终止
    kill_reason: str = ""      # 终止原因，给管理页看
    stall_since: float | None = None  # 首次判定疑似卡死的时间
    retry_of: str = ""         # 重试来源任务 id
    _digest: str = ""
    _logs: deque = field(default_factory=deque, repr=False)

    def __post_init__(self) -> None:
        self._logs = deque(maxlen=_LOG_MAXLEN)

    def log(self, line: str) -> None:
        """记一行任务日志（带时分秒时间戳），供管理页排查。"""
        line = line.rstrip()
        if line:
            self._logs.append(f"[{time.strftime('%H:%M:%S')}] {line}")

    @property
    def logs(self) -> list[str]:
        return list(self._logs)

    def is_stalled(self, threshold: float) -> bool:
        """运行中且超过 threshold 秒没有进度更新。"""
        if self.status != "running":
            return False
        return (time.time() - self.last_update_ts) > threshold

    def elapsed(self) -> float:
        return (self.finished_at or time.time()) - self.created_at

    def public(self) -> dict:
        """前台可见字段。不含来源 IP 和日志。"""
        d = {
            "id": self.id,
            "slug": self.slug,
            "ref": self.ref or "",
            "status": self.status,
            "stage": self.stage,
            "percent": self.percent,
            "detail": self.detail,
            "error": self.error,
            "zip_name": self.zip_name,
            "zip_size": self.zip_size,
            "cached": self.cached,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "download_url": f"/download/{self.id}" if self.status == "done" else "",
        }
        return d

    def admin_view(self, stall_threshold: float) -> dict:
        """管理页可见字段，比前台多出运维信息。"""
        d = self.public()
        d.update(
            {
                "raw_url": self.raw_url,
                "client_ip": self.client_ip,
                "last_update_ts": self.last_update_ts,
                "elapsed": round(self.elapsed(), 1),
                "stalled": self.is_stalled(stall_threshold),
                "killed": self.killed,
                "kill_reason": self.kill_reason,
                "pgid": self.pgid,
                "zip_path": self.zip_path,
                "digest": self._digest,
                "log_lines": len(self._logs),
                "retry_of": self.retry_of,
            }
        )
        return d


def _git_env(lfs_dir: str) -> dict:
    """git 运行环境。

    LC_ALL=C 很关键：中文 locale 下 git 输出会被翻译，进度正则就匹配不到了。
    GIT_TERMINAL_PROMPT=0 防止私有仓库卡在用户名密码提示上。

    PATH 里必须保证能找到 git-lfs。systemd 启动的服务不读 .bashrc，
    默认 PATH 只有 /usr/local/bin:/usr/bin，而 git-lfs 常装在 ~/.local/bin。
    找不到 git-lfs 时 git clone 不会报错，只会静默留下 LFS 指针文件 ——
    这正是「下载下来的压缩包文件不全」的根因，所以这里必须显式兜底。
    """
    env = os.environ.copy()
    home = env.get("HOME") or str(Path.home())
    local_bin = str(Path(home) / ".local" / "bin")
    base_path = env.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    parts = [p for p in base_path.split(os.pathsep) if p]
    if local_bin not in parts:
        parts.insert(0, local_bin)
    env.update(
        {
            "PATH": os.pathsep.join(parts),
            "LC_ALL": "C",
            "LANG": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/echo",
            "GIT_LFS_SKIP_SMUDGE": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": home,
        }
    )

    # LFS 对象的共享存储。
    #
    # 不能用 GIT_LFS_STORAGE 环境变量 —— 实测无效，对象照样落在每个仓库的
    # .git/lfs/objects 里，同一个大文件在 N 个仓库各存一份，磁盘很快被吃光。
    # 正确做法是 git 配置项 lfs.storage，用 GIT_CONFIG_COUNT 这组环境变量注入，
    # 这样所有 git 子命令都会带上它，且不污染用户的全局 ~/.gitconfig。
    #
    # 顺带把 filter.lfs.* 也从环境注入，而不是指望 `git lfs install` 写配置：
    # 容器里以 uid 运行时可能没有 passwd 条目，HOME 变成 /，
    # `git lfs install` 去写 //.gitconfig 会被拒绝，而它的退出码仍然是 0 ——
    # 又是一个静默失败。环境注入不依赖任何配置文件，也不依赖 HOME 可写。
    env["GIT_CONFIG_COUNT"] = "5"
    env["GIT_CONFIG_KEY_0"] = "lfs.storage"
    env["GIT_CONFIG_VALUE_0"] = lfs_dir
    env["GIT_CONFIG_KEY_1"] = "filter.lfs.clean"
    env["GIT_CONFIG_VALUE_1"] = "git-lfs clean -- %f"
    env["GIT_CONFIG_KEY_2"] = "filter.lfs.smudge"
    env["GIT_CONFIG_VALUE_2"] = "git-lfs smudge -- %f"
    env["GIT_CONFIG_KEY_3"] = "filter.lfs.process"
    env["GIT_CONFIG_VALUE_3"] = "git-lfs filter-process"
    env["GIT_CONFIG_KEY_4"] = "filter.lfs.required"
    env["GIT_CONFIG_VALUE_4"] = "true"
    return env


def _ensure_lfs_configured(env: dict) -> bool:
    """确保 git 认识 lfs filter。

    git-lfs 装好不等于能用：必须有 filter.lfs.clean/smudge/process 这段配置。
    缺了它 `git lfs pull` 会打印 "Skipping object checkout, Git LFS is not
    installed for this repository" 然后以退出码 0 结束 —— 什么都不下载，
    也不报错。

    先看不带 --global 的完整配置视图：_git_env() 已经把 filter.lfs.* 通过
    GIT_CONFIG_COUNT 注入进环境，正常情况下这里直接命中，根本不用跑
    `git lfs install`。没命中才回退去装一遍（裸机场景）。
    """
    try:
        def _probe(scope_arg: list) -> str:
            r = subprocess.run(
                ["git", "config"] + scope_arg + ["--get-regexp", r"^filter\.lfs"],
                env=env, capture_output=True, text=True, timeout=20,
            )
            return r.stdout or ""

        # 环境注入的配置在默认视图里就能看到
        if "filter.lfs.process" in _probe([]):
            return True

        # 回退：真的没有，试着 install 一次（写全局配置，裸机部署走这条路）
        subprocess.run(
            ["git", "lfs", "install"],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        return "filter.lfs.process" in _probe(["--global"])
    except Exception:
        return False


def _git_lfs_available(env: dict) -> bool:
    """确认 git-lfs 真的可执行。返回 False 时上层应直接报错而不是产出残缺 zip。"""
    import shutil as _sh

    path = env.get("PATH", "")
    resolved = _sh.which("git-lfs", path=path)
    if resolved:
        return True
    try:
        subprocess.run(
            ["git", "lfs", "version"],
            env=env, capture_output=True, timeout=15, check=True,
        )
        return True
    except Exception:
        return False


def _kill_group(pgid: int, force: bool = False) -> None:
    """杀掉整个进程组。

    只 kill 主进程是不够的：`git clone` 会 fork 出 `git-remote-https`，
    `git lfs pull` 会 fork 出 `git-lfs`。这些子进程会变成孤儿继续跑，
    继续吃带宽和磁盘，表现为「任务显示已失败但机器还在忙」。
    用进程组一次性清干净。
    """
    if pgid <= 0:
        return
    try:
        os.killpg(pgid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return
    if force:
        return
    # 给 2 秒优雅退出，还在就强杀
    limit = time.monotonic() + 2.0
    while time.monotonic() < limit:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, OSError):
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _stream_proc(
    cmd: list[str],
    cwd: str | None,
    on_line,
    timeout: float,
    env: dict,
    job: Job | None = None,
    lock: Lock | None = None,
) -> int:
    """跑子进程并把每一行（含 \\r 刷新的进度行）实时喂给 on_line。

    两个刻意的实现选择：

    1) 用 select + 非阻塞 os.read，而不是 `proc.stdout.read(1)`。
       阻塞读在子进程**完全不输出**时会永久卡住，循环体里的超时检查就永远
       执行不到 —— 等于超时保护失效。git 在网络卡死、被静默限流、或 LFS
       服务端挂起时正是这种情况。

    2) 子进程用 start_new_session=True 起在自己的进程组里，超时/被杀时用
       killpg 清掉整组，避免留下 git-remote-https / git-lfs 孤儿进程。
    """
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=env,
        bufsize=0,
        start_new_session=True,
    )

    pgid = 0
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    if job is not None and lock is not None:
        with lock:
            job.pgid = pgid

    deadline = time.monotonic() + timeout
    tail: list[str] = []
    pending = bytearray()
    timed_out = False
    rc = -1

    def emit(raw: bytes) -> None:
        for chunk in _RE_LINE_SPLIT.split(raw):
            line = chunk.decode("utf-8", "replace").strip()
            if not line:
                continue
            tail.append(line)
            if len(tail) > 40:
                tail.pop(0)
            try:
                on_line(line)
            except Exception:
                # 回调出错不能让整个打包流程挂掉
                pass

    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                ready, _, _ = select.select([fd], [], [], min(1.0, remaining))
            except (OSError, ValueError):
                break

            if ready:
                try:
                    data = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not data:
                    break  # EOF
                pending.extend(data)
                # 只处理最后一个换行/回车之前的完整行，其余留到下次
                cut = max(pending.rfind(b"\n"), pending.rfind(b"\r"))
                if cut >= 0:
                    emit(bytes(pending[:cut]))
                    del pending[: cut + 1]
            elif proc.poll() is not None:
                # 没有新数据且进程已退出，把管道里剩下的读干净
                try:
                    while True:
                        data = os.read(fd, 65536)
                        if not data:
                            break
                        pending.extend(data)
                except (BlockingIOError, OSError):
                    pass
                break

        if pending:
            emit(bytes(pending))
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass

        # 无论如何都要确保进程组被清理干净
        if proc.poll() is None:
            _kill_group(pgid)
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_group(pgid, force=True)
            proc.kill()
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                rc = -9

        if job is not None and lock is not None:
            with lock:
                job.pgid = 0

    if timed_out:
        raise JobError(
            f"操作超时（超过 {int(timeout)} 秒），可能是仓库太大或网络太慢。"
        )

    if rc != 0:
        # 把最后几行带回给调用方，用于翻译成人话
        raise JobError("GITFAIL::" + "\n".join(tail[-12:]))
    return rc


_FAIL_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"repository .* not found|Repository not found|404", re.I),
     "找不到这个仓库。请检查链接是否正确，或者它可能是私有仓库"
     "（本服务只支持公开仓库）。"),
    (re.compile(r"could not read Username|Authentication failed|terminal prompts disabled", re.I),
     "这是私有仓库，本服务只能下载公开仓库。"),
    (re.compile(r"Remote branch .* not found|not our ref|couldn't find remote ref", re.I),
     "这个仓库没有你指定的分支或标签，请检查链接里的分支名。"),
    (re.compile(r"RPC failed|early EOF|curl \d+|Connection reset|timed out", re.I),
     "网络中断或 GitHub 响应超时，请稍后重试。"),
    (re.compile(r"filename too long|Filename too long", re.I),
     "仓库里有文件名过长，当前文件系统不支持，请联系管理员。"),
    (re.compile(r"No space left", re.I),
     "服务器磁盘空间不足，请联系管理员。"),
    (re.compile(r"this exceeds GitHub's file size limit|GH001", re.I),
     "仓库里存在超过 GitHub 单文件限制的文件，原仓库本身可能就不完整。"),
    (re.compile(r"smudge|LFS", re.I),
     "拉取 LFS 大文件失败，请稍后重试。"),
]


def translate_git_error(raw: str) -> str:
    """把 git 的 fatal 输出翻译成用户能看懂的话。"""
    if raw.startswith("GITFAIL::"):
        raw = raw[len("GITFAIL::"):]
    for pattern, human in _FAIL_RULES:
        if pattern.search(raw):
            return human
    # 兜底：给最后一行技术信息，但明确说是技术细节
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    tail = lines[-1] if lines else "未知错误"
    if len(tail) > 160:
        tail = tail[:160] + "…"
    return f"下载失败。技术细节：{tail}"


def query_repo_size_mb(slug: str, timeout: float = 20) -> float | None:
    """用 GitHub API 预判仓库体积（KB → MB）。失败返回 None（不阻塞流程）。"""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{slug}",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ghzip/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        size_kb = data.get("size")
        if isinstance(size_kb, (int, float)):
            return float(size_kb) / 1024.0
    except Exception:
        return None
    return None


def find_lfs_pointers(root: str) -> list[str]:
    """找出残留的 LFS 指针文件 —— 说明 lfs pull 没把内容换出来。"""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                if os.path.getsize(full) > 1024:
                    continue  # 指针文件一定很小
                with open(full, "rb") as fh:
                    head = fh.read(64)
            except OSError:
                continue
            if head.startswith(b"version https://git-lfs"):
                found.append(os.path.relpath(full, root))
    return found


def make_zip(src_dir: str, out_path: str, include_git: bool = False) -> int:
    """把工作区打成 zip。compresslevel=1：LFS 多是二进制，压不动，快更重要。"""
    count = 0
    with zipfile.ZipFile(
        out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as zf:
        for dirpath, dirnames, filenames in os.walk(src_dir):
            if not include_git:
                if ".git" in dirnames:
                    dirnames.remove(".git")
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, src_dir)
                try:
                    zf.write(full, rel)
                    count += 1
                except OSError:
                    continue
    return count


def run_pack(
    job: Job,
    repo: RepoRef,
    cfg: dict,
    on_update,
    lock: Lock,
) -> None:
    """完整打包流程。on_update() 在每个阶段变化时调用，负责把状态写回。"""

    # 记住上一个阶段，只在阶段变化时写任务日志 —— 进度行每秒可能刷新好几次，
    # 全记下来会把日志冲垮，反而看不到关键信息。
    last_stage = [""]

    def upd(stage: str, percent: int, detail: str = "") -> None:
        with lock:
            if stage != last_stage[0]:
                last_stage[0] = stage
                job.log(f"{stage}{' — ' + detail if detail else ''}")
            job.stage = stage
            job.percent = max(0, min(100, percent))
            job.detail = detail
            # 看门狗靠这个判断任务是否卡死，所以每次进度更新都要刷新
            job.last_update_ts = time.time()
        on_update()

    work_root = Path(cfg["storage"]["work_dir"]).resolve()
    cache_dir = Path(cfg["storage"]["cache_dir"]).resolve()
    lfs_dir = Path(cfg["storage"]["lfs_dir"]).resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    lfs_dir.mkdir(parents=True, exist_ok=True)

    env = _git_env(str(lfs_dir))
    limits = cfg["limits"]

    # ---------- 1. 预检体积 ----------
    upd("正在检查仓库信息", 3, repo.display())
    size_mb = query_repo_size_mb(repo.slug)
    if size_mb is not None:
        upd("正在检查仓库信息", 5, f"仓库约 {size_mb:.1f} MB")
        if size_mb > limits["max_repo_size_mb"]:
            raise JobError(
                f"这个仓库大约 {size_mb:.0f} MB，超过了 "
                f"{limits['max_repo_size_mb']} MB 的上限，请联系管理员调整。"
            )
    else:
        upd("正在检查仓库信息", 5, "体积未知，继续尝试")

    work_dir = work_root / job.id
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        # ---------- 2. git clone ----------
        branch_note = f"（分支 {repo.ref}）" if repo.ref else ""
        upd("正在克隆仓库", 8, f"{repo.slug}{branch_note}")

        cmd = ["git", "clone", "--depth", "1", "--progress", "--no-tags"]
        if repo.ref:
            cmd += ["--branch", repo.ref]
        # -- 之后的一切都当作位置参数，防止参数注入
        cmd += ["--", repo.clone_url, str(work_dir)]

        def on_clone_line(line: str) -> None:
            m = _RE_RECEIVING.search(line)
            if m:
                pct = int(m.group(1))
                upd("正在克隆仓库", 8 + int(pct * 0.42), f"接收文件 {pct}%")
                return
            m = _RE_RESOLVING.search(line)
            if m:
                pct = int(m.group(1))
                upd("正在克隆仓库", 50 + int(pct * 0.04), f"处理差异 {pct}%")
                return
            m = _RE_COMPRESSING.search(line)
            if m:
                pct = int(m.group(1))
                upd("正在克隆仓库", 45 + int(pct * 0.05), f"压缩 {pct}%")
                return
            if line.startswith("Cloning into"):
                upd("正在克隆仓库", 9, "已连接 GitHub")

        try:
            job.log("$ " + " ".join(cmd))
            _stream_proc(
                cmd, None, on_clone_line,
                limits["clone_timeout_seconds"], env,
                job=job, lock=lock,
            )
        except JobError as e:
            raise JobError(translate_git_error(str(e)))

        upd("正在克隆仓库", 55, "仓库已下载")

        # 从实际 clone 下来的仓库里读 HEAD SHA。
        # 这比 GitHub API 可靠（API 会限流、会超时），也保证缓存键与内容一致。
        real_sha = ""
        try:
            real_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=str(work_dir), env=env, text=True,
                stderr=subprocess.DEVNULL, timeout=20,
            ).strip()
        except Exception:
            real_sha = ""
        with lock:
            job._digest = real_sha
        if real_sha:
            job.log(f"HEAD = {real_sha}")
            upd("正在克隆仓库", 56, f"版本 {real_sha[:8]}")
        else:
            job.log("未能读取 HEAD SHA，缓存键退化为 ref/HEAD")

        # ---------- 3. git lfs pull ----------
        # 精确判断：只有 .gitattributes 里真的声明了 filter=lfs 才算用 LFS。
        # 光有 .gitattributes 文件不算 —— 很多仓库只用它做换行符规范化。
        has_lfs = False
        _ga = work_dir / ".gitattributes"
        if _ga.exists():
            try:
                has_lfs = "filter=lfs" in _ga.read_text(errors="ignore")
            except OSError:
                has_lfs = False

        # 用了 LFS 但服务端没有 git-lfs：git 会静默留下指针文件，产物是残缺包。
        # 宁可明确报错，也不能给用户一个看起来成功、实际少文件的结果。
        if has_lfs and not _git_lfs_available(env):
            raise JobError(
                "服务端还没有安装 git-lfs，无法下载这个仓库的大文件。"
                "请联系管理员安装 git-lfs 后重试。"
            )

        lfs_note = ""
        if has_lfs:
            upd("正在拉取大文件", 58, "检测到 .gitattributes，准备拉 LFS 对象")

            # 先补齐 filter.lfs 配置，否则下面的 pull 会静默空转
            if not _ensure_lfs_configured(env):
                raise JobError(
                    "服务端的 git-lfs 没有正确初始化（缺少 filter.lfs 配置），"
                    "请联系管理员执行 `git lfs install`。"
                )

            def on_lfs_line(line: str) -> None:
                m = _RE_LFS_DL.search(line)
                if m:
                    pct = int(m.group(1))
                    sm = _RE_LFS_SIZE.search(line)
                    extra = f" {sm.group(1)}{sm.group(2)}/s" if sm else ""
                    upd("正在拉取大文件", 58 + int(pct * 0.30),
                        f"下载中 {pct}%{extra}")
                    return
                if "LFS" in line or "lfs" in line:
                    if len(line) < 90:
                        upd("正在拉取大文件", job.percent, line)

            try:
                # 注意：git lfs pull 不接受 --progress 参数。
                # 传了它会打印整页 usage 然后以退出码 0 退出，一个对象都不下载。
                _stream_proc(
                    ["git", "lfs", "pull"],
                    str(work_dir), on_lfs_line,
                    limits["lfs_timeout_seconds"], env,
                    job=job, lock=lock,
                )
            except JobError as e:
                # LFS 失败不直接判死，先看是否真的留下了指针文件
                lfs_note = translate_git_error(str(e))

            # ---------- 4. 验证指针是否都换成了真实内容 ----------
            upd("正在校验文件完整性", 88, "检查 LFS 指针是否已展开")
            leftovers = find_lfs_pointers(str(work_dir))
            job.log(
                f"LFS 指针残留 {len(leftovers)} 个"
                if leftovers else "LFS 内容校验通过，无指针残留"
            )
            if leftovers:
                sample = "、".join(leftovers[:3])
                more = f" 等 {len(leftovers)} 个" if len(leftovers) > 3 else ""
                raise JobError(
                    f"有文件没能下载成真实内容，仍是 LFS 指针：{sample}{more}。"
                    + (f" 原因：{lfs_note}" if lfs_note else "")
                )
        else:
            upd("正在校验文件完整性", 88, "仓库未使用 LFS")

        # ---------- 5. 打包 ----------
        upd("正在打包", 92, "压缩文件")
        # 缓存键优先用真实 commit SHA，保证「同一份内容只有一个缓存文件」。
        # 退化顺序：SHA → 用户指定的 ref → HEAD
        if real_sha:
            tag = real_sha[:12]
        elif repo.ref:
            tag = re.sub(r"[^A-Za-z0-9_.-]", "_", repo.ref)[:40]
        else:
            tag = "HEAD"
        zip_name = f"{repo.owner}__{repo.repo}__{tag}.zip"
        out_path = cache_dir / zip_name

        tmp_path = cache_dir / (zip_name + ".part")
        n = make_zip(
            str(work_dir), str(tmp_path),
            include_git=bool(cfg["github"].get("include_git_dir", False)),
        )
        os.replace(tmp_path, out_path)

        size = out_path.stat().st_size
        job.log(f"打包完成：{n} 个文件，{size / 1048576:.2f} MB → {zip_name}")
        with lock:
            job.zip_path = str(out_path)
            job.zip_name = f"{repo.owner}-{repo.repo}-{tag}.zip"
            job.zip_size = size
            job.percent = 100
            job.stage = "完成"
            job.detail = f"{n} 个文件，{size / 1048576:.1f} MB"
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        job.log("临时工作区已清理")
