import { initApi, loginAdmin, loginUser, logout, state } from './js/api.js';
import { $, closeSheet, esc, icon, toast } from './js/ui.js';
import * as dashboard from './js/pages/dashboard.js';
import * as features from './js/pages/features.js';
import * as records from './js/pages/records.js';
import * as devices from './js/pages/devices.js';
import * as statistics from './js/pages/statistics.js';
import * as availability from './js/pages/availability.js';
import * as more from './js/pages/more.js';

const PAGES = { dashboard, features, records, devices, statistics, availability, more };
const ADMIN_TABS = [
  ['dashboard', '首页', 'home'],
  ['features', '特征', 'users'],
  ['records', '记录', 'list'],
  ['devices', '设备', 'device'],
  ['more', '更多', 'more'],
];
const USER_TABS = [
  ['dashboard', '首页', 'home'],
  ['records', '记录', 'list'],
  ['more', '更多', 'more'],
];
const ADMIN_ONLY = new Set(['features', 'devices', 'statistics', 'availability']);

let currentPage = 'dashboard';
let currentParams = {};
let renderSeq = 0;

function isAdmin() {
  return state.session?.role === 'admin';
}

function parseHash() {
  const raw = String(location.hash || '').replace(/^#\/?/, '');
  if (!raw) return { page: 'dashboard', params: {} };
  const [page, query = ''] = raw.split('?');
  const params = {};
  new URLSearchParams(query).forEach((value, key) => { params[key] = value; });
  return { page: PAGES[page] ? page : 'dashboard', params };
}

function hashFor(page, params = {}) {
  const query = new URLSearchParams();
  if (params.type) query.set('type', params.type);
  const suffix = query.toString();
  return `#/${page}${suffix ? '?' + suffix : ''}`;
}

function pageAllowed(page) {
  return isAdmin() || !ADMIN_ONLY.has(page);
}

function renderTabs() {
  const tabs = isAdmin() ? ADMIN_TABS : USER_TABS;
  const bar = $('#tabbar');
  if (!bar) return;
  bar.innerHTML = tabs.map(([key, label, ico]) => `
    <button class="tab-btn ${key === currentPage ? 'active' : ''}" data-nav="${key}">
      <span>${icon(ico, 20)}</span><label>${esc(label)}</label>
    </button>`).join('');
  const avatar = $('#topAvatar');
  if (avatar) avatar.textContent = (state.session?.subject || 'A').slice(0, 1).toUpperCase();
  const dot = $('#connDot');
  if (dot) dot.classList.toggle('ok', Boolean(state.session));
}

function showLogin() {
  $('#boot')?.classList.add('hidden');
  $('#appView')?.classList.add('hidden');
  $('#loginView')?.classList.remove('hidden');
  const token = $('#adminToken');
  if (token && !token.value && state.session?.token) token.value = state.session.token;
  renderTabs();
}

function showApp() {
  $('#boot')?.classList.add('hidden');
  $('#loginView')?.classList.add('hidden');
  $('#appView')?.classList.remove('hidden');
  applyRoute(true);
}

async function renderPage() {
  if (!state.session) return showLogin();
  if (!pageAllowed(currentPage)) currentPage = 'dashboard';
  const seq = ++renderSeq;
  const root = $('#page');
  if (!root) return;
  root.innerHTML = `<div class="page-loading"><div class="spinner"></div><p>加载中</p></div>`;
  renderTabs();
  const ctx = {
    params: currentParams,
    navigate: (page, params = {}) => go(page, params),
    reload: () => renderPage(),
    logout: () => {
      logout();
      showLogin();
    },
  };
  try {
    const page = PAGES[currentPage] || dashboard;
    const html = await page.render(currentParams);
    if (seq !== renderSeq) return;
    root.innerHTML = html;
    if (typeof page.bind === 'function') page.bind(root, ctx);
    renderTabs();
    window.scrollTo(0, 0);
  } catch (error) {
    if (seq !== renderSeq) return;
    root.innerHTML = `<div class="page-error"><div class="error-mark">!</div><h2>页面加载失败</h2><p>${esc(error.message)}</p>
      <button class="btn primary" data-retry>重试</button></div>`;
    root.querySelector('[data-retry]')?.addEventListener('click', () => renderPage());
    toast(error.message, true);
  }
}

async function go(page, params = {}, push = true) {
  if (!state.session) return showLogin();
  if (!PAGES[page]) page = 'dashboard';
  if (!pageAllowed(page)) {
    toast('当前账号没有该权限', true);
    return;
  }
  currentPage = page;
  currentParams = params || {};
  if (push) {
    const next = hashFor(page, currentParams);
    if (location.hash !== next) history.pushState({ page, params: currentParams }, '', next);
  }
  await renderPage();
}

function applyRoute(replace = false) {
  const { page, params } = parseHash();
  if (!state.session) return showLogin();
  if (!pageAllowed(page)) {
    currentPage = 'dashboard';
    currentParams = {};
    if (replace) history.replaceState({ page: 'dashboard', params: {} }, '', '#/dashboard');
  } else {
    currentPage = page;
    currentParams = params;
  }
  renderPage();
}

function setLoading(button, loading, text = '') {
  if (!button) return;
  if (loading) {
    button.dataset.label = button.textContent;
    button.textContent = text || '处理中…';
    button.disabled = true;
  } else {
    button.textContent = button.dataset.label || button.textContent;
    button.disabled = false;
  }
}

function bindLogin() {
  const loginView = $('#loginView');
  if (!loginView) return;
  loginView.querySelectorAll('[data-role]').forEach(btn => btn.addEventListener('click', () => {
    const role = btn.dataset.role;
    loginView.querySelectorAll('[data-role]').forEach(b => b.classList.toggle('active', b === btn));
    $('#adminForm')?.classList.toggle('hidden', role !== 'admin');
    $('#userForm')?.classList.toggle('hidden', role !== 'user');
  }));

  const serverInput = $('#serverBase');
  if (state.apiBase) serverInput.value = state.apiBase;
  else if (state.native && !window.CAOS_CONFIG?.apiBase) serverInput.placeholder = '例如：http://服务器地址:6100';

  $('#adminForm')?.addEventListener('submit', async event => {
    event.preventDefault();
    const token = $('#adminToken').value.trim();
    const base = $('#serverBase').value.trim();
    if (!token) return toast('请输入管理员 Token', true);
    if (!base && !state.apiBase && state.native) return toast('请填写服务端地址', true);
    const button = $('#adminLogin');
    setLoading(button, true, '连接中…');
    try {
      await loginAdmin(token, base);
      showApp();
      toast('已进入管理工作台');
    } catch (error) {
      toast('登录失败：' + error.message, true);
    } finally {
      setLoading(button, false);
    }
  });

  $('#userForm')?.addEventListener('submit', async event => {
    event.preventDefault();
    const subject = $('#userSubject').value.trim();
    const pin = $('#userPin').value.trim();
    const base = $('#userServerBase').value.trim();
    if (!subject || !pin) return toast('请填写姓名和 PIN', true);
    if (!base && !state.apiBase && state.native) return toast('请填写服务端地址', true);
    const button = $('#userLogin');
    setLoading(button, true, '登录中…');
    try {
      await loginUser(subject, pin, base);
      showApp();
      toast('已进入员工工作台');
    } catch (error) {
      toast('登录失败：' + error.message, true);
    } finally {
      setLoading(button, false);
    }
  });
}

function bindShell() {
  $('#refreshBtn')?.addEventListener('click', () => {
    const btn = $('#refreshBtn');
    btn.classList.add('spin');
    renderPage().finally(() => setTimeout(() => btn.classList.remove('spin'), 300));
  });
  document.addEventListener('click', event => {
    const nav = event.target.closest('[data-nav]');
    if (nav) {
      event.preventDefault();
      const type = nav.dataset.recordType || '';
      const action = nav.dataset.action || '';
      const params = {};
      if (type) params.type = type;
      if (action) params.action = action;
      go(nav.dataset.nav, params);
      return;
    }
    if (event.target.closest('[data-sheet-close]')) {
      closeSheet();
    }
  });
  window.addEventListener('popstate', () => applyRoute());
  window.addEventListener('caos:unauthorized', () => {
    showLogin();
    toast('登录已失效，请重新登录', true);
  });
}

function start() {
  bindLogin();
  bindShell();
  const refresh = $('#refreshBtn');
  if (refresh) refresh.innerHTML = icon('refresh');
  const session = initApi();
  if (session) showApp();
  else showLogin();
  if (!state.native && 'serviceWorker' in navigator && location.protocol.startsWith('http')) {
    navigator.serviceWorker.register('./sw.js').catch(() => {});
  }
}

start();
