/* ghzip 前端逻辑：原生 JS，无框架 */

const $ = (id) => document.getElementById(id);

const el = {
  form: $('form'),
  url: $('url'),
  submit: $('submit'),
  error: $('error'),
  progress: $('progress'),
  stage: $('stage'),
  percent: $('percent'),
  fill: $('fill'),
  detail: $('detail'),
  result: $('result'),
  filename: $('filename'),
  filesize: $('filesize'),
  download: $('download'),
  historyWrap: $('history-wrap'),
  history: $('history'),
  hintLimit: $('hint-limit'),
};

let pollTimer = null;
let pollToken = 0;
let showHistory = true;

// ---------------------------------------------------------------- 工具

function fmtSize(bytes) {
  if (!bytes) return '';
  const mb = bytes / 1048576;
  if (mb >= 1024) return (mb / 1024).toFixed(2) + ' GB';
  if (mb >= 1) return mb.toFixed(1) + ' MB';
  return (bytes / 1024).toFixed(0) + ' KB';
}

function fmtAgo(ts) {
  if (!ts) return '';
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return '刚刚';
  if (s < 3600) return Math.floor(s / 60) + ' 分钟前';
  if (s < 86400) return Math.floor(s / 3600) + ' 小时前';
  return Math.floor(s / 86400) + ' 天前';
}

function showError(msg) {
  el.error.textContent = msg;
  el.error.hidden = false;
}

function clearError() {
  el.error.hidden = true;
  el.error.textContent = '';
}

function setBusy(busy) {
  el.submit.disabled = busy;
  el.submit.textContent = busy ? '打包中…' : '开始打包';
}

function stopPolling() {
  pollToken++;
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

// ---------------------------------------------------------------- 渲染

function renderProgress(job) {
  el.progress.hidden = false;
  el.result.hidden = true;
  el.stage.textContent = job.stage || '处理中';
  el.percent.textContent = (job.percent || 0) + '%';
  el.fill.style.width = (job.percent || 0) + '%';
  el.detail.textContent = job.detail || '';
}

function renderResult(job) {
  el.progress.hidden = true;
  el.result.hidden = false;
  el.filename.textContent = job.zip_name || '打包完成';
  const size = fmtSize(job.zip_size);
  el.filesize.textContent = size
    ? `${size}${job.cached ? ' · 来自缓存' : ''}`
    : (job.cached ? '来自缓存' : '');
  el.download.href = job.download_url;
  el.download.setAttribute('download', job.zip_name || '');
}

function renderFailure(job) {
  el.progress.hidden = true;
  el.result.hidden = true;
  showError(job.error || '打包失败，请重试。');
}

// ---------------------------------------------------------------- 轮询

async function poll(jobId) {
  const myToken = ++pollToken;
  const tick = async () => {
    if (myToken !== pollToken) return;
    try {
      const res = await fetch('/api/jobs/' + encodeURIComponent(jobId));
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || '无法获取任务状态');
      }
      const job = await res.json();
      if (myToken !== pollToken) return;

      if (job.status === 'done') {
        renderResult(job);
        setBusy(false);
        loadHistory();
        return;
      }
      if (job.status === 'failed') {
        renderFailure(job);
        setBusy(false);
        loadHistory();
        return;
      }
      renderProgress(job);
      pollTimer = setTimeout(tick, 800);
    } catch (e) {
      if (myToken !== pollToken) return;
      showError(e.message || '网络错误');
      setBusy(false);
    }
  };
  tick();
}

// ---------------------------------------------------------------- 提交

el.form.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const url = el.url.value.trim();
  if (!url) {
    showError('请先粘贴 GitHub 仓库链接。');
    el.url.focus();
    return;
  }

  stopPolling();
  clearError();
  el.result.hidden = true;
  el.progress.hidden = true;
  setBusy(true);

  try {
    const res = await fetch('/api/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(body.detail || '请求失败');
    }
    if (body.status === 'done') {
      renderResult(body);
      setBusy(false);
      loadHistory();
      return;
    }
    renderProgress(body);
    poll(body.id);
  } catch (e) {
    showError(e.message || '请求失败，请稍后重试。');
    setBusy(false);
  }
});

// ---------------------------------------------------------------- 历史

async function loadHistory() {
  try {
    const res = await fetch('/api/history');
    if (!res.ok) return;
    const { items } = await res.json();
    if (!items || !items.length) {
      el.historyWrap.hidden = true;
      return;
    }
    el.history.innerHTML = '';
    for (const it of items) {
      const li = document.createElement('li');

      const main = document.createElement('div');
      main.className = 'h-history-main';

      const name = document.createElement('div');
      name.className = 'h-name';
      name.textContent = it.status === 'done'
        ? (it.zip_name || `${it.slug}.zip`)
        : it.slug;

      const meta = document.createElement('div');
      meta.className = 'h-meta';
      const bits = [];
      if (it.ref) bits.push(it.ref);
      if (it.status === 'done') bits.push(fmtSize(it.zip_size));
      bits.push(fmtAgo(it.finished_at || it.created_at));
      meta.textContent = bits.filter(Boolean).join(' · ');

      main.appendChild(name);
      main.appendChild(meta);
      li.appendChild(main);

      if (it.status === 'done' && it.download_url) {
        const a = document.createElement('a');
        a.className = 'h-link';
        a.href = it.download_url;
        a.textContent = '下载';
        li.appendChild(a);
      } else {
        const span = document.createElement('span');
        span.className = 'h-fail';
        span.textContent = '失败';
        li.appendChild(span);
      }

      el.history.appendChild(li);
    }
    el.historyWrap.hidden = false;
  } catch {
    /* 历史加载失败不打扰用户 */
  }
}

// ---------------------------------------------------------------- 初始化

(async function init() {
  try {
    const res = await fetch('/api/health');
    if (res.ok) {
      const h = await res.json();

      // 标题和副标题由配置文件决定，改 config.toml 或管理页即可，不用动前端
      const ui = h.ui || {};
      if (ui.title) {
        document.title = ui.title;
        const h1 = document.querySelector('h1');
        if (h1) h1.textContent = ui.title;
      }
      if (ui.subtitle) {
        const sub = document.querySelector('.sub');
        if (sub) sub.textContent = ui.subtitle;
      }
      if (ui.show_history === false) {
        el.historyWrap.hidden = true;
        showHistory = false;
      }

      const lim = h.limits || {};
      if (lim.max_repo_size_mb) {
        el.hintLimit.textContent =
          `单仓库上限 ${lim.max_repo_size_mb} MB · 同时最多打包 ${lim.max_concurrent_jobs} 个`;
      }
    }
  } catch { /* 拿不到配置就用默认文案 */ }
  if (showHistory) loadHistory();
  el.url.focus();
})();
