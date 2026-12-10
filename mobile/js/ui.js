export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

const ICONS = {
  home: '<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V21h14V9.5"/><path d="M9 21v-7h6v7"/>',
  users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
  list: '<path d="M8 6h13M8 12h13M8 18h13"/><path d="M3 6h.01M3 12h.01M3 18h.01"/>',
  device: '<rect x="4" y="2" width="16" height="20" rx="2"/><path d="M9 18h6"/>',
  more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  refresh: '<path d="M20 11a8.1 8.1 0 0 0-15.5-2M4 5v4h4"/><path d="M4 13a8.1 8.1 0 0 0 15.5 2M20 19v-4h-4"/>',
  chevron: '<path d="m9 18 6-6-6-6"/>',
  close: '<path d="M18 6 6 18M6 6l12 12"/>',
  check: '<path d="m20 6-11 11-5-5"/>',
  x: '<path d="M18 6 6 18M6 6l12 12"/>',
  shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/>',
  chart: '<path d="M3 3v18h18"/><path d="m7 15 4-5 4 3 5-7"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.8 2.8-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.5V21h-4v-.1a1.7 1.7 0 0 0-1-1.5 1.7 1.7 0 0 0-1.9.3l-.1.1L4.2 17l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.5-1H3v-4h.1a1.7 1.7 0 0 0 1.5-1 1.7 1.7 0 0 0-.3-1.9L4.2 7 7 4.2l.1.1a1.7 1.7 0 0 0 1.9.3 1.7 1.7 0 0 0 1-1.5V3h4v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1L19.8 7l-.1.1a1.7 1.7 0 0 0-.3 1.9 1.7 1.7 0 0 0 1.5 1h.1v4h-.1a1.7 1.7 0 0 0-1.5 1Z"/>',
  logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/>',
  camera: '<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3Z"/><circle cx="12" cy="13" r="3"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  database: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
  arrow: '<path d="M5 12h14M13 6l6 6-6 6"/>',
  warning: '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4M12 17h.01"/>',
  spark: '<path d="m12 3 1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3Z"/><path d="m19 17 .7 1.9L21.5 20l-1.8.7L19 22l-.7-1.3L16.5 20l1.8-1.1L19 17Z"/>',
  filter: '<path d="M4 5h16M7 12h10M10 19h4"/>',
  download: '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/>',
  external: '<path d="M14 3h7v7"/><path d="M10 14 21 3"/><path d="M21 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5"/>',
};

export function icon(name, size = 18) {
  const body = ICONS[name] || ICONS.spark;
  return `<svg class="icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
}

export function toast(message, bad = false) {
  const el = $('#toast');
  if (!el) return;
  el.textContent = message;
  el.className = 'toast show' + (bad ? ' bad' : '');
  clearTimeout(el._timer);
  el._timer = setTimeout(() => { el.className = 'toast'; }, 2600);
}

export function fmtNumber(value, fallback = '0') {
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString('zh-CN') : fallback;
}

export function fmtTime(value) {
  const text = String(value || '').trim();
  if (!text) return '—';
  return text.length > 16 ? text.slice(5, 16) : text;
}

export function timeAgo(value) {
  const text = String(value || '').trim();
  if (!text) return '—';
  const stamp = new Date(text.replace(' ', 'T')).getTime();
  if (!Number.isFinite(stamp)) return fmtTime(text);
  const diff = Math.max(0, Date.now() - stamp);
  const min = Math.floor(diff / 60000);
  if (min < 1) return '刚刚';
  if (min < 60) return `${min} 分钟前`;
  const hour = Math.floor(min / 60);
  if (hour < 24) return `${hour} 小时前`;
  const day = Math.floor(hour / 24);
  if (day < 7) return `${day} 天前`;
  return fmtTime(text);
}

export function badge(text, tone = '') {
  return `<span class="badge ${tone}">${esc(text)}</span>`;
}

export function empty(text, hint = '') {
  return `<div class="empty"><div class="empty-mark">${icon('spark', 24)}</div><p>${esc(text)}</p>${hint ? `<span>${esc(hint)}</span>` : ''}</div>`;
}

export function skeleton(rows = 3) {
  return `<div class="skeleton-wrap">${Array.from({ length: rows }, () => '<div class="skeleton"></div>').join('')}</div>`;
}

export function pageHead(title, subtitle = '', action = '') {
  return `<div class="page-head"><div><p class="eyebrow">CAOS BIOGUARD</p><h1>${esc(title)}</h1>${subtitle ? `<p class="page-sub">${esc(subtitle)}</p>` : ''}</div>${action}</div>`;
}

export function sectionHead(title, action = '') {
  return `<div class="section-head"><h2>${esc(title)}</h2>${action}</div>`;
}

export function openSheet({ title, subtitle = '', body, actions = '', onMount } = {}) {
  const root = $('#sheetRoot');
  if (!root) return;
  root.innerHTML = `<div class="sheet-backdrop" data-sheet-close></div>
    <section class="sheet" role="dialog" aria-modal="true" aria-label="${esc(title)}">
      <div class="sheet-grab"></div>
      <header class="sheet-head"><div><h2>${esc(title)}</h2>${subtitle ? `<p>${esc(subtitle)}</p>` : ''}</div>
      <button class="icon-btn" data-sheet-close aria-label="关闭">${icon('close')}</button></header>
      <div class="sheet-body">${body || ''}</div>
      ${actions ? `<footer class="sheet-actions">${actions}</footer>` : ''}
    </section>`;
  root.classList.add('open');
  root.setAttribute('aria-hidden', 'false');
  document.body.classList.add('sheet-open');
  if (typeof onMount === 'function') onMount(root);
}

export function closeSheet() {
  const root = $('#sheetRoot');
  if (!root) return;
  root.classList.remove('open');
  root.setAttribute('aria-hidden', 'true');
  root.innerHTML = '';
  document.body.classList.remove('sheet-open');
}

export function confirmSheet(title, message, confirmText = '确认') {
  return new Promise(resolve => {
    openSheet({
      title,
      body: `<p class="confirm-text">${esc(message)}</p>`,
      actions: `<button class="btn ghost" data-confirm="0">取消</button><button class="btn danger" data-confirm="1">${esc(confirmText)}</button>`,
      onMount(root) {
        root.querySelectorAll('[data-confirm]').forEach(btn => btn.addEventListener('click', () => {
          closeSheet();
          resolve(btn.dataset.confirm === '1');
        }, { once: true }));
      }
    });
  });
}

export function bars(series, labels) {
  const values = (series || []).map(v => Number(v) || 0);
  const max = Math.max(1, ...values);
  return `<div class="bars">${values.map((v, i) => `
    <div class="bar-col"><span class="bar-value">${v}</span>
      <div class="bar-track"><i style="height:${Math.max(6, Math.round(v / max * 100))}%"></i></div>
      <span class="bar-label">${esc((labels || [])[i] || '')}</span>
    </div>`).join('')}</div>`;
}
