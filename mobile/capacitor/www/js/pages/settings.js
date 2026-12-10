import { api, state } from '../api.js';
import { badge, esc, icon, pageHead, toast } from '../ui.js';

function valueRows(data) {
  const web = data.web_admin || {};
  const services = (data.services || []).map(s => s === 'cloud' ? '云端' : s === 'edge' ? '边缘' : s).join(' + ') || '—';
  const rows = [
    ['运行模式', data.mode || '—'],
    ['数据库', data.database === 'mysql' ? 'MySQL' : 'SQLite'],
    ['部署服务', services],
    ['云端存储', data.cloud_enabled ? '已启用' : '未启用'],
    ['Web 服务', `${web.protocol || 'http'}://${web.host || '0.0.0.0'}:${web.port || 6100}`],
    ['Web 运行方式', web.debug ? '开发模式' : '生产模式'],
    ['本机设备', data.local?.device_id || '—'],
    ['版本', data.version || '—'],
  ];
  return rows.map(([label, value]) => `<div><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
}

function databaseRows(data) {
  const s3 = data.s3 || {};
  const rows = [];
  if (data.database === 'mysql') {
    const db = data.mysql || {};
    rows.push(
      ['MySQL 地址', db.host ? `${db.host}:${db.port || 3306}` : '未配置'],
      ['MySQL 数据库', db.database || '—'],
      ['MySQL 用户', db.user || '—'],
      ['MySQL 密码', db.password_configured ? '已配置（不回显）' : '未配置'],
    );
  } else {
    rows.push(['存储引擎', 'SQLite（本机文件）']);
  }
  rows.push(
    ['对象存储', s3.configured ? `${s3.bucket || '—'} · ${s3.region || 'auto'}` : '未配置'],
    ['存储端点', s3.endpoint && !s3.endpoint.includes('<account_id>') ? s3.endpoint : '未配置'],
  );
  return rows.map(([label, value]) => `<div><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
}

function securityRows(data) {
  const web = data.web_admin || {};
  const sec = data.security || {};
  const notify = data.notify || {};
  const rows = [
    ['管理员 Token', web.token_configured ? '已配置' : '缺失'],
    ['会话超时', `${web.session_timeout || 10} 分钟`],
    ['配置加密', sec.encryption_configured ? '已启用' : '未启用'],
    ['Web 会话密钥', sec.flask_secret_configured ? '已配置' : '未配置'],
    ['通知推送', notify.enabled ? '已启用' : '未启用'],
  ];
  return rows.map(([label, value]) => `<div><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
}

export async function render() {
  const data = await api('/api/mobile/admin/settings');
  const webBase = (state.apiBase || location.origin || '').replace(/\/+$/, '');
  return `${pageHead('系统设置', '运行状态与安全配置概览', `<button class="icon-btn" data-settings-refresh aria-label="刷新">${icon('refresh')}</button>`)}
    <section class="card settings-summary">
      <div class="section-head"><div><p class="eyebrow">RUNTIME</p><h3>运行概览</h3></div>${badge(data.cloud_enabled ? '云边协同' : '单机', data.cloud_enabled ? 'accent' : '')}</div>
      <div class="kv-list">${valueRows(data)}</div>
    </section>
    <section class="card settings-summary">
      <div class="section-head"><div><p class="eyebrow">DATA</p><h3>数据库与存储</h3></div>${badge(data.database === 'mysql' ? 'MySQL' : 'SQLite', 'accent')}</div>
      <div class="kv-list">${databaseRows(data)}</div>
    </section>
    <section class="card settings-summary">
      <div class="section-head"><div><p class="eyebrow">SECURITY</p><h3>安全与通知</h3></div></div>
      <div class="kv-list">${securityRows(data)}</div>
    </section>
    <section class="card settings-form-card">
      <div class="section-head"><div><p class="eyebrow">SYNC</p><h3>同步设置</h3></div></div>
      <form id="settingsForm" class="form-stack">
        <label>同步间隔（秒）<input name="sync_interval" type="number" min="0" max="3600" value="${esc(data.sync_interval ?? 30)}" required></label>
        <p class="form-hint">0 表示实时同步；修改后对后续同步任务生效。</p>
        <button class="btn primary" id="settingsSave" type="submit">保存同步设置</button>
      </form>
    </section>
    <section class="card settings-actions">
      <button class="menu-row" id="syncNow"><span class="menu-icon">${icon('refresh')}</span><div><strong>立即同步一次</strong><small>立即把本地变更推到云端</small></div>${icon('chevron', 16)}</button>
      <a class="menu-row" href="${esc(webBase)}/settings/general" target="_blank" rel="noopener">
        <span class="menu-icon">${icon('settings')}</span><div><strong>打开 Web 后台设置</strong><small>数据库、存储、安全与通知等高风险配置仍在 Web 端</small></div>${icon('external', 16)}
      </a>
    </section>
    <p class="footnote">移动端只开放安全、低风险设置；密钥、数据库连接和权限策略请使用 Web 后台。</p>`;
}

export function bind(root, ctx) {
  root.querySelector('[data-settings-refresh]')?.addEventListener('click', () => ctx.reload());
  const form = root.querySelector('#settingsForm');
  form?.addEventListener('submit', async event => {
    event.preventDefault();
    const button = root.querySelector('#settingsSave');
    const interval = Number(form.querySelector('[name=sync_interval]').value);
    button.disabled = true;
    button.textContent = '保存中…';
    try {
      await api('/api/mobile/admin/settings', {
        method: 'POST',
        body: { sync_interval: interval },
      });
      toast('同步设置已保存');
      await ctx.reload();
    } catch (error) {
      toast('保存失败：' + error.message, true);
    } finally {
      button.disabled = false;
      button.textContent = '保存同步设置';
    }
  });
  root.querySelector('#syncNow')?.addEventListener('click', async () => {
    const button = root.querySelector('#syncNow');
    button.disabled = true;
    try {
      const out = await api('/api/sync_now', { method: 'POST' });
      toast(out?.message || '同步完成');
    } catch (error) {
      toast('同步失败：' + error.message, true);
    } finally {
      button.disabled = false;
    }
  });
}