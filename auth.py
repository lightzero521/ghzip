"""管理页认证：单密码 + HttpOnly Cookie 会话。

按需求做成「无需用户名，仅需管理密码」：

- 登录成功发一个随机 token 放 HttpOnly Cookie，服务端内存里记账
- token 用 hmac.compare_digest 比对密码，防时序攻击
- 同一 IP 连续失败达到阈值就锁定一段时间，挡暴力破解
- 配置里 password 为空时管理功能整体禁用（返回 404），绝不留「没密码就能进」

安全前提：本服务走 HTTP 时密码是明文传输的。内网可接受，若要跨网络访问
必须套 TLS 反代。这一点在 README 里也有警告。
"""

import hmac
import secrets
import threading
import time
from dataclasses import dataclass

COOKIE_NAME = "ghzip_admin"

# 失败记录最多保留多久（秒），超过就没必要记着了
_FAIL_WINDOW = 3600.0


@dataclass
class Session:
    token: str
    client_ip: str
    created_at: float
    expires_at: float

    def expired(self) -> bool:
        return time.time() >= self.expires_at


class AuthError(Exception):
    """认证失败，message 直接展示给使用者。"""


class SessionStore:
    """会话与登录限流。全程加锁，因为 FastAPI 的同步路由跑在线程池里。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        # ip -> 最近失败的时间戳列表
        self._fails: dict[str, list[float]] = {}
        # ip -> 锁定到期时间
        self._locked_until: dict[str, float] = {}

    # ------------------------------------------------------------ 会话

    def create(self, client_ip: str, hours: float) -> Session:
        token = secrets.token_urlsafe(32)
        now = time.time()
        sess = Session(
            token=token,
            client_ip=client_ip,
            created_at=now,
            expires_at=now + max(0.1, hours) * 3600.0,
        )
        with self._lock:
            self._purge_locked()
            self._sessions[token] = sess
        return sess

    def get(self, token: str | None) -> Session | None:
        if not token:
            return None
        with self._lock:
            sess = self._sessions.get(token)
            if sess is None:
                return None
            if sess.expired():
                self._sessions.pop(token, None)
                return None
            return sess

    def drop(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def drop_all(self) -> int:
        """清掉所有会话（改密码后调用，强制所有人重新登录）。"""
        with self._lock:
            n = len(self._sessions)
            self._sessions.clear()
            return n

    def count(self) -> int:
        with self._lock:
            self._purge_locked()
            return len(self._sessions)

    def _purge_locked(self) -> None:
        """清理过期会话。调用方必须已持锁。"""
        now = time.time()
        for tok in [t for t, s in self._sessions.items() if s.expires_at <= now]:
            self._sessions.pop(tok, None)

    # ------------------------------------------------------------ 限流

    def locked_remaining(self, client_ip: str) -> float:
        """返回剩余锁定秒数，0 表示未锁定。"""
        with self._lock:
            until = self._locked_until.get(client_ip, 0.0)
            left = until - time.time()
            if left <= 0:
                self._locked_until.pop(client_ip, None)
                return 0.0
            return left

    def note_failure(
        self, client_ip: str, max_fails: int, lockout_minutes: float
    ) -> float:
        """记一次失败。触发锁定时返回锁定秒数，否则返回 0。"""
        now = time.time()
        with self._lock:
            hist = [t for t in self._fails.get(client_ip, []) if now - t < _FAIL_WINDOW]
            hist.append(now)
            self._fails[client_ip] = hist
            if max_fails > 0 and len(hist) >= max_fails:
                lock_secs = max(0.0, lockout_minutes) * 60.0
                self._locked_until[client_ip] = now + lock_secs
                self._fails[client_ip] = []
                return lock_secs
            return 0.0

    def note_success(self, client_ip: str) -> None:
        with self._lock:
            self._fails.pop(client_ip, None)
            self._locked_until.pop(client_ip, None)

    def fail_count(self, client_ip: str) -> int:
        with self._lock:
            now = time.time()
            return len([t for t in self._fails.get(client_ip, []) if now - t < _FAIL_WINDOW])


def check_password(expected: str, given: str) -> bool:
    """常数时间比较，避免通过响应时间猜密码。"""
    if not expected:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), given.encode("utf-8"))


def client_ip(request) -> str:
    """取真实来源 IP。

    只信任 X-Forwarded-For 的第一段（反代场景）。没有反代时这就是直连地址。
    """
    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    real = request.headers.get("x-real-ip") or ""
    if real.strip():
        return real.strip()
    return request.client.host if request.client else "unknown"
