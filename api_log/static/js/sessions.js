'use strict';
const API_LOG_PREFIX = (window.API_LOG_PREFIX || '/api-log').replace(/\/+$/, '');
const PAGE_SIZES = [10, 20, 30, 50, 100];
const state = {
  offset: 0,
  limit: PAGE_SIZES[0],
  total: 0,
  loading: false,
  sessions: [],
  userOptions: [],
  modelOptions: [],
  combos: { user: null, model: null },
  selected: null,
  selectedIds: new Set(),
  editing: false,
  deleting: false,
  detail: null,
  docCache: new Map(),
  accessRequired: false,
  restartEnabled: false,
  restarting: false,
  bootId: '',
  restartGraceSeconds: 30
};

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}
function fmtNum(value) {
  const n = Number(value || 0);
  return n.toLocaleString('zh-CN');
}
function fmtBytes(value, digits = 1) {
  const n = Number(value || 0);
  if (n < 1024) return (digits > 1 ? n.toFixed(2) : String(n)) + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(digits) + ' KB';
  if (n < 1024 * 1024 * 1024) {
    return (n / 1024 / 1024).toFixed(digits) + ' MB';
  }
  return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
}
function byteLength(text) {
  const value = String(text ?? '');
  if (!value) return 0;
  try {
    return new TextEncoder().encode(value).length;
  } catch (_) {
    return value.length;
  }
}
function fmtTime(ts, withDate = true) {
  if (!ts) return '--';
  const d = new Date(Number(ts) * 1000);
  const time = d.toLocaleTimeString('zh-CN', { hour12: false });
  if (!withDate) return time;
  return d.toLocaleDateString('zh-CN') + ' ' + time;
}
function fmtDuration(ms) {
  const n = Number(ms || 0);
  if (n < 1000) return n + 'ms';
  if (n < 60000) return (n / 1000).toFixed(1) + 's';
  return Math.floor(n / 60000) + 'm' + Math.round((n % 60000) / 1000) + 's';
}
function fmtRate(completion, durationMs) {
  if (completion === null || completion === undefined || completion === '') {
    return '';
  }
  const c = Number(completion);
  const ms = Number(durationMs);
  if (!Number.isFinite(c) || !Number.isFinite(ms) || ms <= 0) return '';
  return Math.round((c * 1000) / ms) + ' tok/s';
}
const FINISH_REASON_LABELS = {
  stop: '正常结束',
  end_turn: '正常结束',
  completed: '正常结束',
  length: '长度限制',
  max_tokens: '长度限制',
  max_output_tokens: '长度限制',
  tool_calls: '工具调用',
  function_call: '工具调用',
  tool_use: '工具调用',
  content_filter: '内容过滤',
  refusal: '内容过滤',
  stop_sequence: '停止序列',
  pause_turn: '暂停',
  incomplete: '未完成',
  cancelled: '已取消',
  error: '错误',
  failed: '失败',
  aborted: '客户端中断',
  unknown: '未知'
};
function finishReasonLabel(reason) {
  if (!reason) return '未知';
  return FINISH_REASON_LABELS[reason] || reason;
}
const USAGE_SOURCE_LABELS = {
  upstream: '上游',
  estimated: '估算',
  missing: '缺失',
  unknown: '未知'
};
function usageSourceLabel(source) {
  if (!source) return '未知';
  return USAGE_SOURCE_LABELS[source] || source;
}
function jsonText(value) {
  try { return JSON.stringify(value, null, 2); }
  catch (_) { return String(value); }
}
function pretty(value) {
  return esc(jsonText(value));
}
function showNotice(message, error = false, duration = 5000) {
  showToast(message, error, duration);
}
function setHidden(id, hidden) {
  document.getElementById(id).hidden = hidden;
}

async function request(path, options = {}) {
  const response = await fetch(API_LOG_PREFIX + path, {
    cache: 'no-store', ...options
  });
  if (response.status === 401) {
    showLogin();
    throw new Error('unauthorized');
  }
  if (response.status === 503) {
    showNotice('会话记录未启用。', true, 0);
    throw new Error('disabled');
  }
  if (!response.ok) {
    let message = 'HTTP ' + response.status;
    try {
      const data = await response.json();
      message = (data.error && data.error.message) || data.detail || message;
    } catch (_) { }
    throw new Error(message);
  }
  return response.json();
}

function showLogin() {
  setHidden('app', true);
  setHidden('login', false);
  const input = document.getElementById('login-key');
  input.value = '';
  setTimeout(() => input.focus(), 0);
}
function showApp() {
  setHidden('login', true);
  setHidden('app', false);
}
function showLoginError(message) {
  const node = document.getElementById('login-error');
  node.textContent = message;
  node.hidden = !message;
}

document.getElementById('login-form').onsubmit = async function (event) {
  event.preventDefault();
  const input = document.getElementById('login-key');
  const submit = document.getElementById('login-submit');
  if (!input.value || submit.disabled) return;
  submit.disabled = true;
  submit.textContent = '验证中…';
  showLoginError('');
  try {
    const response = await fetch(API_LOG_PREFIX + '/auth', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: input.value })
    });
    input.value = '';
    if (!response.ok) {
      const messages = {
        400: '请求格式错误，请重试。',
        403: '访问密钥错误，请重新输入。',
        413: '输入的密钥过长。',
        415: '请求格式不受支持，请刷新页面后再试。',
        503: '会话记录未启用。'
      };
      showLoginError(messages[response.status] || '验证失败，请稍后再试。');
      return;
    }
    window.location.reload();
  } catch (_) {
    showLoginError('无法连接服务，请稍后再试。');
  } finally {
    submit.disabled = false;
    submit.textContent = '进入';
    if (!document.getElementById('login').hidden) input.focus();
  }
};

document.getElementById('logout').onclick = async function () {
  try {
    await fetch(API_LOG_PREFIX + '/logout', { method: 'POST' });
  } catch (_) { }
  window.location.reload();
};

async function waitForRestart(bootId) {
  const deadline = performance.now() +
    (Number(state.restartGraceSeconds || 30) + 90) * 1000;
  while (performance.now() < deadline) {
    try {
      const response = await fetch(API_LOG_PREFIX + '/status', {
        cache: 'no-store'
      });
      if (response.ok) {
        const status = await response.json();
        if (status.boot_id && status.boot_id !== bootId) return status;
      }
    } catch (_) {
      // 断连是重启的正常阶段，只轮询状态，绝不自动重发重启请求。
    }
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
  throw new Error('restart timeout');
}

async function restartService() {
  if (state.restarting || !state.restartEnabled) return;
  const confirmed = await confirmAction(
    '重启期间页面会短暂不可用，进行中的请求会尽量等待完成；不会重启上游服务。确认重启？',
    { title: '重启服务', okText: '确认重启' }
  );
  if (!confirmed) return;

  state.restarting = true;
  const button = document.getElementById('restart');
  button.disabled = true;
  button.textContent = '正在重启…';
  const bootId = state.bootId;
  try {
    let response = null;
    try {
      response = await fetch(API_LOG_PREFIX + '/restart', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}'
      });
    } catch (_) {
      // 响应丢失也可能已经执行；继续等待启动标识变化，不重发请求。
    }
    if (response && !response.ok) {
      let message = {
        400: '重启请求格式错误，请刷新页面后再试。',
        401: '登录状态已失效，请重新登录。',
        403: '没有重启权限。',
        413: '重启请求过大。',
        415: '请求格式不受支持，请刷新页面后再试。',
        503: '当前部署不允许重启。'
      }[response.status];
      if (!message) {
        try {
          const data = await response.json();
          message = (data.error && data.error.message) ||
            data.detail || ('HTTP ' + response.status);
        } catch (_) {
          message = 'HTTP ' + response.status;
        }
      }
      showNotice(message, true);
      return;
    }
    showNotice('重启请求已发送，正在等待服务恢复…', false, 0);
    const status = await waitForRestart(bootId);
    state.bootId = status.boot_id || state.bootId;
    showNotice('服务已重启，正在刷新页面…', false, 0);
    setTimeout(() => window.location.reload(), 600);
  } catch (_) {
    showNotice('等待服务恢复超时，请检查服务进程与日志。', true, 0);
  } finally {
    state.restarting = false;
    button.disabled = !state.restartEnabled;
    button.textContent = '重启服务';
  }
}
document.getElementById('restart').onclick = restartService;

function filterParams() {
  const params = new URLSearchParams();
  const user = document.getElementById('f-user').value.trim();
  const model = document.getElementById('f-model').value.trim();
  const q = document.getElementById('f-q').value.trim();
  const fromInput = document.getElementById('f-from');
  const toInput = document.getElementById('f-to');
  let fromValue = fromInput.value;
  let toValue = toInput.value;
  if (fromValue && toValue && fromValue > toValue) {
    // 兼容已有反选状态：筛选前自动交换并回写输入框。
    [fromValue, toValue] = [toValue, fromValue];
    fromInput.value = fromValue;
    toInput.value = toValue;
  }
  syncRangeLabel();
  if (user) params.set('user', user);
  if (model) params.set('model', model);
  if (q) params.set('q', q);
  const fromDate = parseDateTimeInput(fromValue);
  if (fromDate) {
    params.set('from', String(Math.floor(fromDate.getTime() / 1000)));
  }
  const toDate = parseDateTimeInput(toValue);
  if (toDate) {
    // 结束时间按分钟选择，含该分钟内的全部记录。
    params.set('to', String(Math.floor(toDate.getTime() / 1000) + 59));
  }
  return params;
}

function setupCombo(inputId, menuId, getOptions) {
  const input = document.getElementById(inputId);
  const menu = document.getElementById(menuId);
  if (!input || !menu) return { refresh() { } };
  let options = [];
  let active = -1;

  function close() {
    menu.hidden = true;
    input.setAttribute('aria-expanded', 'false');
    active = -1;
  }
  function updateActive() {
    const nodes = menu.querySelectorAll('.combo-option');
    nodes.forEach((node, index) => {
      const selected = index === active;
      node.classList.toggle('active', selected);
      node.setAttribute('aria-selected', String(selected));
    });
    if (active >= 0 && nodes[active]) {
      nodes[active].scrollIntoView({ block: 'nearest' });
    }
  }
  function choose(value) {
    input.value = value;
    input.focus();
    close();
    loadSessions(true);
  }
  function render() {
    const query = input.value.trim().toLowerCase();
    const all = getOptions() || [];
    options = (query
      ? all.filter(value => String(value).toLowerCase().includes(query))
      : all).slice(0, 100);
    menu.replaceChildren();
    if (!options.length) {
      const empty = document.createElement('div');
      empty.className = 'combo-empty';
      empty.textContent = '无匹配候选';
      menu.append(empty);
      active = -1;
    } else {
      options.forEach((value, index) => {
        const option = document.createElement('div');
        option.className = 'combo-option';
        option.setAttribute('role', 'option');
        option.textContent = value;
        option.addEventListener('mousedown', event => event.preventDefault());
        option.addEventListener('click', () => choose(value));
        menu.append(option);
      });
      active = Math.min(Math.max(active, 0), options.length - 1);
    }
    menu.hidden = false;
    input.setAttribute('aria-expanded', 'true');
    updateActive();
  }

  input.addEventListener('focus', render);
  input.addEventListener('input', () => {
    active = 0;
    render();
  });
  input.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      if (menu.hidden) {
        render();
      } else {
        active = Math.min(active + 1, options.length - 1);
        updateActive();
      }
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      if (menu.hidden) {
        render();
        active = options.length - 1;
        updateActive();
      } else {
        active = Math.max(active - 1, 0);
        updateActive();
      }
    } else if (event.key === 'Enter') {
      if (!menu.hidden && active >= 0 && options[active] !== undefined) {
        event.preventDefault();
        event.stopImmediatePropagation();
        choose(options[active]);
      } else {
        close();
        loadSessions(true);
      }
    } else if (event.key === 'Escape') {
      close();
    }
  });
  input.addEventListener('blur', () => setTimeout(close, 120));
  document.addEventListener('click', event => {
    if (!input.parentElement.contains(event.target)) close();
  });
  return {
    refresh() {
      if (!menu.hidden) render();
    }
  };
}

async function loadFilterOptions() {
  try {
    const data = await request('/api/filters');
    state.userOptions = data.users || [];
    state.modelOptions = data.models || [];
    state.combos.user?.refresh();
    state.combos.model?.refresh();
  } catch (_) { }
}

async function loadStats() {
  try {
    const data = await request('/api/stats');
    document.getElementById('stats').textContent =
      fmtNum(data.sessions) + ' 个会话 · ' +
      fmtNum(data.requests) + ' 次请求 · ' +
      fmtBytes(data.recorded_bytes);
  } catch (_) { }
}

let noticeTimer = null;
function showToast(message, error = false, duration = 2600) {
  const node = document.getElementById('toast');
  clearTimeout(noticeTimer);
  noticeTimer = null;
  node.textContent = message;
  node.classList.toggle('error', error);
  node.hidden = false;
  if (duration > 0) {
    noticeTimer = setTimeout(() => {
      node.hidden = true;
      noticeTimer = null;
    }, duration);
  }
}
document.getElementById('toast').onclick = function () {
  clearTimeout(noticeTimer);
  noticeTimer = null;
  this.hidden = true;
};

// 用 <dialog> 代替原生 confirm，保持与监控页重启弹窗一致的视觉。
function confirmAction(message, { title = '确认删除', okText = '删除' } = {}) {
  const dialog = document.getElementById('confirm-dialog');
  if (dialog.open) return Promise.resolve(false);
  return new Promise(resolve => {
    document.getElementById('confirm-title').textContent = title;
    document.getElementById('confirm-message').textContent = message;
    document.getElementById('confirm-ok').textContent = okText;
    dialog.returnValue = '';
    const onClose = () => {
      dialog.removeEventListener('close', onClose);
      resolve(dialog.returnValue === 'confirm');
    };
    dialog.addEventListener('close', onClose);
    dialog.showModal();
  });
}

function sessionTitle(raw) {
  if (!raw) return '（无标题会话）';
  const text = String(raw);
  if (/^(<system-reminder>|#\s*AGENTS\.md instructions|Codebase and user instructions|<permissions instructions|<INSTRUCTIONS|<skills_instructions|<environment_context)/i.test(text)) {
    return '（无标题会话）';
  }
  const cleaned = splitSystemText(text).text.replace(/\s+/g, ' ').trim();
  return cleaned || '（无标题会话）';
}

function updateSelectionUI() {
  if (!state.sessions.length) {
    state.editing = false;
    state.selectedIds.clear();
  }
  const editToggle = document.getElementById('edit-toggle');
  const tools = document.getElementById('selection-tools');
  editToggle.hidden = state.editing || !state.sessions.length;
  editToggle.disabled = state.deleting;
  tools.hidden = !state.editing || !state.sessions.length;

  const ids = state.sessions.map(item => item.id);
  const selected = ids.filter(id => state.selectedIds.has(id));
  const selectAll = document.getElementById('select-all');
  selectAll.checked = ids.length > 0 && selected.length === ids.length;
  selectAll.indeterminate = selected.length > 0 && selected.length < ids.length;
  selectAll.disabled = ids.length === 0 || state.deleting;
  document.getElementById('selection-count').textContent = '已选 ' + selected.length;
  const deleteSelected = document.getElementById('delete-selected');
  deleteSelected.disabled = selected.length === 0 || state.deleting;
  deleteSelected.textContent = state.deleting
    ? '删除中…'
    : '删除选中' + (selected.length ? ' (' + selected.length + ')' : '');
  const deleteSession = document.getElementById('delete-session');
  deleteSession.disabled = !state.selected || state.deleting;
  const deleteLabel = state.deleting ? '删除中…' : '删除会话';
  deleteSession.setAttribute('aria-label', deleteLabel);
  deleteSession.title = deleteLabel;
}

async function loadSessions(reset) {
  if (state.loading) return;
  state.loading = true;
  if (reset) {
    state.offset = 0;
    state.sessions = [];
    state.selected = null;
    state.editing = false;
    state.selectedIds.clear();
    state.docCache.clear();
    renderSessionList();
    renderEmptyDetail();
  }
  try {
    state.limit = Number.parseInt(
      document.getElementById('page-size').value, 10
    ) || PAGE_SIZES[0];
    const params = filterParams();
    params.set('limit', String(state.limit));
    params.set('offset', String(state.offset));
    const data = await request('/api/sessions?' + params.toString());
    state.sessions = data.sessions;
    state.total = Number(data.total || 0);
    const live = new Set(state.sessions.map(item => item.id));
    for (const id of Array.from(state.selectedIds)) {
      if (!live.has(id)) state.selectedIds.delete(id);
    }
    renderSessionList();
    const mobile = window.matchMedia('(max-width:820px)').matches;
    if (reset && state.sessions.length && !mobile) {
      await openSession(state.sessions[0].id);
    }
  } catch (error) {
    if (error.message !== 'unauthorized' && error.message !== 'disabled') {
      showNotice('加载会话失败：' + error.message, true);
    }
  } finally {
    state.loading = false;
    updatePager();
  }
}

function updatePager() {
  const limit = state.limit || PAGE_SIZES[0];
  const pages = Math.max(1, Math.ceil(state.total / limit));
  const page = Math.min(pages, Math.floor(state.offset / limit) + 1);
  const jump = document.getElementById('page-jump');
  jump.value = String(page);
  jump.max = String(pages);
  document.getElementById('page-total').value = String(pages);
  const prev = document.getElementById('prev-page');
  const next = document.getElementById('next-page');
  prev.disabled = state.loading || state.offset <= 0;
  next.disabled = state.loading ||
    state.offset + limit >= state.total;
}

function jumpToPage() {
  const input = document.getElementById('page-jump');
  const limit = state.limit || PAGE_SIZES[0];
  const pages = Math.max(1, Math.ceil(state.total / limit));
  let page = Number.parseInt(input.value, 10);
  if (!Number.isFinite(page)) {
    updatePager();
    return;
  }
  page = Math.min(Math.max(page, 1), pages);
  const offset = (page - 1) * limit;
  if (offset === state.offset || state.loading) {
    updatePager();
    return;
  }
  state.offset = offset;
  loadSessions(false);
}

function changePage(delta) {
  if (state.loading) return;
  const limit = state.limit || PAGE_SIZES[0];
  if (delta > 0 && state.offset + limit >= state.total) return;
  if (delta < 0 && state.offset <= 0) return;
  state.offset = Math.max(0, state.offset + delta * limit);
  loadSessions(false);
}

function setupPageSizeCombo() {
  const input = document.getElementById('page-size');
  const menu = document.getElementById('page-size-options');
  const sizes = PAGE_SIZES;
  input.value = sizes[0] + ' 条/页';

  function close() {
    menu.hidden = true;
    input.setAttribute('aria-expanded', 'false');
  }
  function choose(size) {
    input.value = size + ' 条/页';
    close();
    state.offset = 0;
    loadSessions(false);
  }
  function render() {
    menu.replaceChildren();
    for (const size of sizes) {
      const option = document.createElement('div');
      option.className = 'combo-option';
      option.setAttribute('role', 'option');
      option.setAttribute('aria-selected', String(size === state.limit));
      option.textContent = size + ' 条/页';
      option.addEventListener('mousedown', event => event.preventDefault());
      option.addEventListener('click', () => choose(size));
      menu.append(option);
    }
    menu.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }

  input.addEventListener('click', () => {
    if (menu.hidden) render();
    else close();
  });
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      if (menu.hidden) render();
      else close();
    } else if (event.key === 'Escape') {
      close();
    }
  });
  input.addEventListener('blur', () => setTimeout(close, 120));
  document.addEventListener('click', event => {
    if (!input.parentElement.contains(event.target)) close();
  });
}

function renderSessionList() {
  const list = document.getElementById('session-list');
  if (!state.sessions.length) {
    list.innerHTML = '<div class="list-empty">暂无会话记录</div>';
    updateSelectionUI();
    return;
  }
  list.innerHTML = state.sessions.map(item => {
    const active = item.id === state.selected ? ' active' : '';
    const checked = state.selectedIds.has(item.id) ? ' checked' : '';
    const check = state.editing
      ? '<input type="checkbox" class="session-check" data-id="' +
      esc(item.id) + '"' + checked + ' aria-label="选择会话">'
      : '';
    return '<div class="session-row" data-id="' + esc(item.id) + '">' +
      check +
      '<button class="session' + active + '" type="button" data-id="' +
      esc(item.id) + '">' +
      (() => {
        const fullTitle = sessionTitle(item.title);
        const aiTag = item.title_generated
          ? '<span class="session-ai-tag">AI</span>'
          : '';
        const metaText = [
          item.user || '未知用户',
          item.first_model || '--',
          fmtNum(item.request_count) + ' 轮'
        ].join(' · ');
        return '<span class="session-head">' +
          '<span class="session-title" title="' + esc(fullTitle) + '">' +
          esc(fullTitle) + '</span>' +
          aiTag +
          '<span class="session-head-time">' +
          fmtTime(item.updated_at) + '</span>' +
          '</span>' +
          '<span class="session-meta" title="' + esc(metaText) + '">' +
          esc(metaText) + '</span>';
      })() +
      '</button>' +
      '</div>';
  }).join('');
  for (const row of list.querySelectorAll('.session-row')) {
    const id = row.dataset.id;
    row.querySelector('.session').onclick = () => openSession(id);
    const checkbox = row.querySelector('.session-check');
    if (checkbox) {
      checkbox.onchange = function () {
        if (this.checked) state.selectedIds.add(id);
        else state.selectedIds.delete(id);
        updateSelectionUI();
      };
    }
  }
  updateSelectionUI();
}

function renderEmptyDetail() {
  state.detail = null;
  state.selected = null;
  state.docCache.clear();
  document.body.classList.remove('show-detail');
  setHidden('detail-empty', false);
  setHidden('detail-view', true);
  updateSelectionUI();
}

async function openSession(sessionId) {
  state.selected = sessionId;
  state.docCache.clear();
  renderSessionList();
  updateSelectionUI();
  document.body.classList.add('show-detail');
  try {
    const data = await request('/api/sessions/' + encodeURIComponent(sessionId));
    state.detail = data;
    renderDetail(data);
  } catch (error) {
    if (error.message === 'Session not found') {
      state.sessions = state.sessions.filter(item => item.id !== sessionId);
      renderEmptyDetail();
      renderSessionList();
      await loadStats();
    } else if (error.message !== 'unauthorized' && error.message !== 'disabled') {
      showNotice('加载会话详情失败：' + error.message, true);
    }
  }
}

function renderDetail(data) {
  const session = data.session || {};
  setHidden('detail-empty', true);
  setHidden('detail-view', false);
  const titleEl = document.getElementById('s-title');
  const fullTitle = sessionTitle(session.title);
  titleEl.textContent = fullTitle;
  titleEl.title = fullTitle;
  const parts = [
    session.user || '未知用户',
    fmtNum(session.request_count) + ' 轮',
    'prompt ' + fmtNum(session.prompt_tokens),
    'completion ' + fmtNum(session.completion_tokens),
    fmtTime(session.created_at) + ' → ' + fmtTime(session.updated_at)
  ];
  document.getElementById('s-meta').textContent = parts.join(' · ');
  const exportLink = document.getElementById('export');
  exportLink.href = API_LOG_PREFIX + '/api/sessions/' +
    encodeURIComponent(session.id) + '/export';

  const turns = data.requests || [];
  const container = document.getElementById('turns');
  if (!turns.length) {
    container.innerHTML = '<div class="empty">该会话暂无请求</div>';
    updateSelectionUI();
    return;
  }
  container.innerHTML = turns.map((item, index) => {
    const badges = [];
    if (item.family) {
      badges.push('<span class="badge family">' + esc(item.family) + '</span>');
    }
    if (item.status !== null && item.status !== undefined) {
      const ok = item.status >= 200 && item.status < 300;
      badges.push('<span class="badge ' + (ok ? 'ok' : 'err') + '">' +
        esc(item.status) + '</span>');
    }
    if (item.aborted) badges.push('<span class="badge warn">中断</span>');
    if (item.oversize) badges.push('<span class="badge warn">超大未记录</span>');
    badges.push('<span class="badge">' + (item.stream ? '流式' : '非流') + '</span>');
    if (item.error) badges.push('<span class="badge err">错误</span>');
    const usage = [];
    if (item.prompt_tokens !== null && item.prompt_tokens !== undefined) {
      usage.push('p ' + fmtNum(item.prompt_tokens));
    }
    if (item.completion_tokens !== null && item.completion_tokens !== undefined) {
      usage.push('c ' + fmtNum(item.completion_tokens));
    }
    if (item.cache_read_tokens) {
      usage.push('cache ' + fmtNum(item.cache_read_tokens));
    }
    if (item.usage_source === 'estimated') usage.push('估算');
    usage.push(fmtDuration(item.duration_ms));
    return '<article class="turn" data-request="' + esc(item.id) +
      '" data-index="' + index + '">' +
      '<button class="turn-head" type="button">' +
      '<span class="turn-index">#' + (index + 1) + '</span>' +
      '<span class="turn-main">' + fmtTime(item.ts) + ' · ' +
      esc(item.model || '--') + '</span>' +
      '<span class="turn-side">' +
      '<span class="turn-usage">' + esc(usage.join(' · ')) + '</span>' +
      (item.has_user_turn
        ? '<span class="badge turn-user">user</span>' : '') +
      '<span class="turn-badges">' + badges.join('') + '</span>' +
      '</span>' +
      '</button>' +
      '<div class="turn-body" hidden></div>' +
      '</article>';
  }).join('');

  for (const article of container.querySelectorAll('.turn')) {
    const head = article.querySelector('.turn-head');
    head.onclick = () => toggleTurn(article);
  }
  updateSelectionUI();
}

async function loadRequestDoc(requestId) {
  if (state.docCache.has(requestId)) return state.docCache.get(requestId);
  const doc = await request('/api/requests/' + encodeURIComponent(requestId));
  state.docCache.set(requestId, doc);
  return doc;
}

async function toggleTurn(article) {
  const body = article.querySelector('.turn-body');
  if (!body.hidden) {
    body.hidden = true;
    return;
  }
  body.hidden = false;
  if (body.dataset.loaded === '1') return;
  body.innerHTML = '<div class="loading">加载中…</div>';
  const requestId = article.dataset.request;
  const index = Number(article.dataset.index || 0);
  const requests = (state.detail && state.detail.requests) || [];
  try {
    const doc = await loadRequestDoc(requestId);
    body.innerHTML = renderDocument(doc, requests[index]);
    setupMessageCollapse(body);
    setupHistoryLazy(body, doc);
    setupLazyJson(body, doc);
    body.dataset.loaded = '1';
  } catch (error) {
    if (error.message !== 'unauthorized' && error.message !== 'disabled') {
      body.innerHTML = '<div class="error">加载失败：' +
        esc(error.message) + '</div>';
    }
  }
}

async function deleteSessions(ids) {
  const unique = Array.from(new Set((ids || []).filter(Boolean)));
  if (!unique.length || state.deleting) return;
  const message = '确定删除 ' + unique.length +
    ' 个会话及其所有请求记录？此操作不可恢复。';
  if (!await confirmAction(message)) return;
  state.deleting = true;
  updateSelectionUI();
  try {
    let deleted = 0;
    if (unique.length === 1) {
      const result = await request(
        '/api/sessions/' + encodeURIComponent(unique[0]),
        { method: 'DELETE' }
      );
      deleted = Number(result.deleted || 0);
    } else {
      const result = await request('/api/sessions/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: unique })
      });
      deleted = Number(result.deleted || 0);
    }
    const removed = new Set(unique);
    state.sessions = state.sessions.filter(item => !removed.has(item.id));
    for (const id of unique) state.selectedIds.delete(id);
    if (state.selected && removed.has(state.selected)) {
      renderEmptyDetail();
    }
    state.total = Math.max(0, state.total - deleted);
    const lastOffset = Math.max(
      0, Math.floor(Math.max(0, state.total - 1) / state.limit) * state.limit
    );
    if (state.offset > lastOffset) state.offset = lastOffset;
    renderSessionList();
    await Promise.all([loadStats(), loadFilterOptions()]);
    showToast('已删除 ' + deleted + ' 个会话。');
    await loadSessions(false);
  } catch (error) {
    if (error.message !== 'unauthorized' && error.message !== 'disabled') {
      showNotice('删除失败：' + error.message, true);
    }
  } finally {
    state.deleting = false;
    updateSelectionUI();
  }
}

function messageText(message) {
  return message && typeof message.text === 'string' ? message.text : '';
}

function renderToolResults(results) {
  return (results || []).map(result => {
    const item = result && typeof result === 'object' ? result : {};
    const label = item.name ? 'tool · ' + item.name : 'tool';
    const value = item.content === undefined ? '' : item.content;
    return '<div class="msg role-tool"><div class="role">' +
      esc(label) + '</div><pre>' + esc(String(value)) + '</pre></div>';
  }).join('');
}

function collectToolNames(messages) {
  const names = new Map();
  for (const message of messages) {
    if (!message || typeof message !== 'object') continue;
    for (const call of message.tool_calls || []) {
      if (call && call.id) names.set(call.id, call.name || '');
    }
    for (const result of message.tool_results || []) {
      if (result && result.id) names.set(result.id, result.name || '');
    }
  }
  return names;
}
function toolLabel(message, toolNames) {
  if (message.name) return 'tool · ' + message.name;
  const id = message.tool_call_id || message.id;
  const name = id && toolNames ? toolNames.get(id) : '';
  return name ? 'tool · ' + name : 'tool';
}
function renderMessage(message, toolNames) {
  if (!message || typeof message !== 'object') {
    return '<div class="msg"><div class="role">content</div><pre>' +
      esc(String(message ?? '')) + '</pre></div>';
  }
  const isTool = isToolResultMessage(message);
  const role = isTool ? 'tool' : (message.role || 'unknown');
  if (Array.isArray(message.tool_results) && message.tool_results.length) {
    return renderToolResults(message.tool_results);
  }
  const label = isTool ? toolLabel(message, toolNames) : role;
  const className = ['user', 'assistant', 'system', 'tool'].includes(role)
    ? ' role-' + role : '';
  const text = messageText(message);
  if (role === 'assistant') {
    const split = splitXmlBlocks(text);
    const bodyHtml = split.text
      ? '<pre>' + esc(split.text) + '</pre>' : '';
    return '<div class="msg role-assistant">' +
      '<div class="role">' + esc(label) + '</div>' + bodyHtml +
      '</div>' + renderXmlBlockList(split.blocks);
  }
  return '<div class="msg' + className + '">' +
    '<div class="role">' + esc(label) + '</div>' +
    '<pre>' + esc(text) + '</pre>' +
    '</div>';
}

const SYSTEM_ROLES = new Set(['system', 'developer']);
const SYSTEM_BLOCK_TAGS = [
  'system-reminder',
  'permissions instructions',
  'INSTRUCTIONS',
  'skills_instructions',
  'environment_context',
  'user_instructions',
  'project_documentation'
];
function escapeRegExp(value) {
  return String(value).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}
function splitSystemText(text) {
  let cleaned = String(text ?? '');
  const parts = [];
  for (const tag of SYSTEM_BLOCK_TAGS) {
    const escaped = escapeRegExp(tag);
    const re = new RegExp('<' + escaped + '>[\\s\\S]*?<\\/' + escaped + '>', 'gi');
    cleaned = cleaned.replace(re, match => {
      const inner = match
        .replace(new RegExp('^<' + escaped + '>', 'i'), '')
        .replace(new RegExp('<\\/' + escaped + '>$', 'i'), '');
      if (inner.trim()) parts.push(inner.trim());
      return '';
    });
  }
  cleaned = cleaned.replace(/^\s*#\s*AGENTS\.md instructions\s*/i, '');
  const marker = 'User prompt:';
  const index = cleaned.lastIndexOf(marker);
  if (index !== -1) cleaned = cleaned.slice(index + marker.length);
  return { text: cleaned.trim(), parts };
}
// Claude Code 会以 user 角色注入这类提示，不属于用户真实输入。
const INJECTED_USER_PREFIXES = [
  'The user stepped away and is coming back.'
];
function isInjectedUserText(text) {
  const value = String(text || '').trimStart();
  return INJECTED_USER_PREFIXES.some(prefix => value.startsWith(prefix));
}
function splitXmlBlocks(text) {
  let cleaned = String(text ?? '');
  const blocks = [];
  const re = /<([A-Za-z][\w.:-]*)(?:\s[^<>]*)?>([\s\S]*?)<\/\1\s*>/gi;
  cleaned = cleaned.replace(re, (match, tag, inner) => {
    const content = String(inner || '').trim();
    if (content) blocks.push({ tag: String(tag || '').trim(), content });
    return '';
  });
  cleaned = cleaned.replace(/<[^<>]*>/g, '').trim();
  return { text: cleaned, blocks };
}
function renderXmlBlockList(blocks) {
  return blocks.map(block =>
    '<details class="xml-block"><summary>&lt;' + esc(block.tag) +
    '&gt; 内容（' + block.content.length + ' 字，点击展开）</summary><pre>' +
    esc(block.content) + '</pre></details>'
  ).join('');
}
function isToolResultMessage(message) {
  if (!message || typeof message !== 'object') return false;
  if (Array.isArray(message.tool_results) && message.tool_results.length) {
    return !message.text;
  }
  return message.role === 'tool';
}
function requestJsonMessages(doc) {
  const messages = Array.isArray(doc.messages) ? doc.messages : [];
  if (doc.bootstrap) return messages;
  return messages.filter(message => {
    if (!message || typeof message !== 'object') return false;
    const role = message.role || message.type || 'unknown';
    if (SYSTEM_ROLES.has(role)) return false;
    if (isAssistantMessage(message)) return false;
    return true;
  });
}

function filterHistoryMessages(messages) {
  return messages.filter(message => {
    if (!message || typeof message !== 'object') return false;
    const role = message.role || message.type || 'unknown';
    return !SYSTEM_ROLES.has(role);
  });
}

function isAssistantMessage(message) {
  if (!message || typeof message !== 'object') return false;
  if (message.role === 'assistant') return true;
  if (message.role || message.text !== undefined) return false;
  return message.type === 'function_call' ||
    message.type === 'reasoning' ||
    message.type === 'thinking';
}

function renderSystemBlock(entries) {
  if (!entries.length) return '';
  const body = entries.map(entry =>
    '<div class="msg role-system"><div class="role">' +
    esc(entry.role || 'system') + '</div><pre>' +
    esc(entry.text || '') + '</pre></div>'
  ).join('');
  return '<details class="system-block"><summary>system / developer 提示（' +
    entries.length + ' 条，点击展开）</summary>' + body + '</details>';
}
function renderUserText(text) {
  return '<div class="msg role-user"><div class="role">user</div><pre>' +
    esc(text) + '</pre></div>';
}
function renderMessageList(
  messages, toolNames, systemEntries, skipAssistant, verbatim
) {
  const out = [];
  for (const message of messages) {
    if (!message || typeof message !== 'object') continue;
    const role = message.role || message.type || 'unknown';
    if (SYSTEM_ROLES.has(role)) {
      if (systemEntries) {
        systemEntries.push({ role, text: messageText(message) });
      }
      continue;
    }
    if (isAssistantMessage(message)) {
      // 非首轮请求里回传的 assistant 历史已经由上一轮“回复”展示，
      // 请求区只保留本轮用户输入，避免重复。
      if (skipAssistant) continue;
      out.push(renderAssistantContent(
        assistantFromReply(message)));
      continue;
    }
    if (role === 'user') {
      if (Array.isArray(message.tool_results) &&
        message.tool_results.length) {
        out.push(renderToolResults(message.tool_results));
      }
      if (isToolResultMessage(message)) continue;
      const text = messageText(message);
      // 历史区按原样展示，不再套用当前请求的 system 注入清洗。
      if (verbatim) {
        if (text) out.push(renderUserText(text));
        continue;
      }
      if (isInjectedUserText(text)) {
        if (systemEntries) {
          systemEntries.push({ role: 'system', text });
        }
        continue;
      }
      const split = splitSystemText(text);
      const xml = splitXmlBlocks(split.text);
      out.push(renderXmlBlockList(xml.blocks));
      if (xml.text) out.push(renderUserText(xml.text));
      continue;
    }
    out.push(renderMessage(message, toolNames));
  }
  return out.join('');
}

function renderRequestSection(doc, item) {
  const messages = Array.isArray(doc.messages) ? doc.messages : [];
  const systemEntries = [];
  const toolNames = collectToolNames(messages);
  const bodyHtml = renderMessageList(
    messages, toolNames, systemEntries, !doc.bootstrap);
  let messagesHtml = renderSystemBlock(systemEntries) + bodyHtml;
  if (!messagesHtml) {
    messagesHtml = '<div class="muted">本轮没有新增消息。</div>';
  }

  // 上线首条记录可能带有完整历史：把历史折叠，保留最后一轮用户输入。
  if (doc.bootstrap && messages.length) {
    let lastUser = -1;
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (message && message.role === 'user' &&
        !isToolResultMessage(message)) {
        lastUser = index;
        break;
      }
    }
    if (lastUser > 0) {
      const tail = messages.slice(lastUser);
      const history = filterHistoryMessages(
        messages.slice(0, lastUser));
      if (history.length) {
        const lazy = history.length > 200;
        messagesHtml = renderSystemBlock(systemEntries) +
          '<details class="system-block"' +
          (lazy ? ' data-history="1"' : '') +
          '><summary>历史上下文（' + history.length +
          ' 条，点击展开）</summary>' +
          '<div class="history-body">' +
          (lazy
            ? '<div class="muted">展开后加载历史消息。</div>'
            : renderMessageList(
              history, toolNames, null, false, true)) +
          '</div></details>' +
          renderMessageList(tail, toolNames, null, true);
      }
    }
  }

  const kv = [
    ['method', doc.method],
    ['path', doc.path],
    ['backend', doc.backend],
    ['model', doc.model],
    ['client', doc.client_ip],
    ['status', doc.status],
    ['context', doc.message_count]
  ].filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => '<span>' + esc(key) + ' <b>' +
      esc(value) + '</b></span>')
    .join('');

  const jsonMessages = requestJsonMessages(doc);
  const requestSize = byteLength(jsonText(jsonMessages));
  return '<section class="block"><h3>请求</h3>' +
    '<div class="kv">' + kv + '</div>' + messagesHtml +
    '<details data-json="request" data-size="' + requestSize +
    '"><summary>本轮消息 JSON（' +
    fmtBytes(requestSize, 2) + '）</summary>' +
    '<div class="json-block" data-name="request-' +
    esc(doc.request_id) + '.json"></div></details>' +
    '</section>';
}

function assistantFromReply(reply) {
  if (!reply || typeof reply !== 'object') {
    return { content: '', reasoning: '', tool_calls: [], tool_results: [] };
  }
  return {
    content: reply.text || '',
    reasoning: reply.thinking || '',
    tool_calls: reply.tool_calls || [],
    tool_results: reply.tool_results || []
  };
}

function renderAssistantContent(assistant) {
  let content = '';
  if (assistant.reasoning) {
    content += '<details class="xml-block"><summary>推理过程（' +
      fmtNum(assistant.reasoning.length) + ' 字，点击展开）</summary><pre>' +
      esc(assistant.reasoning) + '</pre></details>';
  }
  const hasToolCalls = Array.isArray(assistant.tool_calls) &&
    assistant.tool_calls.length > 0;
  if (assistant.content) {
    const split = splitXmlBlocks(assistant.content);
    if (split.text) {
      content += '<div class="msg role-assistant">' +
        '<div class="role">assistant</div><pre>' +
        esc(split.text) + '</pre></div>';
    }
    content += renderXmlBlockList(split.blocks);
  }
  if (hasToolCalls) {
    content += '<div class="tools"><div class="role">tool_calls</div><pre>' +
      pretty(assistant.tool_calls) + '</pre></div>';
  }
  if (Array.isArray(assistant.tool_results) &&
    assistant.tool_results.length) {
    content += renderToolResults(assistant.tool_results);
  }
  return content;
}

const JSON_ACTION_ICONS = {
  copy: '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<rect x="9" y="9" width="11" height="11" rx="2" fill="none" ' +
    'stroke="currentColor" stroke-width="1.8"/>' +
    '<path d="M5 15V6a2 2 0 0 1 2-2h9" fill="none" ' +
    'stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>' +
    '</svg>',
  download: '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<path d="M12 4v11M8 11l4 4 4-4M5 20h14" fill="none" ' +
    'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" ' +
    'stroke-linejoin="round"/></svg>'
};
function jsonActions() {
  return '<div class="json-actions">' +
    '<button type="button" data-action="copy" title="复制" ' +
    'aria-label="复制">' + JSON_ACTION_ICONS.copy + '</button>' +
    '<button type="button" data-action="download" title="下载" ' +
    'aria-label="下载">' + JSON_ACTION_ICONS.download + '</button>' +
    '</div>';
}
function setupMessageCollapse(container) {
  // 用户输入和 assistant 消息完整展示，工具结果等内容超过一行时折叠。
  const pres = container.querySelectorAll(
    '.msg.role-tool pre, .tools pre'
  );
  const targets = [];
  for (const pre of pres) {
    const lineHeight = parseFloat(getComputedStyle(pre).lineHeight) || 20;
    if (pre.scrollHeight > lineHeight + 2) targets.push(pre);
  }
  for (const pre of targets) {
    const wrapper = document.createElement('div');
    wrapper.className = 'msg-body';
    pre.parentNode.insertBefore(wrapper, pre);
    wrapper.append(pre);

    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'msg-toggle';
    button.setAttribute('aria-label', '展开');
    button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' +
      '<path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" ' +
      'stroke-width="2" stroke-linecap="round" ' +
      'stroke-linejoin="round"/></svg>';
    button.onclick = () => {
      const collapsed = pre.classList.toggle('is-collapsed');
      button.classList.toggle('expanded', !collapsed);
      button.setAttribute('aria-label', collapsed ? '展开' : '收起');
    };
    pre.classList.add('is-collapsed');
    wrapper.append(button);
  }
}

async function copyToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.style.position = 'fixed';
  area.style.left = '-9999px';
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } finally {
    area.remove();
  }
  if (!ok) throw new Error('copy failed');
}

function setupJsonBlock(block, fullText) {
  const pre = block.querySelector('pre');
  if (!pre) return;
  const text = fullText !== undefined ? fullText : pre.textContent;
  const name = block.dataset.name || 'data.json';
  const copy = block.querySelector('[data-action="copy"]');
  const download = block.querySelector('[data-action="download"]');
  if (copy) {
    copy.onclick = async () => {
      try {
        await copyToClipboard(text);
        showToast('已复制');
      } catch (_) {
        showNotice('复制失败，请手动选择内容复制。', true);
      }
    };
  }
  if (download) {
    download.onclick = () => {
      const blob = new Blob([text], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = name;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
  }
}

const LARGE_JSON_BYTES = 512 * 1024;
const JSON_PREVIEW_CHARS = 256 * 1024;

function formatJsonValue(value, compact) {
  if (compact) {
    try { return JSON.stringify(value); }
    catch (_) { return jsonText(value); }
  }
  return jsonText(value);
}

function setupLazyJson(container, doc) {
  for (const details of container.querySelectorAll('details[data-json]')) {
    details.addEventListener('toggle', () => {
      if (!details.open) return;
      const block = details.querySelector('.json-block');
      if (!block || block.dataset.loaded === '1' ||
        block.dataset.loading === '1') return;
      block.dataset.loading = '1';
      block.innerHTML = '<div class="loading">加载中…</div>';
      setTimeout(() => {
        const size = Number(details.dataset.size || 0);
        const large = size > LARGE_JSON_BYTES;
        let text;
        if (details.dataset.json === 'request') {
          text = formatJsonValue(requestJsonMessages(doc), large);
        } else {
          text = formatJsonValue(doc.replies ?? null, large);
        }
        block.innerHTML = jsonActions();
        const pre = document.createElement('pre');
        const truncated = large && text.length > JSON_PREVIEW_CHARS;
        pre.textContent = truncated
          ? text.slice(0, JSON_PREVIEW_CHARS) +
            '\n\n…（内容较大，已截断预览）'
          : text;
        block.append(pre);
        if (truncated) {
          const more = document.createElement('button');
          more.type = 'button';
          more.className = 'json-more';
          more.textContent = '加载完整内容';
          more.onclick = () => {
            more.disabled = true;
            more.textContent = '加载中…';
            setTimeout(() => {
              pre.textContent = text;
              more.remove();
            }, 20);
          };
          block.append(more);
        }
        block.dataset.loaded = '1';
        delete block.dataset.loading;
        setupJsonBlock(block, text);
      }, 20);
    });
  }
}

function setupHistoryLazy(container, doc) {
  for (const details of container.querySelectorAll('details[data-history]')) {
    details.addEventListener('toggle', () => {
      if (!details.open || details.dataset.loaded === '1') return;
      const body = details.querySelector('.history-body');
      if (!body) return;
      const messages = Array.isArray(doc.messages) ? doc.messages : [];
      let lastUser = -1;
      for (let index = messages.length - 1; index >= 0; index -= 1) {
        const message = messages[index];
        if (message && message.role === 'user' &&
          !isToolResultMessage(message)) {
          lastUser = index;
          break;
        }
      }
      const history = lastUser > 0
        ? filterHistoryMessages(messages.slice(0, lastUser)) : [];
      body.innerHTML = renderMessageList(
        history, collectToolNames(messages), null, false, true);
      details.dataset.loaded = '1';
      setupMessageCollapse(body);
    });
  }
}

function renderResponseSection(doc, item) {
  const replies = Array.isArray(doc.replies) ? doc.replies : [];
  const usage = doc.usage || {};
  let content = '';
  for (const reply of replies) {
    content += renderAssistantContent(
      assistantFromReply(reply));
  }
  if (!content) {
    content = '<div class="muted">未记录助手回复。</div>';
  }
  const kv = [
    ['prompt', usage.prompt_tokens],
    ['completion', usage.completion_tokens],
    ['rate', fmtRate(usage.completion_tokens, doc.duration_ms)],
    ['cache', usage.cache_read_tokens],
    ['duration', fmtDuration(doc.duration_ms)],
    ['source', usageSourceLabel(usage.source), 'plain'],
    ['', finishReasonLabel(doc.finish_reason), 'muted']
  ].filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value, style = 'bold']) => {
      const content = style === 'bold'
        ? '<b>' + esc(value) + '</b>'
        : '<span class="kv-' + style + '">' + esc(value) + '</span>';
      return '<span>' + (key ? esc(key) + ' ' : '') + content + '</span>';
    })
    .join('');

  const responseText = replies.length ? jsonText(replies) : '';
  const responseSize = byteLength(responseText);
  const responseHtml = responseText
    ? ('<details data-json="response" data-size="' + responseSize +
      '"><summary>回复 JSON（' +
      fmtBytes(responseSize, 2) + '）</summary>' +
      '<div class="json-block" data-name="response-' +
      esc(doc.request_id) + '.json"></div></details>')
    : '<div class="muted">回复内容未保存。</div>';
  return '<section class="block"><h3>回复</h3>' +
    '<div class="kv">' + kv + '</div>' + content + responseHtml +
    '</section>';
}

function renderDocument(doc, item) {
  let banner = '';
  if (doc.oversize) {
    banner = '<div class="error" style="margin-top:10px">该轮内容超过采集阈值，未完整记录消息。</div>';
  } else if (doc.error) {
    banner = '<div class="error" style="margin-top:10px">错误：' +
      esc(doc.error) + '</div>';
  }
  const flags = [];
  if (doc.aborted) flags.push('客户端中断');
  if (doc.usage && doc.usage.source === 'estimated') {
    flags.push('token 为估算值');
  }
  const flagText = flags.length
    ? '<div class="kv">' + flags.map(esc).join(' · ') + '</div>' : '';
  return flagText + banner +
    renderRequestSection(doc, item) +
    renderResponseSection(doc, item);
}

const filterToggle = document.getElementById('filter-toggle');
const filterToggleLabel = document.getElementById('filter-toggle-label');
const filterPanel = document.getElementById('filter-panel');
filterToggle.onclick = function () {
  const expanded = filterToggle.getAttribute('aria-expanded') === 'true';
  filterToggle.setAttribute('aria-expanded', String(!expanded));
  filterPanel.hidden = expanded;
  filterToggleLabel.textContent = expanded ? '展开' : '收起';
};

document.getElementById('edit-toggle').onclick = function () {
  if (!state.sessions.length || state.deleting) return;
  state.editing = true;
  renderSessionList();
};
document.getElementById('finish-edit').onclick = function () {
  state.editing = false;
  state.selectedIds.clear();
  renderSessionList();
};
document.getElementById('select-all').onchange = function () {
  const ids = state.sessions.map(item => item.id);
  if (this.checked) ids.forEach(id => state.selectedIds.add(id));
  else ids.forEach(id => state.selectedIds.delete(id));
  renderSessionList();
};
document.getElementById('delete-selected').onclick = function () {
  deleteSessions(Array.from(state.selectedIds));
};
document.getElementById('delete-session').onclick = function () {
  if (state.selected) deleteSessions([state.selected]);
};

document.getElementById('apply').onclick = function () {
  closeRangePopup(true);
  loadSessions(true);
};
document.getElementById('reset').onclick = function () {
  for (const id of ['f-user', 'f-model', 'f-q']) {
    document.getElementById(id).value = '';
  }
  applyDefaultRange();
  closeRangePopup(true);
  loadSessions(true);
};
document.getElementById('prev-page').onclick = () => changePage(-1);
document.getElementById('next-page').onclick = () => changePage(1);
const pageJump = document.getElementById('page-jump');
pageJump.addEventListener('keydown', event => {
  if (event.key === 'Enter') {
    event.preventDefault();
    jumpToPage();
  }
});
pageJump.addEventListener('change', jumpToPage);
setupPageSizeCombo();
document.getElementById('refresh').onclick = async function () {
  await Promise.all([loadStats(), loadFilterOptions()]);
  if (state.selected) {
    await openSession(state.selected);
  } else {
    await loadSessions(true);
  }
};
document.getElementById('back').onclick = function () {
  document.body.classList.remove('show-detail');
};
const queryInput = document.getElementById('f-q');
queryInput.addEventListener('keydown', event => {
  if (event.key === 'Enter') loadSessions(true);
});

function parseDateTimeInput(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}
function formatDateTimeInput(date) {
  const pad = value => String(value).padStart(2, '0');
  return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' +
    pad(date.getDate()) + 'T' + pad(date.getHours()) + ':' +
    pad(date.getMinutes());
}
function startOfDay(date) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate());
}
function addDays(date, days) {
  const next = new Date(date);
  next.setDate(next.getDate() + days);
  return next;
}
function syncRangeLabel() {
  const from = document.getElementById('f-from').value.replace('T', ' ');
  const to = document.getElementById('f-to').value.replace('T', ' ');
  const text = from || to
    ? (from || '…') + ' ~ ' + (to || '…')
    : '时间范围';
  const label = document.getElementById('range-label');
  label.textContent = text;
  label.classList.toggle('is-empty', !from && !to);
  document.getElementById('range-trigger').title = text;
}
const rangeTrigger = document.getElementById('range-trigger');
const rangePopup = document.getElementById('range-popup');
const rangeFrom = document.getElementById('f-from');
const rangeTo = document.getElementById('f-to');
let rangeSnapshot = null;

function positionRangePopup() {
  const triggerRect = rangeTrigger.getBoundingClientRect();
  const panel = rangeTrigger.closest('.sidebar') || rangeTrigger;
  const panelRect = panel.getBoundingClientRect();
  const margin = 12;
  const width = Math.min(panelRect.width, window.innerWidth - margin * 2);
  rangePopup.style.width = width + 'px';
  let left = panelRect.left;
  left = Math.min(Math.max(left, margin), window.innerWidth - width - margin);
  rangePopup.style.left = left + 'px';
  const height = rangePopup.offsetHeight;
  let top = triggerRect.bottom + 6;
  if (top + height > window.innerHeight - margin) {
    top = Math.max(margin, triggerRect.top - height - 6);
  }
  rangePopup.style.top = top + 'px';
}
function openRangePopup() {
  rangeSnapshot = [rangeFrom.value, rangeTo.value];
  rangePopup.hidden = false;
  rangeTrigger.setAttribute('aria-expanded', 'true');
  positionRangePopup();
  rangeFrom.focus();
}
function closeRangePopup(keepChanges) {
  if (!keepChanges && rangeSnapshot) {
    rangeFrom.value = rangeSnapshot[0];
    rangeTo.value = rangeSnapshot[1];
    syncRangeLabel();
  }
  rangeSnapshot = null;
  rangePopup.hidden = true;
  rangeTrigger.setAttribute('aria-expanded', 'false');
}
function setRange(start, end) {
  rangeFrom.value = formatDateTimeInput(start);
  rangeTo.value = formatDateTimeInput(end);
  syncRangeLabel();
}
function applyDefaultRange() {
  const now = new Date();
  rangeFrom.value = formatDateTimeInput(startOfDay(now));
  rangeTo.value = formatDateTimeInput(new Date(
    now.getFullYear(), now.getMonth(), now.getDate(), 23, 59
  ));
  syncRangeLabel();
}
const PRESETS = {
  today() {
    const end = new Date();
    return [startOfDay(end), end];
  },
  '7d'() {
    const end = new Date();
    return [addDays(startOfDay(end), -6), end];
  },
  week() {
    const end = new Date();
    const start = startOfDay(end);
    start.setDate(start.getDate() - ((start.getDay() + 6) % 7));
    return [start, end];
  },
  '30d'() {
    const end = new Date();
    return [addDays(startOfDay(end), -29), end];
  },
  month() {
    const end = new Date();
    return [new Date(end.getFullYear(), end.getMonth(), 1), end];
  },
};
rangeTrigger.onclick = function (event) {
  event.stopPropagation();
  if (rangePopup.hidden) openRangePopup();
  else closeRangePopup(false);
};
rangePopup.addEventListener('click', event => event.stopPropagation());
for (const button of rangePopup.querySelectorAll('[data-preset]')) {
  button.onclick = function () {
    const preset = PRESETS[this.dataset.preset];
    if (!preset) return;
    const [start, end] = preset();
    setRange(start, end);
  };
}
document.getElementById('range-confirm').onclick = function () {
  // 确认只把起止时间写回范围显示，实际查询仍由“查询”按钮触发。
  closeRangePopup(true);
};
for (const input of [rangeFrom, rangeTo]) {
  input.addEventListener('change', syncRangeLabel);
}
window.addEventListener('resize', () => {
  if (!rangePopup.hidden) positionRangePopup();
});
document.addEventListener('click', () => {
  if (!rangePopup.hidden) closeRangePopup(false);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !rangePopup.hidden) closeRangePopup(false);
});
applyDefaultRange();

async function init() {
  try {
    const response = await fetch(API_LOG_PREFIX + '/status', { cache: 'no-store' });
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const status = await response.json();
    if (!status.enabled) {
      showNotice('会话记录未启用，请检查配置后重启服务。', true, 0);
      return;
    }
    state.accessRequired = Boolean(status.access_required);
    state.bootId = status.boot_id || '';
    state.restartEnabled = status.restart_enabled === true;
    state.restartGraceSeconds = Number(status.restart_grace_seconds) || 30;
    document.getElementById('logout').hidden = !state.accessRequired;
    const restartButton = document.getElementById('restart');
    restartButton.hidden = !state.restartEnabled;
    restartButton.disabled = false;
    if (state.accessRequired) {
      const who = await fetch(API_LOG_PREFIX + '/api/whoami', { cache: 'no-store' });
      if (who.status === 401) {
        showLogin();
        return;
      }
      if (!who.ok) throw new Error('HTTP ' + who.status);
    }
    showApp();
    await Promise.all([
      loadSessions(true), loadStats(), loadFilterOptions()
    ]);
  } catch (error) {
    showNotice('加载失败：' + error.message, true);
  }
}

state.combos.user = setupCombo('f-user', 'user-options', () => state.userOptions);
state.combos.model = setupCombo('f-model', 'model-options', () => state.modelOptions);
init();
