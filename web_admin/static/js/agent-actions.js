/* Caos BioGuard · 页面内 Agent 快捷动作
   用法：<button data-agent-run="inspection_agent" data-agent-goal="生成今天的巡检日报">…</button>
   可选：data-agent-intent、data-agent-title、data-agent-link、data-agent-arguments（JSON）
*/
(function () {
    'use strict';

    const STATUS_LABEL = {
        ok: '成功', error: '失败', running: '运行中',
        pending_confirmation: '待确认', exists: '已存在',
        cancelled: '已中断',
    };
    let pending = null;
    let activeRunId = null;

    function wait(ms) {
        return new Promise((resolve) => setTimeout(resolve, ms));
    }

    function badgeClass(status) {
        if (status === 'error') return 'danger';
        if (status === 'pending_confirmation') return 'warning text-dark';
        if (status === 'cancelled') return 'secondary';
        if (status === 'running') return 'info';
        return 'success';
    }

    function esc(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function ensureModal() {
        let modal = document.getElementById('caosAgentActionModal');
        if (modal) return modal;
        const wrapper = document.createElement('div');
        wrapper.innerHTML = ''
            + '<div class="modal fade" id="caosAgentActionModal" tabindex="-1" aria-hidden="true">'
            + '  <div class="modal-dialog modal-lg modal-dialog-scrollable">'
            + '    <div class="modal-content">'
            + '      <div class="modal-header">'
            + '        <h5 class="modal-title" id="caosAgentActionTitle">Agent 运行结果</h5>'
            + '        <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="关闭"></button>'
            + '      </div>'
            + '      <div class="modal-body">'
            + '        <div class="mb-2" id="caosAgentActionMeta"></div>'
            + '        <pre id="caosAgentActionOutput" style="margin:0;padding:14px;max-height:60vh;'
            + 'overflow:auto;white-space:pre-wrap;word-break:break-word;font-size:12.5px;'
            + 'line-height:1.65;color:var(--text);background:var(--surface-2);'
            + 'border:1px solid var(--border);border-radius:10px;"></pre>'
            + '      </div>'
            + '      <div class="modal-footer">'
            + '        <button type="button" class="btn btn-danger d-none me-auto" id="caosAgentActionStop">'
            + '<i class="fas fa-stop"></i> 停止运行</button>'
            + '        <a class="btn btn-outline-secondary d-none" id="caosAgentActionLink" href="#">打开页面</a>'
            + '        <button type="button" class="btn btn-warning d-none" id="caosAgentActionApprove">批准执行</button>'
            + '        <button type="button" class="btn btn-primary" data-bs-dismiss="modal">知道了</button>'
            + '      </div>'
            + '    </div>'
            + '  </div>'
            + '</div>';
        modal = wrapper.firstElementChild;
        document.body.appendChild(modal);
        return modal;
    }

    function show({title, meta, output, link, approve, error, stop}) {
        const modalEl = ensureModal();
        document.getElementById('caosAgentActionTitle').textContent = title || 'Agent 运行结果';
        document.getElementById('caosAgentActionMeta').innerHTML = meta || '';
        const pre = document.getElementById('caosAgentActionOutput');
        pre.textContent = output || '（没有返回内容）';
        pre.style.color = error ? 'var(--danger)' : '';
        const linkEl = document.getElementById('caosAgentActionLink');
        if (link && link.href) {
            linkEl.href = link.href;
            linkEl.textContent = link.text || '打开页面';
            linkEl.classList.remove('d-none');
        } else {
            linkEl.classList.add('d-none');
        }
        const approveBtn = document.getElementById('caosAgentActionApprove');
        if (approve) {
            approveBtn.classList.remove('d-none');
            approveBtn.onclick = approve;
        } else {
            approveBtn.classList.add('d-none');
            approveBtn.onclick = null;
        }
        const stopBtn = document.getElementById('caosAgentActionStop');
        if (stopBtn) {
            if (stop) {
                stopBtn.classList.remove('d-none');
                stopBtn.disabled = false;
                stopBtn.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
                stopBtn.onclick = stop;
            } else {
                stopBtn.classList.add('d-none');
                stopBtn.disabled = false;
                stopBtn.onclick = null;
            }
        }
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
    }

    function meta(result) {
        const agent = result.agent || {};
        return '<span class="badge bg-secondary me-1">' + esc(agent.display_name || 'Agent') + '</span>'
            + '<span class="badge bg-' + badgeClass(result.status) + ' me-1">'
            + esc(STATUS_LABEL[result.status] || result.status || '') + '</span>'
            + (result.summary ? '<span class="text-muted small">' + esc(result.summary) + '</span>' : '');
    }

    async function request(agentId, body) {
        const response = await fetch('/api/agents/' + encodeURIComponent(agentId) + '/run', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(Object.assign({}, body || {}, {async_mode: true})),
        });
        let data = {};
        try {
            data = await response.json();
        } catch (err) {
            data = {status: 'error', error: '服务返回了无法解析的内容（HTTP ' + response.status + '）'};
        }
        if (!response.ok) throw new Error(data.error || ('请求失败：HTTP ' + response.status));
        return data;
    }

    async function waitRun(runId, agentId, title) {
        const stopBtn = document.getElementById('caosAgentActionStop');
        const startedAt = Date.now();
        if (stopBtn) {
            stopBtn.classList.remove('d-none');
            stopBtn.disabled = false;
            stopBtn.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
            stopBtn.onclick = async function () {
                stopBtn.disabled = true;
                stopBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> 正在停止…';
                try {
                    await fetch('/api/agents/runs/' + encodeURIComponent(runId) + '/cancel', {
                        method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}',
                    });
                } catch (err) {
                    stopBtn.disabled = false;
                    stopBtn.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
                }
            };
        }
        while (true) {
            await wait(650);
            const response = await fetch('/api/agents/runs/' + encodeURIComponent(runId));
            let data = {};
            try {
                data = await response.json();
            } catch (err) {
                data = {};
            }
            if (!response.ok) throw new Error(data.error || ('查询运行状态失败：HTTP ' + response.status));
            const run = data.run || {};
            if (run.status && run.status !== 'running') {
                const input = run.input || {};
                let output = run.output || '';
                if (!output && run.error) output = run.error;
                if (!output && run.summary) output = run.summary;
                return {
                    status: run.status, run_id: run.id,
                    agent: {id: run.agent_id, display_name: run.agent_name || title || 'Agent'},
                    output: output, error: run.error || '', summary: run.summary || '',
                    confirm_hint: input._confirm_hint || '',
                    pending: input._pending || null,
                    duration_ms: run.duration_ms || 0,
                };
            }
        }
    }

    async function run(agentId, options) {
        const opts = options || {};
        const payload = {
            goal: opts.goal || '',
            intent: opts.intent || '',
            arguments: opts.arguments || {},
        };
        show({title: '正在运行 ' + (opts.title || 'Agent'), meta: '<span class="badge bg-info">运行中…</span>',
            output: '请稍候，Agent 正在读取系统数据。'});
        try {
            let result = await request(agentId, payload);
            if (result.status === 'running' && result.run_id) {
                activeRunId = result.run_id;
                try {
                    result = await waitRun(result.run_id, agentId, opts.title);
                } finally {
                    activeRunId = null;
                }
            }
            if (result.status === 'exists' && !opts.force) {
                if (!window.confirm((result.summary || '今天已有结果') + '\n\n仍要重新生成一份吗？')) {
                    bootstrap.Modal.getInstance(document.getElementById('caosAgentActionModal')).hide();
                    return result;
                }
                result = await request(agentId, Object.assign({}, payload, {force: true}));
            }
            let output = result.output || '';
            if (!output && result.data) output = JSON.stringify(result.data, null, 2);
            if (!output && result.report) output = JSON.stringify(result.report, null, 2);
            if (!output && result.error) output = result.error;

            let link = null;
            if (agentId === 'inspection_agent') link = {href: '/agent_reports', text: '查看巡检日报'};
            if (agentId === 'log_agent') link = {href: '/run_logs', text: '打开运行日志'};
            if (agentId === 'device_agent') link = {href: '/device_management', text: '打开设备管理'};

            let approve = null;
            if (result.status === 'pending_confirmation') {
                const data = result.pending || {};
                pending = {
                    id: agentId,
                    body: Object.assign({}, payload, {
                        confirmed: true,
                        intent: data.intent || payload.intent,
                        arguments: data.arguments || payload.arguments,
                    }),
                };
                approve = async function () {
                    if (!pending) return;
                    const current = pending;
                    bootstrap.Modal.getInstance(document.getElementById('caosAgentActionModal')).hide();
                    await run(current.id, Object.assign({}, opts, {
                        goal: current.body.goal, intent: current.body.intent,
                        arguments: current.body.arguments, force: true,
                    }));
                };
            } else {
                pending = null;
            }
            show({title: (result.agent && result.agent.display_name) || 'Agent 运行结果',
                meta: meta(result), output: output, link: link, approve: approve,
                error: result.status === 'error'});
            return result;
        } catch (error) {
            show({title: 'Agent 运行失败', meta: '<span class="badge bg-danger">失败</span>',
                output: error.message || String(error), error: true});
            return null;
        }
    }

    function parseJson(value) {
        if (!value) return {};
        try {
            return JSON.parse(value);
        } catch (err) {
            return {};
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        document.querySelectorAll('[data-agent-run]').forEach((button) => {
            button.addEventListener('click', (event) => {
                event.preventDefault();
                run(button.dataset.agentRun, {
                    goal: button.dataset.agentGoal || '',
                    intent: button.dataset.agentIntent || '',
                    arguments: parseJson(button.dataset.agentArguments),
                    title: button.dataset.agentTitle || '',
                });
            });
        });
    });

    window.CaosAgent = {run: run};
})();
