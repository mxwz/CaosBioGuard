import { api, state } from '../api.js';
import { badge, empty, esc, icon, pageHead, skeleton, toast } from '../ui.js';

const TYPE_LABELS = { attendance: '考勤', access: '门禁', admin: '管理', system: '系统' };
const TYPE_ICONS = { attendance: 'users', access: 'shield', admin: 'settings', system: 'warning' };
const RANGE_LABELS = { today: '今天', week: '本周', month: '本月' };

let view = { type: 'attendance', range: 'today', search: '', status: '', offset: 0, items: [], hasMore: false, loading: false };

function itemHtml(type, row) {
  const time = esc(row.timestamp || '');
  if (type === 'attendance') {
    return `<article class="record-card"><div class="record-icon">${icon('users', 17)}</div>
      <div class="record-main"><div><strong>${esc(row.user_name || '—')}</strong>${badge(row.status || '正常', String(row.status || '').includes('迟') ? 'warn' : 'ok')}</div>
      <span>${esc(row.device_id || '—')} · ${esc(row.remark || '考勤记录')}</span></div>
      <time>${time.slice(5, 16)}</time></article>`;
  }
  if (type === 'access') {
    const denied = String(row.status || '').includes('Denied') || String(row.status || '').includes('拒');
    return `<article class="record-card"><div class="record-icon ${denied ? 'danger' : ''}">${icon('shield', 17)}</div>
      <div class="record-main"><div><strong>${esc(row.user_name || '—')}</strong>${badge(row.status || 'Allowed', denied ? 'danger' : 'ok')}</div>
      <span>${esc(row.direction || '通行')} · ${esc(row.device_id || '—')}</span></div>
      <time>${time.slice(5, 16)}</time></article>`;
  }
  if (type === 'admin') {
    return `<article class="record-card"><div class="record-icon">${icon('settings', 17)}</div>
      <div class="record-main"><div><strong>${esc(row.action || '操作')}</strong>${badge(row.sensitivity || 'normal', row.sensitivity === 'high' ? 'warn' : '')}</div>
      <span>${esc(row.admin_name || '—')} · ${esc(row.target || '—')} ${row.details ? '· ' + esc(row.details) : ''}</span></div>
      <time>${time.slice(5, 16)}</time></article>`;
  }
  const level = String(row.level || 'INFO').toUpperCase();
  return `<article class="record-card"><div class="record-icon ${level === 'ERROR' ? 'danger' : ''}">${icon('warning', 17)}</div>
    <div class="record-main"><div><strong>${esc(row.module || 'system')}</strong>${badge(level, level === 'ERROR' ? 'danger' : '')}</div>
    <span>${esc(row.message || '—')}</span></div><time>${time.slice(5, 16)}</time></article>`;
}

function listHtml() {
  if (!view.items.length) return empty('没有符合条件的记录', '换一个时间范围或关键词试试');
  return view.items.map(row => itemHtml(view.type, row)).join('') +
    (view.hasMore ? `<button class="btn ghost block-btn" id="loadMore">加载更多</button>` : '');
}

export async function render(params = {}) {
  const isUser = state.session?.role === 'user';
  view = { type: isUser ? 'attendance' : (params.type || 'attendance'), range: 'today', search: '', status: '', offset: 0, items: [], hasMore: false, loading: false };
  const types = isUser ? { attendance: '我的考勤' } : TYPE_LABELS;
  return `${pageHead('记录查询', isUser ? '我的考勤记录' : '考勤、门禁与管理日志', `<button class="icon-btn" data-refresh aria-label="刷新">${icon('refresh')}</button>`)}
    <div class="segment" id="recordTypes">${Object.entries(types).map(([key, label]) =>
      `<button class="segment-btn ${key === view.type ? 'active' : ''}" data-type="${key}">${label}</button>`).join('')}</div>
    <div class="filter-row" id="recordRanges">${Object.entries(RANGE_LABELS).map(([key, label]) =>
      `<button class="chip ${key === view.range ? 'active' : ''}" data-range="${key}">${label}</button>`).join('')}
      ${isUser ? '' : '<select class="mini-select" id="recordStatus"><option value="">全部状态</option><option value="Allowed">允许</option><option value="Denied">拒绝</option></select>'}
    </div>
    <div class="searchbar">${icon('search', 17)}<input id="recordSearch" placeholder="${isUser ? '搜索设备或状态' : '搜索姓名、设备或内容'}" autocomplete="off"></div>
    <div class="list" id="recordList">${skeleton(4)}</div>`;
}

export function bind(root) {
  const list = root.querySelector('#recordList');
  const status = root.querySelector('#recordStatus');
  const search = root.querySelector('#recordSearch');

  const load = async (reset = false) => {
    if (view.loading) return;
    view.loading = true;
    if (reset) { view.offset = 0; view.items = []; }
    if (list) list.innerHTML = skeleton(4);
    try {
      if (state.session?.role === 'user') {
        const rows = await api('/api/mobile/records?subject=' + encodeURIComponent(state.session.subject || ''));
        const needle = view.search.toLowerCase();
        view.items = (rows || []).filter(row => !needle ||
          [row.user_name, row.device_id, row.status, row.remark].join(' ').toLowerCase().includes(needle));
        view.hasMore = false;
      } else {
        const params = new URLSearchParams({
          type: view.type, range: view.range, limit: '30', offset: String(view.offset),
        });
        if (view.search) params.set('search', view.search);
        if (view.status && (view.type === 'access')) params.set('status', view.status);
        const data = await api('/api/mobile/admin/records?' + params.toString());
        view.items = view.items.concat(data.items || []);
        view.hasMore = Boolean(data.has_more);
        view.offset = view.items.length;
      }
      if (list) list.innerHTML = listHtml();
      root.querySelector('#loadMore')?.addEventListener('click', () => load(false));
    } catch (error) {
      if (list) list.innerHTML = empty('加载失败', error.message);
      toast('记录加载失败：' + error.message, true);
    } finally {
      view.loading = false;
    }
  };

  root.querySelectorAll('[data-type]').forEach(btn => btn.addEventListener('click', () => {
    view.type = btn.dataset.type;
    root.querySelectorAll('[data-type]').forEach(b => b.classList.toggle('active', b === btn));
    const showStatus = ['access'].includes(view.type);
    status?.classList.toggle('hide', !showStatus);
    load(true);
  }));
  root.querySelectorAll('[data-range]').forEach(btn => btn.addEventListener('click', () => {
    view.range = btn.dataset.range;
    root.querySelectorAll('[data-range]').forEach(b => b.classList.toggle('active', b === btn));
    load(true);
  }));
  status?.addEventListener('change', () => { view.status = status.value; load(true); });
  if (search) {
    let timer;
    search.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(() => { view.search = search.value.trim(); load(true); }, 260);
    });
  }
  status?.classList.toggle('hide', view.type !== 'access');
  load(true);
}
