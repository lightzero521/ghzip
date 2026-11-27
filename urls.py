"""GitHub 仓库 URL 解析与安全校验。

所有外部输入必须经过这里，绝不把用户字符串直接拼进 git 命令。
"""

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

# GitHub 允许的 owner/repo 字符
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")

# 明确禁止的值（目录穿越 / git 参数注入）
_FORBIDDEN_NAMES = {".", "..", "-", "--"}

# ref（分支/tag/commit）允许的字符。Git 的 ref 规则禁止 ~ ^ : ? * [ \ 空格
_REF_RE = re.compile(r"^[A-Za-z0-9_.\-/]{1,200}$")

# 这些是 GitHub 的功能路径段，出现时说明后面的不是分支名
_RESERVED_SEGMENTS = {
    "tree", "blob", "raw", "blame", "commits", "commit", "pulls", "pull",
    "issues", "issue", "releases", "release", "archive", "wiki", "settings",
    "actions", "tags", "branches", "network", "graphs", "pulse", "labels",
    "milestones", "projects", "discussions", "security", "compare", "forks",
    "stargazers", "watchers", "contributors", "activity",
}


class RepoUrlError(ValueError):
    """URL 解析失败。str(e) 可直接展示给用户。"""


@dataclass(frozen=True)
class RepoRef:
    owner: str
    repo: str
    ref: str | None = None  # None 表示用仓库默认分支

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def clone_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}.git"

    def display(self) -> str:
        return f"{self.slug}@{self.ref}" if self.ref else self.slug


def _clean_name(value: str, kind: str) -> str:
    if not value:
        raise RepoUrlError(f"链接里缺少{kind}。")
    if not _NAME_RE.match(value):
        raise RepoUrlError(
            f"{kind}「{value}」含有不支持的字符。"
            f"只允许字母、数字、下划线、连字符和点。"
        )
    if value in _FORBIDDEN_NAMES:
        raise RepoUrlError(f"{kind}「{value}」不合法。")
    return value


def _clean_ref(value: str) -> str:
    value = value.strip().strip("/")
    if not value:
        raise RepoUrlError("链接里的分支名是空的。")
    if not _REF_RE.match(value):
        raise RepoUrlError(f"分支名「{value}」含有不支持的字符。")
    if ".." in value:
        raise RepoUrlError("分支名里不能包含「..」。")
    return value


def parse_repo_url(raw: str, allowed_hosts: list[str]) -> RepoRef:
    """把用户粘进来的一坨文本解析成 (owner, repo, ref)。

    能吃下这些格式：
        https://github.com/owner/repo
        https://github.com/owner/repo.git
        github.com/owner/repo                    （无协议）
        https://github.com/owner/repo/
        https://github.com/owner/repo?tab=readme （带查询）
        https://github.com/owner/repo/tree/main/sub/dir
        https://github.com/owner/repo/releases/tag/v1.0
        https://www.github.com/owner/repo
    """
    if not raw or not raw.strip():
        raise RepoUrlError("请先粘贴 GitHub 仓库链接。")

    text = raw.strip()

    # 去掉 fragment 和首尾空白
    text = text.split("#", 1)[0]

    # 没写协议时补上，让 urlparse 能正确拆 host
    if "://" not in text:
        text = "https://" + text.lstrip("/")

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()

    if not host:
        raise RepoUrlError("看不懂这个链接，请确认它是 GitHub 仓库地址。")

    allowed = {h.lower() for h in allowed_hosts}
    if host not in allowed:
        raise RepoUrlError(
            f"只支持从 github.com 下载，当前链接指向「{host}」。"
        )

    # 路径分段（去掉空串，做一次 URL 解码防 %2e%2e 之类）
    segments = [unquote(s) for s in parsed.path.split("/") if s]
    if len(segments) < 2:
        raise RepoUrlError(
            "链接里没找到仓库名。正确格式类似 "
            "https://github.com/owner/repo"
        )

    owner = _clean_name(segments[0], "用户名")
    repo = segments[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    repo = _clean_name(repo, "仓库名")

    rest = segments[2:]
    ref: str | None = None

    if rest:
        head = rest[0].lower()

        # /releases/tag/<tag>
        if head == "releases" and len(rest) >= 3 and rest[1].lower() == "tag":
            ref = _clean_ref("/".join(rest[2:]))

        # /compare/<a>...<b> —— 取后一个作为目标
        elif head == "compare" and len(rest) >= 2:
            target = rest[1]
            if "..." in target:
                target = target.split("...", 1)[1]
            if target:
                ref = _clean_ref(target)

        # /tree/<ref>/... 、/blob/<ref>/...
        elif head in {"tree", "blob"} and len(rest) >= 2:
            ref = _clean_ref(rest[1])

        # /archive/refs/heads/<ref>.zip 或 /archive/refs/tags/<ref>.zip
        elif head == "archive" and len(rest) >= 4 and rest[1].lower() == "refs":
            raw_ref = rest[3]
            for suffix in (".zip", ".tar.gz", ".tgz"):
                if raw_ref.endswith(suffix):
                    raw_ref = raw_ref[: -len(suffix)]
                    break
            if raw_ref:
                ref = _clean_ref(raw_ref)

        # 其它已知功能页（/commit/xxx、/pulls、/issues…）→ 忽略，用默认分支
        elif head in _RESERVED_SEGMENTS:
            ref = None

        # 其它情况：可能是 owner/repo/<branch> 这种简写，当作 ref
        else:
            ref = _clean_ref(rest[0])

    return RepoRef(owner=owner, repo=repo, ref=ref)
