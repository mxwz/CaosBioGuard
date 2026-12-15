(function () {
    'use strict';

    const $ = (id) => document.getElementById(id);
    const fmt = (value) => new Intl.NumberFormat('zh-CN').format(Number(value || 0));
    const esc = (value) => String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
    const statusMap = {
        ok: ['ok', '成功'], error: ['err', '失败'], pending_confirmation: ['warn', '待确认'],
        running: ['run', '运行中'], rejected: ['warn', '已拒绝'],
    };
    const sourceLabel = (value) => ({tool: '工具', agent: '子 Agent', assistant: '对话', chat: '对话'}[value] || value || '—');
    const statusBadge = (value) => {
        const [cls, label] = statusMap[value] || ['', value || '未知'];
        return `<span class="st-badge ${cls}">${esc(label)}</span>`;
    };
    const duration = (ms) => {
        const value = Number(ms || 0);
        if (!value) return '—';
        return value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${value} ms`;
    };
    let detailModal = null;

    async function load() {
        const params = new URLSearchParams({days: $('toolDays').value, limit: '300'});
        const status = $('toolStatus').value.trim();
        const tool = $('toolName').value.trim();
        if (status) params.set('status', status);
        if (tool) params.set('tool', tool);
        try {
            const response = await fetch(`/api/stats/tools?${params}`, {headers: {'Accept': 'application/json'}});
            const data = await response.json();
            if (!response.ok || data.status !== 'ok') throw new Error(data.error || '加载失败');
            render(data);
        } catch (error) {
            $('toolCallRows').innerHTML = `<tr><td colspan="7" class="st-empty">${esc(error.message)}</td></tr>`;
        }
    }

    function render(data) {
        const summary = data.summary || {};
        $('tCalls').textContent = fmt(summary.calls);
        $('tRate').textContent = `${summary.success_rate || 0}% 成功率`;
        $('tOk').textContent = fmt(summary.ok);
        $('tErr').textContent = fmt(summary.errors);
        $('tPending').textContent = `${fmt(summary.pending)} 次待确认`;
        $('tBeat').textContent = fmt(summary.heartbeats);
        $('tAvg').textContent = `平均耗时 ${duration(summary.avg_ms)} · 最长 ${duration(summary.max_ms)}`;

        const tools = data.by_tool || [];
        $('toolSummaryRows').innerHTML = tools.length ? tools.map((item) => `
            <tr><td>${esc(item.tool)}</td><td class="num">${fmt(item.calls)}</td>
            <td class="num">${fmt(item.ok)}</td><td class="num">${duration(item.avg_ms)}</td></tr>`).join('')
            : '<tr><td colspan="4" class="st-empty">暂无工具调用</td></tr>';

        const calls = data.calls || [];
        $('toolCallRows').innerHTML = calls.length ? calls.map((item) => `
            <tr class="st-click" data-call-id="${esc(item.id)}" title="查看详情">
                <td class="mono">${esc(item.created_at)}</td>
                <td><strong>${esc(item.label || item.tool)}</strong><div class="mono">${esc(item.tool)}</div></td>
                <td>${esc(sourceLabel(item.source))}</td>
                <td>${statusBadge(item.status)}</td>
                <td class="num">${duration(item.duration_ms)}</td>
                <td class="num" title="最后业务进度：${esc(item.last_progress_at || '尚未上报')}">${fmt(item.heartbeat_count)}</td>
                <td class="mono">${esc(item.agent_id || item.conversation_id || '—')}</td>
            </tr>`).join('') : '<tr><td colspan="7" class="st-empty">暂无调用记录</td></tr>';
    }

    async function openDetail(callId) {
        $('toolDetailTitle').textContent = '工具调用详情';
        $('toolDetailSub').textContent = callId;
        $('toolDetailBody').innerHTML = '<div class="st-empty">加载中…</div>';
        detailModal = detailModal || new bootstrap.Modal($('toolDetailModal'));
        detailModal.show();
        try {
            const response = await fetch(`/api/stats/tools/${encodeURIComponent(callId)}`, {headers: {'Accept': 'application/json'}});
            const data = await response.json();
            if (!response.ok || data.status !== 'ok') throw new Error(data.error || '加载失败');
            renderDetail(data.call);
        } catch (error) {
            $('toolDetailBody').innerHTML = `<div class="st-empty">${esc(error.message)}</div>`;
        }
    }

    function renderDetail(call) {
        $('toolDetailTitle').textContent = call.label || call.tool;
        $('toolDetailSub').textContent = `${call.tool} · ${call.created_at}`;
        const events = call.events || [];
        $('toolDetailBody').innerHTML = `
            <dl class="st-detail">
                <dt>状态</dt><dd>${statusBadge(call.status)}</dd>
                <dt>来源</dt><dd>${esc(sourceLabel(call.source))}</dd>
                <dt>耗时</dt><dd>${duration(call.duration_ms)}</dd>
                <dt>进程心跳</dt><dd>${fmt(call.heartbeat_count)} 次</dd>
                <dt>最后业务进度</dt><dd>${esc(call.last_progress_at || '尚未上报')}</dd>
                <dt>Agent</dt><dd>${esc(call.agent_id || '—')}</dd>
                <dt>对话</dt><dd>${esc(call.conversation_id || '—')}</dd>
                <dt>运行记录</dt><dd>${esc(call.run_id || '—')}</dd>
                <dt>开始</dt><dd>${esc(call.created_at)}</dd>
                <dt>结束</dt><dd>${esc(call.finished_at || '—')}</dd>
            </dl>
            ${call.error ? `<h6 class="mt-3">错误</h6><pre class="st-pre">${esc(call.error)}</pre>` : ''}
            <h6 class="mt-3">参数预览</h6><pre class="st-pre">${esc(call.args_preview || '（无）')}</pre>
            <h6 class="mt-3">结果预览</h6><pre class="st-pre">${esc(call.result_preview || '（无）')}</pre>
            <h6 class="mt-3">心跳与事件</h6>
            ${events.length ? `<div class="st-timeline">${events.map((item) => `
                <div class="st-event ${esc(item.level || 'info')}">${esc(item.message)}
                <span class="t">${esc(item.created_at)}${item.progress ? ` · ${item.progress}%` : ''}</span></div>`).join('')}</div>`
                : '<div class="st-empty">没有事件记录</div>'}`;
    }

    $('toolRefresh').addEventListener('click', load);
    ['toolDays', 'toolStatus'].forEach((id) => $(id).addEventListener('change', load));
    $('toolName').addEventListener('keydown', (event) => { if (event.key === 'Enter') load(); });
    $('toolCallRows').addEventListener('click', (event) => {
        const row = event.target.closest('[data-call-id]');
        if (row) openDetail(row.dataset.callId);
    });
    load();
})();