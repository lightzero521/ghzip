"""配置：默认值、加载、写回。

配置文件是**唯一**的配置来源 —— 不读环境变量，Docker 部署也只通过挂载这个
文件来配置，避免出现「配置到底在哪改」的两套逻辑。

tomllib 只能读不能写，而管理页要能改配置（密码、标题、并发数等），所以下面
自己实现了写回。写回不是整文件重生成，而是定位到 `[section]` 里的目标 key 做
**行级替换** —— 这样用户手写的注释、排版、以及我们没用到的自定义项都保留。
"""

import os
import re
import secrets
import tomllib
from pathlib import Path

# ---------------------------------------------------------------- 默认值

# 这里是全部可配置项的唯一清单。config.toml 缺项时自动补上这里的值，
# 所以升级加了新配置项也不会让老配置文件跑不起来。
DEFAULTS: dict = {
    "server": {
        # 监听地址。0.0.0.0 = 所有网卡
        "host": "0.0.0.0",
        # 监听端口。Docker 用 host 网络时改这里即可，不用改 compose
        "port": 8091,
    },
    "ui": {
        "title": "GitHub 仓库下载",
        "subtitle": "支持 LFS 大文件 · 打包成完整的 zip",
        # 前台是否显示「最近打包」列表
        "show_history": True,
        # 最近打包列表最多显示多少条
        "history_limit": 30,
    },
    "limits": {
        # 单仓库大小上限（MB），用 GitHub API 的 size 字段预判
        "max_repo_size_mb": 2048,
        # 同时进行的打包任务数
        "max_concurrent_jobs": 2,
        # 单个任务总超时（秒）
        "job_timeout_seconds": 1200,
        # git clone 超时（秒）
        "clone_timeout_seconds": 900,
        # git lfs pull 超时（秒）
        "lfs_timeout_seconds": 900,
        # 内存里最多保留多少个任务记录
        "max_jobs_in_memory": 200,
        # 任务多久没有进度更新就算「疑似卡死」（秒）。
        # 看门狗对这个时长的任务先告警，超过 2 倍就杀掉进程组。
        "stall_threshold_seconds": 180,
    },
    "storage": {
        "cache_dir": "data/cache",
        "work_dir": "data/work",
        "lfs_dir": "data/lfs",
        # zip 缓存保留时长（小时），0 = 永久
        "cache_ttl_hours": 168,
        # 缓存总容量上限（GB），超出后清理最旧的
        "max_cache_gb": 50,
    },
    "github": {
        # SSRF 白名单，只允许这些域名
        "allowed_hosts": ["github.com", "www.github.com"],
        # 是否把 .git 目录也打进 zip。默认排除 —— 可能几百 MB 且大多数人不需要
        "include_git_dir": False,
    },
    "admin": {
        # 管理密码。默认 admin，登录后可在管理页「配置」里改。
        # 改成空字符串 = 关闭整个管理功能（/admin 返回 404）
        "password": "admin",
        # 登录会话有效期（小时）
        "session_hours": 12,
        # 连续登录失败多少次锁定
        "max_login_fails": 5,
        # 锁定时长（分钟）
        "lockout_minutes": 5,
        # 管理页是否允许重试任务
        "allow_retry": True,
        # 管理页是否允许清理缓存
        "allow_purge": True,
    },
    "logging": {
        "level": "INFO",
        # 每个任务在内存里保留多少行日志
        "job_log_lines": 500,
    },
}

# ---------------------------------------------------------------- 合并 / 加载


def _deep_merge(base: dict, override: dict) -> dict:
    """把 override 合并到 base 上，返回新字典（不改动入参）。"""
    out = dict(base)
    for key, val in override.items():
        cur = out.get(key)
        if isinstance(cur, dict) and isinstance(val, dict):
            out[key] = _deep_merge(cur, val)
        else:
            out[key] = val
    return out


def config_path_default() -> Path:
    return Path(__file__).resolve().parent / "config.toml"


def load(path: str | Path) -> dict:
    """读配置，缺项用默认值补齐，相对路径按**配置文件所在目录**解析。

    路径按配置文件位置解析而不是按代码目录，是为了让 Docker 挂载更自然：
    配置文件挂到哪，data/ 就落在它旁边。
    """
    path = Path(path).resolve()
    raw: dict = {}
    if path.exists():
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)

    cfg = _deep_merge(DEFAULTS, raw)

    base = path.parent
    for key in ("cache_dir", "work_dir", "lfs_dir"):
        val = str(cfg["storage"][key])
        if not os.path.isabs(val):
            cfg["storage"][key] = str((base / val).resolve())

    cfg["_config_path"] = str(path)
    return cfg


# ---------------------------------------------------------------- 写回 TOML


def _toml_string(s: str) -> str:
    """把 Python 字符串序列化成 TOML basic string。

    转义规则与 JSON 字符串基本一致，所以按 JSON 的方式手写一遍即可，
    不必引入 tomli-w。
    """
    parts = ['"']
    for ch in s:
        if ch == '"':
            parts.append('\\"')
        elif ch == "\\":
            parts.append("\\\\")
        elif ch == "\n":
            parts.append("\\n")
        elif ch == "\r":
            parts.append("\\r")
        elif ch == "\t":
            parts.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            parts.append(f"\\u{ord(ch):04X}")
        else:
            parts.append(ch)
    parts.append('"')
    return "".join(parts)


def toml_value(v) -> str:
    """单个值转 TOML 字面量。bool 必须排在 int 前面判断。"""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        return _toml_string(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    raise TypeError(f"不支持写回 TOML 的类型：{type(v).__name__}")


def set_value(path: str | Path, section: str, key: str, value) -> bool:
    """把 `[section]` 下的 `key` 改成 value，保留文件其余全部内容和注释。

    返回 True 表示真的改了文件。找不到该 section 时返回 False —— 调用方
    应把它当成「配置文件被改坏了」处理，而不是静默忽略。
    """
    path = Path(path)
    if not path.exists():
        return False

    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    header_re = re.compile(r"^\s*\[([^\]]+)\]\s*$")
    key_re = re.compile(r"^\s*" + re.escape(key) + r"\s*=")

    sec_start = None
    sec_end = len(lines)
    for i, line in enumerate(lines):
        m = header_re.match(line)
        if not m:
            continue
        if sec_start is not None:
            sec_end = i
            break
        if m.group(1).strip() == section:
            sec_start = i

    if sec_start is None:
        return False

    new_line = f"{key} = {toml_value(value)}\n"

    for i in range(sec_start + 1, sec_end):
        if key_re.match(lines[i]):
            # 只在值真的变了时才动文件，避免每次启动都刷新 mtime
            old = lines[i]
            if old.rstrip("\r\n") == new_line.rstrip("\n"):
                return False
            # 缩进沿用原行，其余重写（行尾注释不保留 —— 本项目的模板里
            # 说明性注释都写在上一行，行尾不留注释）
            indent = re.match(r"^(\s*)", old).group(1)
            lines[i] = f"{indent}{new_line}"
            path.write_text("".join(lines), encoding="utf-8")
            return True

    # 该 section 里还没有这个 key：插到 section 最后一个非空行之后
    insert_at = sec_start + 1
    for i in range(sec_start + 1, sec_end):
        if lines[i].strip():
            insert_at = i + 1
    if insert_at > 0 and not lines[insert_at - 1].endswith(("\n", "\r")):
        lines[insert_at - 1] += "\n"
    lines.insert(insert_at, new_line)
    path.write_text("".join(lines), encoding="utf-8")
    return True


def set_many(path: str | Path, changes: dict[str, dict]) -> list[str]:
    """批量改配置。changes 形如 {"admin": {"password": "x"}}。

    返回真正被改动的 "section.key" 列表，方便给管理页回显。
    """
    changed: list[str] = []
    for section, kv in changes.items():
        for key, val in kv.items():
            if set_value(path, section, key, val):
                changed.append(f"{section}.{key}")
    return changed


# ---------------------------------------------------------------- 管理密码


def ensure_admin_password(cfg: dict) -> str | None:
    """已废弃：现在是纯 Docker 部署，默认密码固定为 admin。

    保留这个函数只是为了让外部导入不炸；真正的默认值在 DEFAULTS 里，
    启动时不再生成随机密码，也不再改写配置文件。
    """
    return None


def redacted(cfg: dict) -> dict:
    """给管理页展示用的脱敏副本。"""
    out = _deep_merge({}, cfg)
    out.pop("_config_path", None)
    if out.get("admin", {}).get("password"):
        out["admin"]["password"] = "********"
    return out
