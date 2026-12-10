import { api } from '../api.js';
import { badge, bars, empty, esc, fmtNumber, icon, pageHead, skeleton, toast } from '../ui.js';

let range = 'week';
let deviceId = 'all';

function kpi(label, value, sub, tone = '') {
  return `<div class="stat ${tone}"><span>${esc(label)}</span><b>${fmtNumber(value)}</b><small>${esc(sub)}</small></div>`;
}

function bodyHtml(stats, devices) {
  const attendance = stats.attendance || {};
  const access = stats.access || {};
  const user = stats.user || {};
  const system = stats.system || {};
  const trend = attendance.daily_trend || { dates: [], counts: [] };
  const total = (trend.counts || []).reduce((a, b) => a + Number(b || 0), 0);
  const pass = Number(access.total_pass || 0);
  const allowed = Number(access.allowed || 0);
  const denied = Number(access.denied || 0);
  const ratio = pass ? Math.round(allowed / pass * 100) : 0;
  return `<div class="stat-grid">
      ${kpi('人员总数', user.total, '当前模板主体')}
      ${kpi('区间考勤', total, '签到记录')}
      ${kpi('区间通行', pass, `${allowed} 允许 / ${denied} 拒绝`)}
      ${kpi('系统错误', system.error_count, 'ERROR 日志', system.error_count ? 'warn' : '')}
    </div>
    <section class="card trend-card">
      <div class="section-head"><h2>考勤趋势</h2><span class="muted">${range === 'month' ? '按日' : '按日'}</span></div>
      ${(trend.counts || []).length ? bars(trend.counts, (trend.dates || []).map(d => String(d).slice(5))) : empty('暂无趋势数据')}
    </section>
    <section class="card split-card">
      <div><p class="eyebrow">门禁通过率</p><div class="ring-chart" style="--pct:${ratio}"><span>${ratio}%</span></div></div>
      <div class="split-copy"><div><strong>${fmtNumber(allowed)}</strong><span>允许通行</span></div>
        <div><strong>${fmtNumber(denied)}</strong><span>拒绝通行</span></div>
        <div><strong>${fmtNumber(user.has_image)}</strong><span>已有人脸底图</span></div></div>
    </section>
    <section class="card">
      <div class="section-head"><h2>设备筛选</h2>${badge(deviceId === 'all' ? '全部设备' : deviceId, 'accent')}</div>
      <div class="chip-wrap">${['all', ...(devices || []).map(d => typeof d === 'string' ? d : d.device_id).filter(Boolean)].map(id =>
        `<button class="chip ${id === deviceId ? 'active' : ''}" data-device-filter="${esc(id)}">${esc(id === 'all' ? '全部' : id)}</button>`).join('')}</div>
    </section>`;
}

async function load(root) {
  const target = root.querySelector('#statsBody');
  if (target) target.innerHTML = skeleton(4);
  try {
    const [statsData, devicesData] = await Promise.all([
      api(`/api/mobile/admin/statistics?range=${encodeURIComponent(range)}&device_id=${encodeURIComponent(deviceId)}`),
      api('/api/mobile/admin/devices').catch(() => ({ registered: [], local: {} })),
    ]);
    if (target) {
      const deviceIds = Array.from(new Set(
        (devicesData.registered || []).map(d => d.device_id).filter(Boolean),
      ));
      target.innerHTML = bodyHtml(statsData.stats || {}, deviceIds);
      bindFilters(root);
    }
  } catch (error) {
    if (target) target.innerHTML = empty('统计加载失败', error.message);
    toast('统计加载失败', true);
  }
}

function bindFilters(root) {
  root.querySelectorAll('[data-device-filter]').forEach(btn => btn.addEventListener('click', () => {
    deviceId = btn.dataset.deviceFilter;
    load(root);
  }));
}

export async function render() {
  return `${pageHead('数据统计', '按时间与设备查看运营指标', `<button class="icon-btn" data-refresh aria-label="刷新">${icon('refresh')}</button>`)}
    <div class="filter-row" id="statsRanges">
      <button class="chip ${range === 'today' ? 'active' : ''}" data-range="today">今天</button>
      <button class="chip ${range === 'week' ? 'active' : ''}" data-range="week">本周</button>
      <button class="chip ${range === 'month' ? 'active' : ''}" data-range="month">本月</button>
      <button class="chip ${range === 'year' ? 'active' : ''}" data-range="year">今年</button>
    </div>
    <div id="statsBody">${skeleton(4)}</div>`;
}

export function bind(root) {
  root.querySelectorAll('[data-range]').forEach(btn => btn.addEventListener('click', () => {
    range = btn.dataset.range;
    root.querySelectorAll('[data-range]').forEach(b => b.classList.toggle('active', b === btn));
    load(root);
  }));
  load(root);
}
