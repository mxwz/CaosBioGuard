import { api } from '../api.js';
import { badge, empty, esc, icon, pageHead } from '../ui.js';

let specs = null;

export async function render() {
  if (!specs) specs = await api('/api/mobile/modalities').catch(() => []);
  return `${pageHead('模态可用性', '当前部署的引擎与采集硬件', `<button class="icon-btn" data-refresh aria-label="刷新">${icon('refresh')}</button>`)}
    <div class="list">${(specs || []).length ? specs.map(spec => `
      <article class="modality-card">
        <div class="modality-icon">${icon('spark', 20)}</div>
        <div class="row-main"><div><strong>${esc(spec.label || spec.name)}</strong>${badge(spec.available ? '可用' : '不可用', spec.available ? 'ok' : 'danger')}</div>
          <span>${esc(spec.detail || spec.hardware || spec.engine || '—')}</span></div>
        <small>${esc(spec.name || '')}</small>
      </article>`).join('') : empty('没有模态信息')}</div>`;
}
