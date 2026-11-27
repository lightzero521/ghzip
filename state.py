"""进程内共享状态。

app.py 和 admin_api.py 都要访问这些，抽出来避免循环导入。
注意 CFG 是同一个 dict 对象，改配置时请原地更新（`CFG.update(...)`），
不要重新赋值，否则别的模块手里的引用会指向旧字典。
"""

import threading
import time

import auth
import worker

# 全部任务记录（内存）
JOBS: dict[str, worker.Job] = {}
JOBS_LOCK = threading.Lock()

# 当前生效的配置
CFG: dict = {}

# 打包线程池，main() 里创建
POOL = None

# 管理会话与登录限流
SESSIONS = auth.SessionStore()

# 服务启动时间，用于算运行时长
SERVER_START = time.time()

# 看门狗线程句柄
WATCHDOG = None

# 记录每个任务被杀的原因，供 worker 结束后回填
KILL_NOTES: dict[str, str] = {}

# app.py 启动时注入：submit_job(repo, raw_url, client_ip="", retry_of="") -> Job
# 放在这里是为了让 admin_api 能触发「重试」而不必 import app（会循环导入）
SUBMIT_JOB = None
