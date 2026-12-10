import { api } from '../api.js';
import { badge, empty, esc, icon, openSheet, pageHead } from '../ui.js';

let cachedRows = [];

function statusBadge(status) {
  const key = String(status || 'normal').toLowerCase();
  if (key === 'critical') return badge('严重', 'danger');
  if (key === 'warning') return badge('预警', 'warn');
  return badge('正常', 'ok');
}

function reportCard(row) {
  return `<button class="report-card" data-report="${esc(row.id)}">
    <div class="report-icon">${icon('shield', 20)}</div>
    <div class="report-main">
      <div><strong>${esc(row.title || '巡检日报')}</strong>${statusBadge(row.status)}</div>
      <span>${esc(row.report_date || row.created_at || '')}</span>
      <small>${esc(String(row.content || '').replace(/\s+/g, ' ').slice(0, 96) || '暂无内容')}</small>
    </div>
    ${icon('chevron', 16)}
  </button>`;
}

export async function render() {
  const data = await api('/api/mobile/admin/agent-reports?limit=50');
  const rows = data?.items || [];
  cachedRows = rows;
  return `${pageHead('巡检日报', 'Agent 自动巡检与异常摘要', `<button class="icon-btn" data-reports-refresh aria-label="刷新">${icon('refresh')}</button>`)}
    <div class="report-list" id="reportList">${rows.length ? rows.map(reportCard).join('') : empty('还没有巡检日报', '等待 Agent 定时任务推送，或先在 Web 后台运行一次巡检')}</div>`;
}

export function bind(root, ctx) {
  root.querySelector('[data-reports-refresh]')?.addEventListener('click', () => ctx.reload());
  root.querySelectorAll('[data-report]').forEach(btn => {
    btn.addEventListener('click', () => {
      const row = cachedRows.find(item => String(item.id) === btn.dataset.report);
      const title = row?.title || '巡检日报';
      const date = row?.report_date || '';
      const content = row?.content || '';
      openSheet({
        title,
        subtitle: `${date} · ${row?.status || 'normal'}`,
        body: `<pre class="report-content">${esc(content)}</pre>`,
        actions: '<button class="btn primary" data-sheet-close>关闭</button>',
      });
    });
  });
}