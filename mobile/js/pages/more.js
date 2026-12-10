import { api, state } from '../api.js';
import { badge, esc, icon, openSheet, pageHead } from '../ui.js';

function menuItem(item) {
  if (item.phase2) {
    return `<button class="menu-row" data-phase2="${esc(item.label)}"><span class="menu-icon">${icon(item.icon)}</span>
      <div><strong>${esc(item.label)}</strong><small>${esc(item.hint || '二期开放')}</small></div>${badge('二期', 'warn')}</button>`;
  }
  return `<a class="menu-row" href="${item.href || '#'}" ${item.nav ? `data-nav="${item.nav}"` : ''} ${item.recordType ? `data-record-type="${item.recordType}"` : ''}>
    <span class="menu-icon">${icon(item.icon)}</span><div><strong>${esc(item.label)}</strong><small>${esc(item.hint || '')}</small></div>${icon('chevron', 16)}</a>`;
}

export async function render() {
  const isAdmin = state.session?.role === 'admin';
  let summary = null;
  if (isAdmin) {
    try { summary = await api('/api/mobile/admin/summary'); } catch (_) { summary = null; }
  }
  const system = summary?.system || {};
  const subject = state.session?.subject || '未登录';
  return `${pageHead('更多', '账号、系统与扩展能力')}
    <section class="profile-card">
      <div class="avatar xl">${esc(subject.slice(0, 1).toUpperCase())}</div>
      <div><h2>${esc(subject)}</h2><p>${isAdmin ? '云端管理员' : '员工账号'} · ${esc(system.version || 'CaosBioGuard')}</p></div>
      ${badge(isAdmin ? 'ADMIN' : 'USER', isAdmin ? 'accent' : '')}
    </section>
    <div class="menu-group">
      <p class="menu-label">运营</p>
      ${menuItem({ label: '数据统计', hint: '趋势、通行率与设备筛选', icon: 'chart', nav: 'statistics' })}
      ${menuItem({ label: '模态可用性', hint: '引擎与采集硬件状态', icon: 'spark', nav: 'availability' })}
      ${menuItem({ label: '运行日志', hint: '系统错误与运行事件', icon: 'warning', nav: 'records', recordType: 'system' })}
      ${menuItem({ label: '管理日志', hint: '后台操作审计', icon: 'settings', nav: 'records', recordType: 'admin' })}
    </div>
    <div class="menu-group">
      <p class="menu-label">扩展</p>
      ${menuItem({ label: '特征比对', hint: '人脸 1:1 比对与 1:N 检索', icon: 'users', nav: 'compare' })}
      ${menuItem({ label: 'AI 助手', hint: '自然语言查询与诊断', icon: 'spark', nav: 'assistant' })}
      ${menuItem({ label: '巡检日报', hint: 'Agent 巡检报告', icon: 'shield', nav: 'reports' })}
      ${menuItem({ label: '系统设置', hint: '运行模式、数据库与安全概览', icon: 'settings', nav: 'settings' })}
    </div>
    <div class="menu-group">
      <p class="menu-label">系统</p>
      ${isAdmin ? `<div class="kv-list compact"><div><span>运行模式</span><strong>${esc(system.mode || '—')}</strong></div>
        <div><span>数据库</span><strong>${esc(system.database || '—')}</strong></div>
        <div><span>版本</span><strong>${esc(system.version || '—')}</strong></div></div>` : ''}
      <button class="menu-row danger-text" data-logout><span class="menu-icon">${icon('logout')}</span><div><strong>退出登录</strong><small>清除本机保存的凭证</small></div></button>
    </div>
    <p class="footnote">CaosBioGuard · 多模态生物识别与边缘协同</p>`;
}

export function bind(root, ctx) {
  root.querySelectorAll('[data-phase2]').forEach(btn => btn.addEventListener('click', () => {
    openSheet({
      title: btn.dataset.phase2,
      subtitle: '二期功能',
      body: `<p class="confirm-text">该能力已列入移动端二期：会复用 Web 后台现有接口与权限模型，不在本期改动。</p>`,
      actions: `<button class="btn primary" data-sheet-close>知道了</button>`,
    });
  }));
  root.querySelector('[data-logout]')?.addEventListener('click', () => {
    ctx.logout();
  });
}
