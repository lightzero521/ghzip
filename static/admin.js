/* ghzip 管理页逻辑：原生 JS，无框架 */

const $ = (id) => document.getElementById(id);

const el = {
  loginView: $('login-view'),
  loginForm: $('login-form'),
  password: $('password'),
  loginBtn: $('login-btn'),
  loginError: $('login-error'),
  panelView: $('panel-view'),
  uptime: $('uptime'),
  btnRefresh: $('btn-refresh'),
  btnLogout: $('btn-logout'),
  stats: {
    running: $('stat-running'),
    queued: $('stat-queued'),
    stalled: $('stat-stalled'),
    done: $('stat-done'),
    failed: $('stat-failed'),
    disk: $('stat-disk'),
  },
  jobRows: $('job-rows'),
  jobsHint: $('jobs-hint'),
  autoRefresh: $('auto-refresh'),
  btnClearFinished: $('btn-clear-finished'),
  cacheCount: $('cache-count'),
  cachePath: $('cache-path'),
  cacheBytes: $('cache-bytes'),
  workCount: $('work-count'),
  workPath: $('work-path'),
  workBytes: $('work-bytes'),
  lfsCount: $('lfs-count'),
  lfsPath: $('lfs-path'),
  lfsBytes: $('lfs-bytes'),
  orphanBox: $('orphan-box'),
  btnStorageRefresh: $('btn-storage-refresh'),
  configForm: $('config-form'),
  configPathLine: $('config-path-line'),
  btnSaveConfig: $('btn-save-config'),
  configMsg: $('config-msg'),
  logBox: $('log-box'),
  logLines: $('log-lines'),
  btnLogRefresh: $('btn-log-refresh'),
  modal: $('modal'),
  modalTitle: $('modal-title'),
  modalBody: $('modal-body'),
  modalClose: $('modal-close'),
  toast: $('toast'),
};

let currentTab = 'jobs';
let jobsTimer = null;
let configCache = null;

// ---------------------------------------------------------------- 工具

function fmtBytes(n) {
  if (n == null) return '–';
  if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GB';
  if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
  return n + ' B';
}

function fmtDur(sec) {
  if (sec == null) return '–';
  sec = Math.round(sec);
  if (sec < 60) return sec + 's';
  if (sec < 3600) return Math.floor(sec / 60) + 'm' + String(sec % 60).padStart(2, '0') + 's';
  return Math.floor(sec / 3600) + 'h' + String(Math.floor((sec % 3600) / 60)).padStart(2, '0') + 'm';
}

let toastTimer = null;
function toast(msg, kind) {
  el.toast.textContent = msg;
  el.toast.className = 'toast' + (kind ? ' ' + kind : '');
  el.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.toast.hidden = true; }, 2600);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  });
  let body = null;
  try { body = await res.json(); } catch { /* 可能是空响应 */ }
  if (res.status === 401) {
    showLogin();
    throw new Error('登录已过期，请重新登录');
  }
  if (!res.ok) {
    throw new Error((body && body.detail) || `请求失败（HTTP ${res.status}）`);
  }
  return body;
}

// ---------------------------------------------------------------- 登录

function showLogin() {
  stopJobsPolling();
  el.panelView.hidden = true;
  el.loginView.hidden = false;
  el.password.focus();
}

function showPanel() {
  el.loginView.hidden = true;
  el.panelView.hidden = false;
  refreshAll();
  startJobsPolling();
}

el.loginForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  el.loginError.hidden = true;
  el.loginBtn.disabled = true;
  el.loginBtn.textContent = '登录中…';
  try {
    await api('/api/admin/login', {
      method: 'POST',
      body: JSON.stringify({ password: el.password.value }),
    });
    el.password.value = '';
    showPanel();
  } catch (e) {
    el.loginError.textContent = e.message;
    el.loginError.hidden = false;
  } finally {
    el.loginBtn.disabled = false;
    el.loginBtn.textContent = '登录';
  }
});

el.btnLogout.addEventListener('click', async () => {
  try { await api('/api/admin/logout', { method: 'POST' }); } catch { /* 忽略 */ }
  showLogin();
  toast('已退出');
});

// ---------------------------------------------------------------- 标签页

document.querySelectorAll('.tab').forEach((tab) => {
  tab.addEventListener('click', () => {
    currentTab = tab.dataset.tab;
    document.querySelectorAll('.tab').forEach((t) =>
      t.classList.toggle('active', t === tab)
    );
    ['jobs', 'storage', 'config', 'logs'].forEach((name) => {
      const panel = $('tab-' + name);
      if (panel) panel.hidden = name !== currentTab;
    });
    if (currentTab === 'jobs') startJobsPolling();
    else stopJobsPolling();

    if (currentTab === 'storage') loadStorage();
    if (currentTab === 'config') loadConfig();
    if (currentTab === 'logs') loadLogs();
  });
});

// ---------------------------------------------------------------- 任务

function statusBadge(job) {
  if (job.stalled) return '<span class="badge badge-stalled">疑似卡死</span>';
  const map = {
    running: ['badge-running', '运行中'],
    done: ['badge-done', '完成'],
    failed: ['badge-failed', '失败'],
    queued: ['badge-queued', '排队'],
  };
  const [cls, label] = map[job.status] || ['badge-queued', job.status];
  return `<span class="badge ${cls}">${label}</span>`;
}

function renderJobs(data) {
  el.stats.running.textContent = data.running;
  el.stats.queued.textContent = data.queued;
  el.stats.stalled.textContent = data.stalled;
  el.stats.stalled.parentElement.classList.toggle('has-stall', data.stalled > 0);

  const done = data.items.filter((j) => j.status === 'done').length;
  const failed = data.items.filter((j) => j.status === 'failed').length;
  el.stats.done.textContent = done;
  el.stats.failed.textContent = failed;

  el.jobsHint.textContent =
    `共 ${data.total} 条记录 · 并发上限 ${data.concurrency} · ` +
    `卡死阈值 ${data.stall_threshold} 秒（超过 2 倍自动终止）`;

  if (!data.items.length) {
    el.jobRows.innerHTML =
      '<tr><td colspan="8" style="text-align:center;color:var(--text-faint);padding:28px">还没有任务</td></tr>';
    return;
  }

  el.jobRows.innerHTML = data.items.map((j) => {
    const detail = j.error
      ? `<span class="err-text" title="${esc(j.error)}">${esc(j.error)}</span>`
      : esc(j.detail || j.stage || '');
    const canKill = j.status === 'running' || j.status === 'queued';
    const canRetry = j.status === 'failed' || j.status === 'done';

    const actions = [];
    if (j.log_lines > 0) {
      actions.push(`<button class="btn btn-sm btn-ghost" data-act="logs" data-id="${j.id}">日志</button>`);
    }
    if (canKill) {
      actions.push(`<button class="btn btn-sm btn-danger" data-act="kill" data-id="${j.id}">终止</button>`);
    }
    if (canRetry) {
      actions.push(`<button class="btn btn-sm btn-ghost" data-act="retry" data-id="${j.id}">重试</button>`);
    }
    if (!canKill) {
      actions.push(`<button class="btn btn-sm btn-ghost" data-act="del" data-id="${j.id}">删除</button>`);
    }

    const refNote = j.ref ? `<div class="slug-sub">分支 ${esc(j.ref)}</div>` : '';
    const killedNote = j.killed
      ? `<div class="slug-sub" style="color:var(--danger)">${esc(j.kill_reason || '已终止')}</div>`
      : '';

    return `<tr>
      <td><div class="slug">${esc(j.slug)}</div>${refNote}${killedNote}</td>
      <td>${statusBadge(j)}</td>
      <td>
        <div class="bar ${j.stalled ? 'stalled' : ''}"><i style="width:${j.percent || 0}%"></i></div>
        <div class="pct">${j.percent || 0}%</div>
      </td>
      <td>${detail}</td>
      <td><span class="ip">${esc(j.client_ip || '–')}</span></td>
      <td><span class="dur">${fmtDur(j.elapsed)}</span></td>
      <td>${j.log_lines || 0} 行</td>
      <td><div class="row-actions">${actions.join('')}</div></td>
    </tr>`;
  }).join('');
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

async function loadJobs() {
  try {
    const data = await api('/api/admin/jobs');
    renderJobs(data);
  } catch (e) {
    if (!String(e.message).includes('重新登录')) toast(e.message, 'bad');
  }
}

function startJobsPolling() {
  stopJobsPolling();
  loadJobs();
  if (el.autoRefresh.checked) {
    jobsTimer = setInterval(loadJobs, 3000);
  }
}

function stopJobsPolling() {
  if (jobsTimer) {
    clearInterval(jobsTimer);
    jobsTimer = null;
  }
}

el.autoRefresh.addEventListener('change', () => {
  if (currentTab === 'jobs') startJobsPolling();
});

el.btnRefresh.addEventListener('click', () => refreshAll());

el.btnClearFinished.addEventListener('click', async () => {
  if (!confirm('清空所有已完成和失败的任务记录？缓存文件不会删除。')) return;
  try {
    const r = await api('/api/admin/jobs/clear-finished', { method: 'POST' });
    toast(`已清空 ${r.removed} 条记录`, 'ok');
    loadJobs();
  } catch (e) { toast(e.message, 'bad'); }
});

// 表格里的操作按钮（事件委托）
el.jobRows.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('button[data-act]');
  if (!btn) return;
  const { act, id } = btn.dataset;

  if (act === 'logs') return openJobLogs(id);

  if (act === 'kill') {
    if (!confirm('强制终止这个任务？会杀掉整个进程组（含 git 和 git-lfs 子进程）。')) return;
    btn.disabled = true;
    try {
      await api(`/api/admin/jobs/${id}/kill`, { method: 'POST' });
      toast('已发送终止信号', 'ok');
      loadJobs();
    } catch (e) { toast(e.message, 'bad'); btn.disabled = false; }
    return;
  }

  if (act === 'retry') {
    if (!confirm('重新打包这个仓库？会先删掉已有缓存。')) return;
    btn.disabled = true;
    try {
      const r = await api(`/api/admin/jobs/${id}/retry`, { method: 'POST' });
      toast('已重新入队', 'ok');
      loadJobs();
    } catch (e) { toast(e.message, 'bad'); btn.disabled = false; }
    return;
  }

  if (act === 'del') {
    if (!confirm('删除这条任务记录？（不影响已打包的 zip 文件）')) return;
    try {
      await api(`/api/admin/jobs/${id}`, { method: 'DELETE' });
      toast('已删除', 'ok');
      loadJobs();
    } catch (e) { toast(e.message, 'bad'); }
  }
});

async function openJobLogs(id) {
  el.modalTitle.textContent = '任务日志';
  el.modalBody.textContent = '加载中…';
  el.modal.hidden = false;
  try {
    const j = await api(`/api/admin/jobs/${id}`);
    el.modalTitle.textContent = `任务日志 · ${j.slug}`;
    const head = [
      `仓库: ${j.slug}${j.ref ? ' (分支 ' + j.ref + ')' : ''}`,
      `状态: ${j.status}  进度: ${j.percent}%  阶段: ${j.stage}`,
      `来源: ${j.client_ip || '未知'}  耗时: ${fmtDur(j.elapsed)}`,
      j.digest ? `commit: ${j.digest}` : '',
      j.error ? `错误: ${j.error}` : '',
      j.killed ? `终止原因: ${j.kill_reason}` : '',
      '─'.repeat(50),
    ].filter(Boolean);
    el.modalBody.textContent = head.concat(j.logs || []).join('\n');
  } catch (e) {
    el.modalBody.textContent = '加载失败：' + e.message;
  }
}

el.modalClose.addEventListener('click', () => { el.modal.hidden = true; });
el.modal.addEventListener('click', (ev) => {
  if (ev.target === el.modal) el.modal.hidden = true;
});

// ---------------------------------------------------------------- 存储

async function loadStorage() {
  try {
    const d = await api('/api/admin/storage');
    el.cacheCount.textContent = `${d.cache.count} 个文件` +
      (d.cache.partial_count ? `（+${d.cache.partial_count} 个半截）` : '');
    el.cachePath.textContent = d.cache.path;
    el.cacheBytes.textContent = fmtBytes(d.cache.bytes);

    el.workCount.textContent = `${d.work.count} 个目录` +
      (d.work.orphan_count ? `（${d.work.orphan_count} 个残留）` : '');
    el.workPath.textContent = d.work.path;
    el.workBytes.textContent = fmtBytes(d.work.bytes);

    el.lfsCount.textContent = `${d.lfs.objects} 个对象`;
    el.lfsPath.textContent = d.lfs.path;
    el.lfsBytes.textContent = fmtBytes(d.lfs.bytes);

    el.stats.disk.textContent = fmtBytes(d.disk.free);

    if (d.work.orphan_count > 0) {
      el.orphanBox.className = 'notice';
      el.orphanBox.textContent =
        `检测到 ${d.work.orphan_count} 个没有任务在用的临时工作区（多半是任务崩溃或被杀后残留），` +
        `共 ${fmtBytes(d.work.items.filter((i) => i.orphan).reduce((a, b) => a + b.bytes, 0))}，可以安全清理。`;
      el.orphanBox.hidden = false;
    } else {
      el.orphanBox.hidden = true;
    }
  } catch (e) { toast(e.message, 'bad'); }
}

el.btnStorageRefresh.addEventListener('click', loadStorage);

document.querySelectorAll('[data-purge]').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const target = btn.dataset.purge;
    const mode = btn.dataset.mode;
    const names = { cache: 'zip 缓存', work: '临时工作区', lfs: 'LFS 对象存储' };
    const label = mode === 'all'
      ? `全部清空${names[target]}？`
      : `清理${names[target]}中残留/过期的文件？`;
    if (!confirm(label + '\n\n这个操作不可撤销。')) return;

    btn.disabled = true;
    try {
      const r = await api('/api/admin/storage/purge', {
        method: 'POST',
        body: JSON.stringify({ target, mode, hours: 24 }),
      });
      toast(`已删除 ${r.removed} 项，释放 ${fmtBytes(r.freed_bytes)}`, 'ok');
      loadStorage();
      if (currentTab === 'jobs') loadJobs();
    } catch (e) { toast(e.message, 'bad'); }
    finally { btn.disabled = false; }
  });
});

// ---------------------------------------------------------------- 配置

const CFG_LABELS = {
  'ui.title': '网页标题',
  'ui.subtitle': '页面副标题',
  'ui.show_history': '前台显示「最近打包」',
  'ui.history_limit': '最近打包条数',
  'limits.max_repo_size_mb': '单仓库上限（MB）',
  'limits.max_concurrent_jobs': '同时打包个数',
  'limits.job_timeout_seconds': '任务总超时（秒）',
  'limits.clone_timeout_seconds': 'clone 超时（秒）',
  'limits.lfs_timeout_seconds': 'LFS 超时（秒）',
  'limits.max_jobs_in_memory': '内存任务记录上限',
  'limits.stall_threshold_seconds': '卡死阈值（秒，0=关闭）',
  'storage.cache_ttl_hours': '缓存保留时长（小时）',
  'storage.max_cache_gb': '缓存容量上限（GB）',
  'admin.password': '管理密码',
  'admin.session_hours': '登录有效期（小时）',
  'admin.max_login_fails': '登录失败锁定次数',
  'admin.lockout_minutes': '锁定时长（分钟）',
  'admin.allow_retry': '允许重试任务',
  'admin.allow_purge': '允许清理存储',
  'logging.level': '日志级别',
  'logging.job_log_lines': '单任务日志行数',
};

async function loadConfig() {
  try {
    const d = await api('/api/admin/config');
    configCache = d.config;
    el.configPathLine.textContent = `配置文件：${d.config_path}`;

    const bySection = {};
    d.editable.forEach((full) => {
      const [sec, key] = full.split('.');
      (bySection[sec] = bySection[sec] || []).push(key);
    });

    const html = Object.entries(bySection).map(([sec, keys]) => {
      const rows = keys.map((key) => {
        const full = `${sec}.${key}`;
        const val = d.config[sec] ? d.config[sec][key] : '';
        const label = CFG_LABELS[full] || key;
        let input;
        if (key === 'password') {
          input = `<input type="password" data-cfg="${full}" placeholder="留空表示不修改" autocomplete="new-password">`;
        } else if (typeof val === 'boolean') {
          input = `<input type="checkbox" data-cfg="${full}" ${val ? 'checked' : ''}>`;
        } else if (typeof val === 'number') {
          input = `<input type="number" data-cfg="${full}" value="${val}">`;
        } else {
          input = `<input type="text" data-cfg="${full}" value="${esc(val)}">`;
        }
        return `<div class="cfg-row">
          <span class="cfg-label" title="${full}">${esc(label)}</span>
          <div>${input}<div class="cfg-note">${full}</div></div>
        </div>`;
      }).join('');
      return `<div class="cfg-section"><h3>${sec}</h3>${rows}</div>`;
    }).join('');

    el.configForm.innerHTML = html;
    el.configMsg.hidden = true;
  } catch (e) { toast(e.message, 'bad'); }
}

el.btnSaveConfig.addEventListener('click', async () => {
  const changes = {};
  el.configForm.querySelectorAll('[data-cfg]').forEach((inp) => {
    const full = inp.dataset.cfg;
    const [sec, key] = full.split('.');
    let val;
    if (inp.type === 'checkbox') val = inp.checked;
    else if (inp.type === 'number') val = Number(inp.value);
    else val = inp.value;

    // 密码留空 = 不修改
    if (key === 'password' && !String(val).trim()) return;

    const orig = configCache[sec] ? configCache[sec][key] : undefined;
    if (val !== orig) {
      (changes[sec] = changes[sec] || {})[key] = val;
    }
  });

  if (!Object.keys(changes).length) {
    toast('没有改动');
    return;
  }

  el.btnSaveConfig.disabled = true;
  try {
    const r = await api('/api/admin/config', {
      method: 'POST',
      body: JSON.stringify({ changes }),
    });
    let msg = `已保存并生效：${r.changed.join(', ')}`;
    if (r.restart_needed && r.restart_needed.length) {
      msg += `\n注意：${r.restart_needed.join('、')} 需要重启服务后才真正生效。`;
    }
    if (r.extra && r.extra.sessions_dropped !== undefined) {
      msg += `\n密码已修改，${r.extra.sessions_dropped} 个登录会话已失效，请重新登录。`;
    }
    el.configMsg.className = 'notice ok';
    el.configMsg.textContent = msg;
    el.configMsg.hidden = false;
    toast('配置已保存', 'ok');

    if (r.extra && r.extra.sessions_dropped !== undefined) {
      setTimeout(showLogin, 1600);
      return;
    }
    loadConfig();
  } catch (e) {
    el.configMsg.className = 'notice bad';
    el.configMsg.textContent = e.message;
    el.configMsg.hidden = false;
    toast(e.message, 'bad');
  } finally {
    el.btnSaveConfig.disabled = false;
  }
});

// ---------------------------------------------------------------- 日志

async function loadLogs() {
  try {
    const n = Number(el.logLines.value) || 300;
    const d = await api(`/api/admin/logs?lines=${n}`);
    if (!d.lines || !d.lines.length) {
      el.logBox.textContent = d.note || '（没有日志内容）';
      return;
    }
    el.logBox.textContent = d.lines.join('\n');
    el.logBox.scrollTop = el.logBox.scrollHeight;
  } catch (e) {
    el.logBox.textContent = '加载失败：' + e.message;
  }
}

el.btnLogRefresh.addEventListener('click', loadLogs);
el.logLines.addEventListener('change', loadLogs);

// ---------------------------------------------------------------- 概览

async function loadStats() {
  try {
    const s = await api('/api/admin/stats');
    el.uptime.textContent =
      `运行 ${fmtDur(s.uptime)} · 会话 ${s.sessions} · 并发 ${s.concurrency}`;
    el.stats.disk.textContent = fmtBytes(s.disk.free);
  } catch { /* 概览失败不影响主流程 */ }
}

function refreshAll() {
  loadStats();
  if (currentTab === 'jobs') loadJobs();
  if (currentTab === 'storage') loadStorage();
  if (currentTab === 'config') loadConfig();
  if (currentTab === 'logs') loadLogs();
}

// ---------------------------------------------------------------- 初始化

(async function init() {
  try {
    const s = await fetch('/api/admin/session', { credentials: 'same-origin' })
      .then((r) => r.json());
    if (!s.enabled) {
      el.loginView.hidden = false;
      el.loginError.textContent = '管理功能未启用：配置文件里 [admin] password 为空。';
      el.loginError.hidden = false;
      el.password.disabled = true;
      el.loginBtn.disabled = true;
      return;
    }
    if (s.logged_in) showPanel();
    else showLogin();
  } catch {
    showLogin();
  }
})();

// 页面隐藏时停掉轮询，避免后台标签页一直打接口
document.addEventListener('visibilitychange', () => {
  if (document.hidden) stopJobsPolling();
  else if (!el.panelView.hidden && currentTab === 'jobs') startJobsPolling();
});
