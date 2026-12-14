const SESSION_KEY = 'caos-mobile-session-v2';
const API_BASE_KEY = 'caos-api-base-v2';
const SCHEMA_KEY = 'caos-mobile-schema-v3';

function readConfigBase() {
  try {
    const cfg = window.CAOS_CONFIG || {};
    return String(cfg.apiBase || '').trim();
  } catch (_) {
    return '';
  }
}

export const state = {
  session: null,
  apiBase: '',
  native: false,
};

export function initApi() {
  state.native = Boolean(window.Capacitor) || location.protocol === 'capacitor:' ||
    (location.protocol === 'https:' && location.hostname === 'localhost');
  let savedBase = localStorage.getItem(API_BASE_KEY) || '';
  // 旧 APK 的地址与会话格式已失效；第一次运行新包时做一次干净迁移。
  if (!localStorage.getItem(SCHEMA_KEY)) {
    localStorage.removeItem(API_BASE_KEY);
    localStorage.removeItem(SESSION_KEY);
    localStorage.setItem(SCHEMA_KEY, '1');
    savedBase = '';
  }
  state.apiBase = (savedBase || readConfigBase() || '').replace(/\/+$/, '');
  try {
    const raw = localStorage.getItem(SESSION_KEY);
    if (raw) state.session = JSON.parse(raw);
  } catch (_) {
    state.session = null;
  }
  return state.session;
}

export function setApiBase(value) {
  const normalized = String(value || '').trim().replace(/\/+$/, '');
  state.apiBase = normalized || readConfigBase();
  if (normalized) localStorage.setItem(API_BASE_KEY, normalized);
  else localStorage.removeItem(API_BASE_KEY);
}

export function saveSession(session) {
  state.session = session;
  if (session) localStorage.setItem(SESSION_KEY, JSON.stringify(session));
  else localStorage.removeItem(SESSION_KEY);
}

export function clearSession() {
  state.session = null;
  localStorage.removeItem(SESSION_KEY);
  window.dispatchEvent(new CustomEvent('caos:unauthorized'));
}

export function authHeaders() {
  const headers = {};
  const session = state.session;
  if (session && session.token) headers.Authorization = `Bearer ${session.token}`;
  if (session && session.role === 'user' && session.subject) {
    headers['X-Mobile-Subject'] = session.subject;
  }
  return headers;
}

export async function api(path, options = {}) {
  const opts = Object.assign({}, options);
  opts.headers = Object.assign(authHeaders(), opts.headers || {});
  if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(opts.body);
  }
  let response;
  try {
    response = await fetch(state.apiBase + path, opts);
  } catch (error) {
    throw new Error('网络不可达，请检查服务端地址');
  }
  const text = await response.text();
  let payload = null;
  try { payload = text ? JSON.parse(text) : null; } catch (_) { payload = null; }
  if (response.status === 401) {
    if (state.session) clearSession();
    throw new Error((payload && (payload.error || payload.message)) || '登录已失效');
  }
  if (!response.ok) {
    throw new Error((payload && (payload.error || payload.message)) || `HTTP ${response.status}`);
  }
  if (!payload) throw new Error('服务端返回为空');
  if (payload.status === 'error') throw new Error(payload.error || '请求失败');
  if (payload.ok === false) throw new Error(payload.message || '请求失败');
  if (payload.success === false) throw new Error(payload.message || '请求失败');
  return payload.data !== undefined ? payload.data : payload;
}

export async function rawApi(path, options = {}) {
  const opts = Object.assign({}, options);
  opts.headers = Object.assign(authHeaders(), opts.headers || {});
  const response = await fetch(state.apiBase + path, opts);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response;
}

export async function loginAdmin(secret, apiBase = '') {
  setApiBase(apiBase);
  const data = await api('/api/mobile/login', {
    method: 'POST',
    body: { token: secret, password: secret },
  });
  if (!data || data.role !== 'admin') throw new Error('该凭证不是管理员账号');
  saveSession({ role: 'admin', subject: 'admin', token: (data && data.token) || secret });
  return state.session;
}

export function logout() {
  clearSession();
}
