import { api } from '../api.js';
import {
  badge, empty, esc, icon, openSheet, closeSheet, pageHead, toast, confirmSheet, timeAgo
} from '../ui.js';

let data = null;
let tab = 'registered';

const TABS = [
  ['registered', '已注册'],
  ['pending', '待审批'],
  ['approved', '白名单'],
  ['blocked', '黑名单'],
  ['silent', '静默'],
];

function queuedRows() {
  return data?.queues?.[tab] || [];
}

function tabCount(key) {
  if (key === 'registered') {
    return (data?.registered || []).length;
  }
  return (data?.queues?.[key] || []).length;
}

function shortId(value) {
  const id = String(value || 'unknown');
  return id.length > 20 ? `${id.slice(0, 8)}…${id.slice(-4)}` : id;
}

function deviceCard(row, local = false) {
  const id = row.device_id || row.key || row.uid || 'unknown';
  const online = local || row.is_online;
  const subtitle = local
    ? '本机 · 本地运行'
    : (row.ip_address || row.ip || row.machine_code || row.hardware || '等待上报');
  return `<button class="device-card" data-device="${esc(row.key || id)}" data-registered="${local || tab === 'registered' ? '1' : '0'}" ${local ? 'data-local="1"' : ''} title="${esc(id)}">
    <div class="device-avatar ${online ? 'online' : ''}">${icon('device', 20)}</div>
    <div class="device-main"><div><strong>${esc(shortId(id))}</strong>${local ? badge('本机', 'accent') : ''}${online ? badge('在线', 'ok') : badge('离线')}</div>
      <span>${esc(subtitle)}</span>
      <small>${local ? '本机实时状态' : `最近在线 ${timeAgo(row.last_seen)}`}</small></div>
    ${icon('chevron', 16)}
  </button>`;
}

function queueCard(row) {
  const id = row.device_id || row.key || 'unknown';
  const actions = {
    pending: `<button class="btn small primary" data-approve="${esc(row.key || id)}">通过</button><button class="btn small ghost" data-reject="${esc(row.key || id)}">拒绝</button><button class="btn small danger-ghost" data-block="${esc(row.key || id)}">拉黑</button>`,
    approved: `<button class="btn small ghost" data-release="${esc(row.key || id)}">移出白名单</button><button class="btn small danger-ghost" data-block="${esc(row.key || id)}">拉黑</button>`,
    blocked: `<button class="btn small ghost" data-release="${esc(row.key || id)}">移出黑名单</button>`,
    silent: `<button class="btn small ghost" data-release="${esc(row.key || id)}">立即恢复</button>`,
  }[row.status] || '';
  return `<article class="queue-card">
    <div class="queue-head"><div class="device-avatar">${icon('device', 19)}</div>
      <div class="device-main"><div><strong>${esc(id)}</strong>${badge(row.status === 'pending' ? '待审批' : row.status === 'approved' ? '白名单' : row.status === 'blocked' ? '黑名单' : '静默',
        row.status === 'pending' ? 'warn' : row.status === 'blocked' ? 'danger' : row.status === 'approved' ? 'ok' : '')}</div>
        <span>${esc(row.hardware || row.board_short || row.uid || '未上报硬件')}</span>
        <small>最近请求 ${timeAgo(row.last_seen)}${row.silent_until_text ? ' · 静默至 ' + esc(row.silent_until_text) : ''}</small></div></div>
    <div class="queue-actions">${actions}</div>
  </article>`;
}

function localBlock() {
  const local = data?.local || {};
  return local.device_id ? `<section class="local-device">
    <p class="eyebrow">本机云端</p>
    ${deviceCard(local, true)}
  </section>` : '';
}

function listHtml() {
  if (tab === 'registered') {
    const rows = data?.registered || [];
    return rows.length ? rows.map(row => deviceCard(row, false)).join('') : empty('还没有注册边缘终端');
  }
  const rows = queuedRows();
  return rows.length ? rows.map(queueCard).join('') : empty(tab === 'pending' ? '没有待审批设备' : '这个名单是空的');
}

async function load() {
  data = await api('/api/mobile/admin/devices');
}

async function approval(key, action, ctx) {
  try {
    const out = await api(`/api/mobile/admin/devices/${encodeURIComponent(key)}/approval`, {
      method: 'POST', body: { action, key },
    });
    toast(out.message || '已处理');
    await ctx.reload(true);
  } catch (error) {
    toast('操作失败：' + error.message, true);
  }
}

async function openDevice(key, registered, ctx) {
  if (!registered) return;
  let details = {};
  try { details = await api('/api/device_details/' + encodeURIComponent(key)); } catch (_) { details = {}; }
  const row = (data?.registered || []).find(r => r.device_id === key) || (data?.local?.device_id === key ? data.local : {});
  const source = Object.assign({}, row, details || {});
  openSheet({
    title: '设备详情',
    subtitle: key,
    body: `<div class="detail-hero"><div class="avatar lg">${icon('device', 24)}</div>
      <div><h3>${esc(key)}</h3><p>${source.is_online ? '在线' : '离线'} · ${esc(source.ip_address || source.ip || '未上报地址')}</p></div></div>
      <div class="kv-list">
        <div><span>主板 / 硬件</span><strong>${esc(source.machine_code || source.board_short || source.hardware || '—')}</strong></div>
        <div><span>业务模式</span><strong>${esc(source.business_mode || '—')}</strong></div>
        <div><span>启动方式</span><strong>${esc(source.startup_mode || '—')}</strong></div>
        <div><span>最近在线</span><strong>${esc(source.last_seen || '—')}</strong></div>
        <div><span>设备状态</span><strong>${esc(source.status || '—')}</strong></div>
      </div>
      <form id="deviceSettings" class="form-stack">
        <div class="form-row">
          <label>业务模式<select name="business_mode">
            <option value="Attendance">考勤</option><option value="Access Control">门禁</option><option value="Test">测试</option>
          </select></label>
          <label>启动方式<select name="startup_mode"><option value="Sync">同步</option><option value="Async">异步</option></select></label>
        </div>
        <p class="form-hint">设置会写入云端设备表，端侧下次同步时生效。</p>
        <div class="form-error" id="deviceError"></div>
      </form>
      <button class="btn danger block-btn" data-unbind="${esc(key)}">${icon('x', 16)} 解绑这台设备</button>`,
    actions: `<button class="btn ghost" data-sheet-close>关闭</button><button class="btn primary" id="saveDevice">保存设置</button>`,
    onMount(root) {
      const form = root.querySelector('#deviceSettings');
      form.querySelector('[name=business_mode]').value = source.business_mode || 'Test';
      form.querySelector('[name=startup_mode]').value = source.startup_mode || 'Sync';
      root.querySelector('#saveDevice').addEventListener('click', async () => {
        const btn = root.querySelector('#saveDevice');
        btn.disabled = true;
        try {
          await api('/api/device_settings/' + encodeURIComponent(key), {
            method: 'POST',
            body: {
              business_mode: form.querySelector('[name=business_mode]').value,
              startup_mode: form.querySelector('[name=startup_mode]').value,
            },
          });
          toast('设置已保存');
          closeSheet();
          await ctx.reload(true);
        } catch (error) {
          root.querySelector('#deviceError').textContent = error.message;
          toast('保存失败', true);
        } finally { btn.disabled = false; }
      });
      root.querySelector('[data-unbind]')?.addEventListener('click', async () => {
        const ok = await confirmSheet('解绑设备', `确认解绑「${key}」？设备记录会从云端移除。`, '解绑');
        if (!ok) return;
        try {
          await api('/api/mobile/admin/devices/' + encodeURIComponent(key), { method: 'DELETE' });
          closeSheet();
          toast('设备已解绑');
          await ctx.reload(true);
        } catch (error) { toast('解绑失败：' + error.message, true); }
      });
    }
  });
}

export async function render() {
  await load();
  return `${pageHead('设备管理', '本机单独展示；边缘终端不计入云端 Web 主机', `<button class="icon-btn" data-refresh aria-label="刷新">${icon('refresh')}</button>`)}
    ${localBlock()}
    <div class="segment segment-scroll" id="deviceTabs">${TABS.map(([key, label]) =>
      `<button class="segment-btn ${tab === key ? 'active' : ''}" data-tab="${key}">${label}${tabCount(key) ? `<em>${tabCount(key)}</em>` : ''}</button>`).join('')}</div>
    <div class="device-list" id="deviceList">${listHtml()}</div>`;
}

export function bind(root, ctx) {
  const list = root.querySelector('#deviceList');
  const rerenderTabs = () => {
    root.querySelectorAll('[data-tab]').forEach(btn => {
      const active = btn.dataset.tab === tab;
      btn.classList.toggle('active', active);
      const count = tabCount(btn.dataset.tab);
      btn.innerHTML = `${TABS.find(t => t[0] === btn.dataset.tab)?.[1] || ''}${count ? `<em>${count}</em>` : ''}`;
    });
  };
  root.querySelectorAll('[data-tab]').forEach(btn => btn.addEventListener('click', () => {
    tab = btn.dataset.tab;
    rerenderTabs();
    if (list) list.innerHTML = listHtml();
    bindList();
  }));
  const bindList = () => {
    if (!list) return;
    list.querySelectorAll('[data-device]').forEach(btn => btn.addEventListener('click', () => {
      openDevice(btn.dataset.device, btn.dataset.registered === '1', ctx);
    }));
    list.querySelectorAll('[data-approve]').forEach(btn => btn.addEventListener('click', () => approval(btn.dataset.approve, 'approve', ctx)));
    list.querySelectorAll('[data-reject]').forEach(btn => btn.addEventListener('click', () => approval(btn.dataset.reject, 'reject', ctx)));
    list.querySelectorAll('[data-block]').forEach(btn => btn.addEventListener('click', () => approval(btn.dataset.block, 'block', ctx)));
    list.querySelectorAll('[data-release]').forEach(btn => btn.addEventListener('click', () => approval(btn.dataset.release, 'release', ctx)));
  };
  bindList();
  root.querySelector('[data-local]')?.addEventListener('click', event => {
    const btn = event.currentTarget;
    openDevice(btn.dataset.device, true, ctx);
  });
}
