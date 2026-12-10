import { api, state } from '../api.js';
import { badge, bars, empty, esc, fmtNumber, icon, pageHead, sectionHead, timeAgo } from '../ui.js';

function todayLabel() {
  return new Date().toLocaleDateString('zh-CN', { month: 'long', day: 'numeric', weekday: 'long' });
}

function userDashboard(data) {
  const bio = data.biometrics || {};
  const recent = data.recent || [];
  return `${pageHead('我的工作台', data.subject || state.session?.subject || '')}
    <section class="hero hero-compact">
      <div><p class="eyebrow">今天</p><h2>${fmtNumber(data.today_attendance)}<small> 次考勤</small></h2>
      <p class="hero-note">最近记录与个人模板都在这里。</p></div>
      <div class="hero-orbit">${icon('shield', 34)}</div>
    </section>
    <div class="stat-grid">
      <div class="stat"><span>我的模板</span><b>${fmtNumber(bio.total)}</b><small>已注册特征</small></div>
      <div class="stat"><span>最近记录</span><b>${fmtNumber(recent.length)}</b><small>条</small></div>
    </div>
    ${sectionHead('最近记录', '<button class="link-btn" data-nav="records">全部</button>')}
    <div class="list">${recent.length ? recent.map(row => `
      <article class="row-card"><div class="avatar sm">${esc((row.user_name || '?').slice(0, 1))}</div>
      <div class="row-main"><strong>${esc(row.user_name || '—')}</strong><span>${esc(row.device_id || '—')} · ${esc(row.timestamp || '')}</span></div>
      ${badge(row.status || '通过', String(row.status || '').includes('拒') ? 'warn' : 'ok')}</article>`).join('') : empty('还没有记录')}</div>`;
}

export async function render() {
  if (state.session?.role === 'user') {
    const data = await api('/api/mobile/overview');
    return userDashboard(data);
  }
  const [summary, week] = await Promise.all([
    api('/api/mobile/admin/summary'),
    api('/api/mobile/admin/statistics?range=week').catch(() => null),
  ]);
  const devices = summary.devices || {};
  const recent = summary.recent || [];
  const trend = week?.stats?.attendance?.daily_trend || {};
  const counts = trend.counts || [];
  const dates = (trend.dates || []).map(d => String(d).slice(5));
  const totalEvents = Number(summary.today_attendance || 0) + Number(summary.today_access || 0);
  const system = summary.system || {};
  return `${pageHead('运营总览', todayLabel(), `<button class="icon-btn" data-refresh aria-label="刷新">${icon('refresh')}</button>`)}

    <section class="hero">
      <div class="hero-copy">
        <p class="eyebrow">今日识别流量</p>
        <h2>${fmtNumber(totalEvents)}<small> 次</small></h2>
        <div class="hero-meta"><span class="pulse"><i></i>${devices.local?.device_id ? '本机在线 · ' : ''}${devices.online || 0} 台边缘终端在线</span><span>${esc(system.mode || '本地')} · ${esc(system.version || '')}</span></div>
      </div>
      <div class="hero-orbit">${icon('spark', 34)}</div>
    </section>

    <div class="stat-grid">
      <div class="stat"><span>今日考勤</span><b>${fmtNumber(summary.today_attendance)}</b><small>条签到</small></div>
      <div class="stat"><span>今日门禁</span><b>${fmtNumber(summary.today_access)}</b><small>次放行</small></div>
      <button class="stat stat-button" data-nav="devices"><span>边缘终端</span><b>${fmtNumber(devices.online)}<em>/${fmtNumber(devices.total)}</em></b><small>${summary.pending_approvals ? `${summary.pending_approvals} 台待审批` : '不含云端 Web 主机'}</small></button>
      <div class="stat"><span>特征总数</span><b>${fmtNumber(summary.biometrics?.total)}</b><small>已注册模板</small></div>
    </div>

    <section class="card trend-card">
      ${sectionHead('近 7 天考勤', `<span class="muted">${counts.reduce((a, b) => a + Number(b || 0), 0)} 次</span>`)}
      ${counts.length ? bars(counts, dates) : empty('暂无趋势数据')}
    </section>

    ${sectionHead('快捷操作')}
    <div class="quick-grid">
      <button class="quick" data-nav="features" data-action="enroll"><span class="quick-icon">${icon('plus')}</span><strong>特征注册</strong><small>采集新人员</small></button>
      <button class="quick" data-nav="records"><span class="quick-icon">${icon('list')}</span><strong>记录查询</strong><small>考勤与门禁</small></button>
      <button class="quick" data-nav="devices"><span class="quick-icon">${icon('device')}</span><strong>设备审批</strong><small>${summary.pending_approvals || 0} 台待处理</small></button>
      <button class="quick" data-nav="statistics"><span class="quick-icon">${icon('chart')}</span><strong>数据统计</strong><small>趋势与分布</small></button>
    </div>

    ${sectionHead('最近动态', `<button class="link-btn" data-nav="records">查看全部</button>`)}
    <div class="list">${recent.length ? recent.map(row => `
      <article class="row-card">
        <div class="avatar sm">${esc((row.name || '?').slice(0, 1))}</div>
        <div class="row-main"><strong>${esc(row.name || '—')}</strong><span>${esc(row.type === 'access' ? '门禁' : '考勤')} · ${esc(row.device_id || '—')} · ${timeAgo(row.time)}</span></div>
        ${badge(row.status || '通过', String(row.status || '').includes('拒') ? 'warn' : 'ok')}
      </article>`).join('') : empty('暂无动态', '端侧产生记录后会显示在这里')}</div>

    <section class="system-strip">
      <div>${icon('database', 15)}<span>${esc(system.database || 'sqlite')}</span></div>
      <div>${icon('shield', 15)}<span>${esc(system.mode || '本地运行')}</span></div>
      <div>${icon('clock', 15)}<span>${esc(system.version || '—')}</span></div>
    </section>`;
}
