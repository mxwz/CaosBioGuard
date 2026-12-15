(function () {
    'use strict';

    const $ = (id) => document.getElementById(id);
    const fmt = (value) => new Intl.NumberFormat('zh-CN').format(Number(value || 0));
    const esc = (value) => String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
    const sourceLabel = (value) => ({assistant: '对话助手', agent: '子 Agent', chat: '其他对话'}[value] || value || '—');
    const sourceBadge = (value) => `<span class="st-badge ${value === 'agent' ? 'agent' : 'assistant'}">${esc(sourceLabel(value))}</span>`;

    async function load() {
        const params = new URLSearchParams({days: $('usageDays').value});
        const source = $('usageSource').value.trim();
        const model = $('usageModel').value.trim();
        if (source) params.set('source', source);
        if (model) params.set('model', model);
        try {
            const response = await fetch(`/api/stats/usage?${params}`, {headers: {'Accept': 'application/json'}});
            const data = await response.json();
            if (!response.ok || data.status !== 'ok') throw new Error(data.error || '加载失败');
            render(data);
        } catch (error) {
            $('usageBars').innerHTML = `<div class="st-empty">${esc(error.message)}</div>`;
        }
    }

    function render(data) {
        const totals = data.totals || {};
        $('uTotal').textContent = fmt(totals.total);
        $('uCalls').textContent = `${fmt(totals.calls)} 次调用`;
        $('uPrompt').textContent = fmt(totals.prompt);
        $('uCompletion').textContent = fmt(totals.completion);
        $('uCached').textContent = fmt(totals.cached);

        const days = data.by_day || [];
        const max = Math.max(1, ...days.map((item) => Number(item.total || 0)));
        $('usageBars').innerHTML = days.length ? days.map((item) => {
            const height = Math.max(2, Math.round(Number(item.total || 0) / max * 100));
            const label = String(item.day || '').slice(5);
            return `<div class="st-bar" title="${esc(item.day)}：${fmt(item.total)} tokens / ${fmt(item.calls)} 次">
                <i style="height:${height}%"></i><span>${esc(label)}</span></div>`;
        }).join('') : '<div class="st-empty">暂无用量记录</div>';

        const providers = data.by_provider || [];
        const pMax = Math.max(1, ...providers.map((item) => Number(item.total || 0)));
        $('usageProviders').innerHTML = providers.length ? providers.map((item) => `
            <div>
                <div class="st-list-row"><span class="n">${esc(item.provider)}</span><span class="b">${fmt(item.total)}</span></div>
                <div class="st-meter"><i style="width:${Math.round(Number(item.total || 0) / pMax * 100)}%"></i></div>
            </div>`).join('') : '<div class="st-empty">暂无提供商数据</div>';

        const models = data.by_model || [];
        $('usageModelCount').textContent = `${models.length} 个模型`;
        $('usageModelRows').innerHTML = models.length ? models.map((item) => {
            const share = totals.total ? Math.round(Number(item.total || 0) / totals.total * 1000) / 10 : 0;
            return `<tr><td>${esc(item.model)}</td><td>${sourceBadge(item.source)}</td>
                <td class="num">${fmt(item.calls)}</td><td class="num">${fmt(item.total)}</td>
                <td class="num">${share}%</td></tr>`;
        }).join('') : '<tr><td colspan="5" class="st-empty">暂无模型用量</td></tr>';

        const recent = data.recent || [];
        $('usageRecentRows').innerHTML = recent.length ? recent.map((item) => `
            <tr><td class="mono">${esc(item.created_at)}</td><td>${sourceBadge(item.source)}</td>
            <td>${esc(item.provider || '—')}</td><td>${esc(item.model || '—')}</td>
            <td class="num">${fmt(item.prompt)}</td><td class="num">${fmt(item.completion)}</td>
            <td class="num">${fmt(item.total)}</td></tr>`).join('') : '<tr><td colspan="7" class="st-empty">暂无调用记录</td></tr>';
    }

    $('usageRefresh').addEventListener('click', load);
    ['usageDays', 'usageSource'].forEach((id) => $(id).addEventListener('change', load));
    $('usageModel').addEventListener('keydown', (event) => { if (event.key === 'Enter') load(); });
    load();
})();