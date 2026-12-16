/* Caos BioGuard · Agent 中心前端 */
(function () {
    'use strict';

    const snapshot = window.__AGENT_SNAPSHOT__ || {};
    let agents = snapshot.agents || [];
    let catalog = snapshot.catalog || [];
    let providers = snapshot.providers || [];
    let runs = snapshot.runs || [];
    let runtime = snapshot.runtime || {};
    let editingId = '';
    let pendingRun = null;
    let activeRun = null;
    let resultModalShown = false;

    const STATUS_LABEL = {
        ok: '成功', error: '失败', running: '运行中',
        pending_confirmation: '待确认', exists: '已存在',
        cancelled: '已中断',
    };
    const ICONS = {
        orchestrator: 'fa-sitemap',
        inspection_agent: 'fa-clipboard-check',
        log_agent: 'fa-terminal',
        query_agent: 'fa-magnifying-glass-chart',
        device_agent: 'fa-desktop',
        face_library_agent: 'fa-users-viewfinder',
        config_agent: 'fa-sliders',
        system_agent: 'fa-heart-pulse',
        skill_agent: 'fa-wand-magic-sparkles',
    };

    const $ = (selector, root) => (root || document).querySelector(selector);
    const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));

    function esc(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function shortTime(value) {
        if (!value) return '—';
        const text = String(value);
        return text.length >= 16 ? text.slice(5, 16) : text;
    }

    function durationText(ms) {
        const value = Number(ms || 0);
        if (!value) return '—';
        return value >= 1000 ? (value / 1000).toFixed(1) + 's' : value + 'ms';
    }

    function agentById(id) {
        return agents.find((item) => item.id === id) || null;
    }

    function runtimeSpec(key, fallback) {
        return runtime[key] || fallback || {default: 0, min: 0, max: 0, label: key, unit: ''};
    }

    function providerName(id) {
        if (!id) return '默认提供商';
        const item = providers.find((p) => p.id === id);
        return item ? item.name + ' · ' + item.model : '已删除的提供商';
    }

    function statusClass(status) {
        if (status === 'ok' || status === 'exists') return 'ok';
        if (status === 'pending_confirmation') return 'pending_confirmation';
        if (status === 'running') return 'running';
        if (status === 'cancelled') return 'cancelled';
        return 'error';
    }

    function runBadge(status) {
        return '<span class="run-status ' + statusClass(status) + '">'
            + esc(STATUS_LABEL[status] || status || '未知') + '</span>';
    }

    async function api(url, options) {
        const config = Object.assign({headers: {'Content-Type': 'application/json'}}, options || {});
        if (config.body && typeof config.body !== 'string') {
            config.body = JSON.stringify(config.body);
        }
        const response = await fetch(url, config);
        let data = {};
        try {
            data = await response.json();
        } catch (err) {
            data = {status: 'error', error: '服务返回了无法解析的内容（HTTP ' + response.status + '）'};
        }
        if (!response.ok && data.status !== 'exists') {
            throw new Error(data.error || ('请求失败：HTTP ' + response.status));
        }
        return data;
    }

    // ------------------------------------------------------------------
    // 渲染
    // ------------------------------------------------------------------
    function renderStats() {
        const counts = snapshot.counts || {
            total: agents.length,
            enabled: agents.filter((item) => item.enabled).length,
            runs_today: 0, errors_today: 0,
        };
        const capabilityCount = catalog.length;
        $('#agentStats').innerHTML = [
            ['Agent 总数', counts.total || 0, '主 Agent 1 个 + 子 Agent'],
            ['已启用', counts.enabled || 0, '参与派单与定时执行'],
            ['今日运行', counts.runs_today || 0, '手动 / 定时 / 对话派单'],
            ['今日失败', counts.errors_today || 0, '运行历史可查原因'],
        ].map((item) => (
            '<div class="agent-stat"><span>' + esc(item[0]) + '</span><strong>'
            + esc(item[1]) + '</strong><small>' + esc(item[2]) + '</small></div>'
        )).join('') + '<div class="d-none">' + capabilityCount + '</div>';
    }

    function capabilityTags(item) {
        const caps = item.capabilities || [];
        const tags = caps.slice(0, 4).map((name) => '<span class="agent-tag">' + esc(name) + '</span>');
        if (caps.length > 4) {
            tags.push('<span class="agent-tag">+' + (caps.length - 4) + '</span>');
        }
        const loopOn = ((item.settings || {}).loop || {}).enabled !== false;
        const fixed = item.id === 'inspection_agent' || item.id === 'log_agent'
            || item.role === 'orchestrator';
        if (loopOn && !fixed) {
            tags.unshift('<span class="agent-tag role">多轮</span>');
        }
        if (!tags.length) {
            tags.push('<span class="agent-tag">全部能力</span>');
        }
        return tags.join('');
    }

    function lastRunHtml(item) {
        const run = item.last_run;
        if (!run) return '<span class="last-run">暂无运行</span>';
        const cls = run.status === 'ok' ? 'ok' : (run.status === 'error' ? 'error' : 'warn');
        return '<span class="last-run ' + cls + '" title="' + esc(run.summary || run.error || '') + '">'
            + esc(shortTime(run.created_at)) + ' · ' + esc(STATUS_LABEL[run.status] || run.status) + '</span>';
    }

    function cardHtml(item, isMain) {
        const roleLabel = item.role === 'orchestrator' ? '主 Agent' : '子 Agent';
        const schedule = item.schedule_text || (item.schedule && item.schedule.enabled ? '已配置' : '未启用');
        const nextRun = item.next_run || '—';
        return ''
            + '<article class="agent-card ' + (item.enabled ? '' : 'is-disabled') + '" data-agent="' + esc(item.id) + '">'
            + '  <div class="agent-card-head">'
            + '    <div class="agent-avatar ' + (isMain ? '' : 'role-system') + '">'
            + '      <i class="fas ' + (ICONS[item.id] || 'fa-microchip') + '"></i></div>'
            + '    <div class="agent-title"><strong>' + esc(item.display_name)
            + (item.builtin ? ' <span class="agent-tag">内置</span>' : ' <span class="agent-tag">自定义</span>')
            + '</strong><small>' + esc(roleLabel) + ' · ' + esc(item.id) + '</small></div>'
            + '    <span class="agent-status ' + (item.enabled ? '' : 'off') + '"><span class="dot"></span>'
            + (item.enabled ? '启用' : '停用') + '</span>'
            + '  </div>'
            + '  <p class="agent-desc">' + esc(item.description || '暂无描述') + '</p>'
            + '  <div class="agent-tags"><span class="agent-tag role">' + esc(roleLabel) + '</span>'
            + capabilityTags(item) + '</div>'
            + '  <div class="agent-meta">'
            + '    <div>定时<b>' + esc(schedule) + '</b></div>'
            + '    <div>下次执行<b>' + esc(nextRun) + '</b></div>'
            + '    <div>模型<b>' + esc(item.model_provider_id ? providerName(item.model_provider_id) : '默认 / 规则') + '</b></div>'
            + '    <div>上次运行<b>' + lastRunHtml(item) + '</b></div>'
            + '  </div>'
            + '  <div class="agent-actions">'
            + '    <button type="button" class="btn btn-primary" data-act="run"><i class="fas fa-play"></i> 运行</button>'
            + '    <button type="button" class="btn btn-ghost" data-act="edit"><i class="fas fa-sliders"></i> 配置</button>'
            + '    <span class="spacer"></span>'
            + '    <button type="button" class="btn btn-ghost" data-act="toggle">' + (item.enabled ? '停用' : '启用') + '</button>'
            + (!item.builtin ? '    <button type="button" class="btn btn-ghost text-danger" data-act="delete"><i class="fas fa-trash"></i></button>' : '')
            + '  </div>'
            + '</article>';
    }

    function renderAgents() {
        const main = agents.find((item) => item.role === 'orchestrator');
        const subs = agents.filter((item) => item.role !== 'orchestrator');
        $('#mainAgent').innerHTML = main ? cardHtml(main, true) : '';
        $('#agentGrid').innerHTML = subs.length
            ? subs.map((item) => cardHtml(item, false)).join('')
            : '<div class="text-muted p-3">还没有子 Agent，点右上角新建。</div>';
        $('#subAgentCount').textContent = subs.length + ' 个子 Agent，各司其职，可单独启停与配置';

        const dispatch = $('#dispatchAgent');
        const current = dispatch.value;
        dispatch.innerHTML = '<option value="">自动选择</option>' + subs
            .filter((item) => item.enabled)
            .map((item) => '<option value="' + esc(item.id) + '">' + esc(item.display_name) + '</option>')
            .join('');
        dispatch.value = current;

        const filter = $('#runFilter');
        const selected = filter.value;
        filter.innerHTML = '<option value="">全部 Agent</option>' + agents
            .map((item) => '<option value="' + esc(item.id) + '">' + esc(item.display_name) + '</option>')
            .join('');
        filter.value = selected;
    }

    function renderRuns() {
        const tbody = $('#runRows');
        if (!runs.length) {
            tbody.innerHTML = '<tr><td colspan="7" class="text-muted text-center py-4">暂无运行记录</td></tr>';
            return;
        }
        tbody.innerHTML = runs.map((run) => (
            '<tr>'
            + '<td class="text-nowrap">' + esc(shortTime(run.created_at)) + '</td>'
            + '<td class="text-nowrap">' + esc(run.agent_name || run.agent_id) + '</td>'
            + '<td class="text-nowrap"><span class="agent-tag">' + esc(run.trigger || 'manual') + '</span></td>'
            + '<td>' + runBadge(run.status) + '</td>'
            + '<td class="summary" title="' + esc(run.summary || run.error || '') + '">'
            + esc(run.summary || run.error || '—') + '</td>'
            + '<td class="text-nowrap">' + esc(durationText(run.duration_ms)) + '</td>'
            + '<td class="text-end text-nowrap">'
            + (run.status === 'running'
                ? '<button type="button" class="btn btn-danger btn-sm me-1" data-cancel-run="'
                    + esc(run.id) + '"><i class="fas fa-stop"></i> 停止</button>'
                : '')
            + '<button type="button" class="btn btn-ghost btn-sm" data-run="'
            + esc(run.id) + '">查看</button></td>'
            + '</tr>'
        )).join('');
    }

    function renderAll() {
        renderStats();
        renderAgents();
        renderRuns();
        renderRuntime();
    }

    function applyLoopBounds() {
        const map = {
            editLoopRounds: 'loop_max_rounds',
            editLoopCalls: 'loop_max_tool_calls',
            editLoopTimeout: 'loop_timeout_seconds',
        };
        Object.keys(map).forEach((id) => {
            const input = $('#' + id);
            const spec = runtimeSpec(map[id]);
            if (!input) return;
            input.min = spec.min;
            input.max = spec.max;
            input.title = '可填 ' + spec.min + '–' + spec.max + spec.unit;
        });
        // 硬约束：单次超时必须大于工具等待上限，避免 wait_for 正常等待被当成超时。
        const timeoutInput = $('#editLoopTimeout');
        const waitSpec = runtimeSpec('tool_wait_max_seconds', {default: 60});
        if (timeoutInput) {
            const minTimeout = Number(waitSpec.default || 60) + 1;
            timeoutInput.min = Math.max(Number(timeoutInput.min || 0), minTimeout);
            timeoutInput.max = Math.max(Number(timeoutInput.max || 0), timeoutInput.min);
            if (Number(timeoutInput.value || 0) < timeoutInput.min) {
                timeoutInput.value = timeoutInput.min;
            }
            timeoutInput.title = '必须大于单次工具等待上限（当前 ' + waitSpec.default
                + ' 秒），可填 ' + timeoutInput.min + '–' + timeoutInput.max + ' 秒';
        }
    }

    function renderRuntime() {
        const keys = Object.keys(runtime);
        const body = $('#runtimeRows');
        if (!body) return;
        if (!keys.length) {
            body.innerHTML = '<tr><td colspan="4" class="text-muted text-center py-4">'
                + '运行参数尚未加载，请刷新页面</td></tr>';
            return;
        }
        body.innerHTML = keys.map((key) => {
            const spec = runtime[key];
            const cell = (field) => '<td><input type="number" step="1" class="form-control form-control-sm"'
                + ' data-key="' + esc(key) + '" data-field="' + field + '"'
                + ' value="' + esc(spec[field]) + '"></td>';
            return '<tr data-key="' + esc(key) + '">'
                + '<td>' + esc(spec.label) + (spec.unit ? ' <small class="text-muted">（' + esc(spec.unit) + '）</small>' : '') + '</td>'
                + cell('default') + cell('min') + cell('max') + '</tr>';
        }).join('');
        applyLoopBounds();
    }

    async function saveRuntime() {
        const payload = {};
        $$('#runtimeRows tr[data-key]').forEach((row) => {
            const key = row.dataset.key;
            const value = {};
            $$('input[data-field]', row).forEach((input) => {
                value[input.dataset.field] = Number(input.value);
            });
            payload[key] = value;
        });
        const errorEl = $('#runtimeError');
        errorEl.classList.add('d-none');
        try {
            const data = await api('/api/agents/runtime', {
                method: 'PATCH', body: {limits: payload},
            });
            runtime = data.runtime || runtime;
            snapshot.runtime = runtime;
            renderRuntime();
            bootstrap.Modal.getOrCreateInstance($('#runtimeModal')).hide();
        } catch (error) {
            errorEl.textContent = error.message;
            errorEl.classList.remove('d-none');
        }
    }

    // ------------------------------------------------------------------
    // 结果弹窗
    // ------------------------------------------------------------------
    function resultModal() {
        return bootstrap.Modal.getOrCreateInstance($('#agentResultModal'));
    }

    function showResult({title, meta, output, link, approve, isError, stop}) {
        $('#agentResultTitle').textContent = title || '运行结果';
        $('#agentResultMeta').innerHTML = meta || '';
        const pre = $('#agentResultOutput');
        pre.textContent = output || '';
        pre.style.color = isError ? 'var(--danger)' : '';
        const linkEl = $('#agentResultLink');
        if (link) {
            linkEl.href = link.href;
            linkEl.textContent = link.text;
            linkEl.classList.remove('d-none');
        } else {
            linkEl.classList.add('d-none');
        }
        const approveBtn = $('#agentApprove');
        if (approve) {
            approveBtn.classList.remove('d-none');
            approveBtn.onclick = approve;
        } else {
            approveBtn.classList.add('d-none');
            approveBtn.onclick = null;
        }
        const stopBtn = $('#agentStopRun');
        if (stopBtn) {
            if (stop) {
                stopBtn.classList.remove('d-none');
                stopBtn.disabled = false;
                stopBtn.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
                stopBtn.onclick = stop;
            } else {
                stopBtn.classList.add('d-none');
                stopBtn.disabled = false;
                stopBtn.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
                stopBtn.onclick = null;
            }
        }
        resultModal().show();
        resultModalShown = true;
    }

    function showLoading(title) {
        showResult({title: title || '正在运行', meta: '<span class="run-status running">运行中…</span>',
            output: '请稍候，Agent 正在读取数据并生成结果。'});
    }

    function isResultModalOpen() {
        return resultModalShown;
    }

    function setLoadingStop(runId) {
        const stopBtn = $('#agentStopRun');
        if (!stopBtn) return;
        stopBtn.classList.remove('d-none');
        stopBtn.disabled = false;
        stopBtn.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
        stopBtn.onclick = function () { cancelRun(runId, stopBtn); };
    }

    async function cancelRun(runId, button) {
        if (!runId) return;
        if (activeRun && activeRun.runId === runId) activeRun.cancelRequested = true;
        if (button) {
            button.disabled = true;
            button.innerHTML = '<i class="fas fa-spinner fa-spin"></i> 正在停止…';
        }
        try {
            const data = await api('/api/agents/runs/' + encodeURIComponent(runId) + '/cancel',
                {method: 'POST', body: {}});
            if (!data.cancelled && data.run && data.run.status !== 'running') {
                await load();
                if (button) {
                    button.disabled = false;
                    button.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
                }
            }
        } catch (error) {
            if (button) {
                button.disabled = false;
                button.innerHTML = '<i class="fas fa-stop"></i> 停止运行';
            }
            window.alert('停止失败：' + (error.message || String(error)));
        }
    }

    function wait(ms) {
        return new Promise((resolve) => setTimeout(resolve, ms));
    }

    function runResultFromRecord(run) {
        const agent = agentById(run.agent_id) || {id: run.agent_id, display_name: run.agent_name || 'Agent'};
        const input = run.input || {};
        let output = run.output || '';
        if (!output && run.error) output = run.error;
        if (!output && run.summary) output = run.summary;
        return {
            status: run.status || 'error',
            run_id: run.id,
            agent: agent,
            output: output,
            error: run.error || '',
            summary: run.summary || '',
            confirm_hint: input._confirm_hint || '',
            pending: input._pending || null,
            duration_ms: run.duration_ms || 0,
        };
    }

    async function pollRun(runId, agentId) {
        const startedAt = Date.now();
        while (true) {
            await wait(650);
            let data;
            try {
                data = await api('/api/agents/runs/' + encodeURIComponent(runId));
            } catch (error) {
                return {
                    status: 'error', error: error.message || String(error),
                    run_id: runId, agent: agentById(agentId) || {},
                };
            }
            const run = data.run || {};
            if (run.status !== 'running') return runResultFromRecord(run);
            if (isResultModalOpen() && activeRun && activeRun.runId === runId && !activeRun.cancelRequested) {
                const meta = $('#agentResultMeta');
                if (meta) {
                    meta.innerHTML = '<span class="run-status running">运行中…</span>'
                        + '<span>run ' + esc(runId) + '</span>'
                        + '<span>已运行 ' + esc(durationText(Date.now() - startedAt)) + '</span>';
                }
            }
            if (Date.now() - startedAt > 30 * 60 * 1000) {
                return {
                    status: 'error',
                    error: '等待超时：Agent 仍在后台运行，可到运行记录中查看或停止',
                    run_id: runId, agent: agentById(agentId) || {},
                };
            }
        }
    }

    function resultMeta(result) {
        const agent = result.agent || {};
        const parts = [
            '<span class="agent-tag role">' + esc(agent.display_name || 'Agent') + '</span>',
            runBadge(result.status || 'ok'),
            result.run_id ? '<span>run ' + esc(result.run_id) + '</span>' : '',
            result.duration_ms ? '<span>' + esc(durationText(result.duration_ms)) + '</span>' : '',
            result.summary ? '<span>' + esc(result.summary) + '</span>' : '',
        ];
        return parts.filter(Boolean).join('');
    }

    async function handleRunResult(agentId, result, opts, payload) {
        if (result.status === 'exists' && !opts.force) {
            const ok = window.confirm((result.summary || '今天已有结果') + '\n\n仍要重新生成一份吗？');
            if (!ok) {
                resultModal().hide();
                return result;
            }
            return runAgent(agentId, payload, Object.assign({}, opts, {force: true}));
        }
        const agent = agentById(agentId) || result.agent || {};
        let output = result.output || '';
        if (!output && result.data) output = JSON.stringify(result.data, null, 2);
        if (!output && result.report) output = JSON.stringify(result.report, null, 2);
        if (!output && result.error) output = result.error;
        let link = null;
        if (agentId === 'inspection_agent' || (result.agent && result.agent.id === 'inspection_agent')) {
            link = {href: '/agent_reports', text: '查看巡检日报'};
        } else if (agentId === 'log_agent') {
            link = {href: '/run_logs', text: '打开运行日志'};
        } else if (agentId === 'device_agent') {
            link = {href: '/device_management', text: '打开设备管理'};
        }
        let approve = null;
        if (result.status === 'pending_confirmation') {
            const pending = result.pending || {};
            pendingRun = {
                id: agentId,
                body: Object.assign({}, payload, {
                    confirmed: true,
                    intent: pending.intent || (payload && payload.intent) || '',
                    arguments: pending.arguments || (payload && payload.arguments) || {},
                }),
            };
            approve = async function () {
                const current = pendingRun;
                if (!current) return;
                resultModal().hide();
                await runAgent(current.id, current.body, {force: true});
            };
        } else {
            pendingRun = null;
        }
        showResult({
            title: (result.agent && result.agent.display_name) || agent.display_name || '运行结果',
            meta: resultMeta(result),
            output: output || '（没有返回内容）',
            link, approve,
            isError: result.status === 'error',
        });
        await load();
        return result;
    }

    async function runAgent(agentId, payload, options) {
        const opts = options || {};
        const body = Object.assign({}, payload || {});
        if (opts.force) body.force = true;
        if (!opts.silent) showLoading('正在运行 ' + ((agentById(agentId) || {}).display_name || 'Agent'));
        let start;
        try {
            start = await api('/api/agents/' + encodeURIComponent(agentId) + '/run',
                {method: 'POST', body: Object.assign({}, body, {async_mode: true})});
        } catch (error) {
            showResult({title: '运行失败', meta: '<span class="run-status error">失败</span>',
                output: error.message || String(error), isError: true});
            return null;
        }
        if (start.status !== 'running' || !start.run_id) {
            return handleRunResult(agentId, start, opts, body);
        }
        const runId = start.run_id;
        activeRun = {runId: runId, agentId: agentId, cancelRequested: false};
        if (resultModalShown) {
            setLoadingStop(runId);
            const meta = $('#agentResultMeta');
            if (meta) {
                meta.innerHTML = '<span class="run-status running">运行中…</span>'
                    + '<span>run ' + esc(runId) + '</span>';
            }
            const pre = $('#agentResultOutput');
            if (pre) pre.textContent = '请稍候，Agent 正在读取数据并生成结果。可点击左下角“停止运行”中断。';
        }
        const result = await pollRun(runId, agentId);
        activeRun = null;
        if (isResultModalOpen() || result.status === 'error') {
            return handleRunResult(agentId, result, opts, body);
        }
        await load();
        return result;
    }

    // ------------------------------------------------------------------
    // 配置弹窗
    // ------------------------------------------------------------------
    function agentModal() {
        return bootstrap.Modal.getOrCreateInstance($('#agentModal'));
    }

    function fillModelSelect(selected) {
        const select = $('#editModel');
        const options = ['<option value="">默认提供商（跟随模型服务）</option>'];
        providers.forEach((item) => {
            options.push('<option value="' + esc(item.id) + '">' + esc(item.name)
                + ' · ' + esc(item.model) + (item.is_default ? '（默认）' : '') + '</option>');
        });
        select.innerHTML = options.join('');
        select.value = selected || '';
        if (!providers.length) {
            select.innerHTML = '<option value="">尚未配置模型提供商</option>';
        }
    }

    function renderCapabilityPicker(selected) {
        const chosen = new Set(selected || []);
        const groups = {tool: '系统工具', skill: '组合技能', plugin: '插件'};
        const byKind = {};
        catalog.forEach((item) => {
            const kind = item.kind || 'tool';
            (byKind[kind] = byKind[kind] || []).push(item);
        });
        const html = Object.keys(groups).map((kind) => {
            const items = byKind[kind] || [];
            if (!items.length) return '';
            return '<div class="capability-group"><div class="capability-group-title">' + groups[kind]
                + ' · ' + items.length + '</div>' + items.map((item) => (
                    '<label class="capability-item"><input type="checkbox" value="' + esc(item.name) + '"'
                    + (chosen.has(item.name) ? ' checked' : '') + '>'
                    + '<span>' + esc(item.name)
                    + (item.requires_confirmation ? ' <span class="agent-tag">写</span>' : '')
                    + (item.description ? '<small>' + esc(String(item.description).slice(0, 90)) + '</small>' : '')
                    + '</span></label>'
                )).join('') + '</div>';
        }).join('');
        $('#capabilityPicker').innerHTML = html || '<div class="text-muted">能力目录为空</div>';
        updateCapabilityCount();
    }

    function selectedCapabilities() {
        return $$('#capabilityPicker input[type=checkbox]:checked').map((input) => input.value);
    }

    function updateCapabilityCount() {
        const count = selectedCapabilities().length;
        $('#capabilityCount').textContent = count ? ('已选 ' + count + ' 项') : '未选（等同于不限制）';
    }

    function openEdit(agentId) {
        const item = agentById(agentId);
        if (!item) return;
        editingId = item.id;
        $('#agentModalTitle').textContent = '配置 · ' + item.display_name;
        $('#editAgentId').value = item.id;
        $('#editName').value = item.display_name || '';
        $('#editDescription').value = item.description || '';
        $('#editPersona').value = item.persona || '';
        $('#editEnabled').checked = !!item.enabled;
        $('#editScheduleEnabled').checked = !!(item.schedule && item.schedule.enabled);
        $('#editScheduleTime').value = (item.schedule && item.schedule.time) || '08:30';
        const settings = item.settings || {};
        const loop = settings.loop || {};
        const roundSpec = runtimeSpec('loop_max_rounds', {default: 4, min: 1, max: 12});
        const callSpec = runtimeSpec('loop_max_tool_calls', {default: 12, min: 1, max: 60});
        const timeoutSpec = runtimeSpec('loop_timeout_seconds', {default: 90, min: 10, max: 600});
        $('#editPushMode').value = settings.push_mode || 'abnormal';
        $('#editUseLlm').checked = settings.use_llm !== false;
        $('#editLoopEnabled').checked = loop.enabled !== false;
        $('#editLoopRounds').value = loop.max_rounds || roundSpec.default;
        $('#editLoopCalls').value = loop.max_tool_calls || callSpec.default;
        $('#editLoopTimeout').value = loop.timeout_seconds || timeoutSpec.default;
        applyLoopBounds();
        fillModelSelect(item.model_provider_id || '');
        renderCapabilityPicker(item.capabilities || []);
        const showInspection = item.id === 'inspection_agent';
        const showLog = item.id === 'log_agent';
        const showLlm = showInspection || showLog;
        $('#inspectionSettings').classList.toggle('d-none', !showLlm);
        $('#pushModeWrap').classList.toggle('d-none', !showInspection);
        $('#logSettings').classList.toggle('d-none', !showLog);
        $('#loopSettings').classList.toggle('d-none', showLlm || item.id === 'orchestrator');
        $('#editLogHours').value = settings.hours || 24;
        $('#editLogLimit').value = settings.limit || 500;
        $('#agentDelete').classList.toggle('d-none', !!item.builtin);
        $('#agentFormError').classList.add('d-none');
        agentModal().show();
    }

    function openCreate() {
        editingId = '';
        $('#agentModalTitle').textContent = '新建 Agent';
        $('#editAgentId').value = '';
        $('#editName').value = '';
        $('#editDescription').value = '';
        $('#editPersona').value = '';
        $('#editEnabled').checked = true;
        $('#editScheduleEnabled').checked = false;
        $('#editScheduleTime').value = '08:30';
        $('#editPushMode').value = 'abnormal';
        $('#editUseLlm').checked = false;
        $('#editLoopEnabled').checked = true;
        $('#editLoopRounds').value = runtimeSpec('loop_max_rounds', {default: 4}).default;
        $('#editLoopCalls').value = runtimeSpec('loop_max_tool_calls', {default: 12}).default;
        $('#editLoopTimeout').value = runtimeSpec('loop_timeout_seconds', {default: 90}).default;
        applyLoopBounds();
        $('#editLogHours').value = 24;
        $('#editLogLimit').value = 500;
        fillModelSelect('');
        renderCapabilityPicker([]);
        $('#inspectionSettings').classList.add('d-none');
        $('#logSettings').classList.add('d-none');
        $('#loopSettings').classList.remove('d-none');
        $('#agentDelete').classList.add('d-none');
        $('#agentFormError').classList.add('d-none');
        agentModal().show();
    }

    function formSettings(item) {
        const settings = Object.assign({}, (item && item.settings) || {});
        const showLlm = editingId === 'inspection_agent' || editingId === 'log_agent';
        if (showLlm) {
            settings.use_llm = $('#editUseLlm').checked;
        }
        if (editingId === 'inspection_agent') {
            settings.push_mode = $('#editPushMode').value;
        }
        if (editingId === 'log_agent') {
            const hours = Number($('#editLogHours').value || 24);
            const limit = Number($('#editLogLimit').value || 500);
            settings.hours = Math.max(1, Math.min(720, hours || 24));
            settings.limit = Math.max(50, Math.min(2000, limit || 500));
        }
        const isFixed = editingId === 'inspection_agent' || editingId === 'log_agent';
        if (!isFixed && editingId !== 'orchestrator') {
            const roundSpec = runtimeSpec('loop_max_rounds', {default: 4, min: 1, max: 12});
            const callSpec = runtimeSpec('loop_max_tool_calls', {default: 12, min: 1, max: 60});
            const timeoutSpec = runtimeSpec('loop_timeout_seconds', {default: 90, min: 10, max: 600});
            const rounds = Number($('#editLoopRounds').value || roundSpec.default);
            const calls = Number($('#editLoopCalls').value || callSpec.default);
            const timeout = Number($('#editLoopTimeout').value || timeoutSpec.default);
            settings.loop = {
                enabled: $('#editLoopEnabled').checked,
                max_rounds: Math.max(roundSpec.min, Math.min(roundSpec.max, rounds || roundSpec.default)),
                max_tool_calls: Math.max(callSpec.min, Math.min(callSpec.max, calls || callSpec.default)),
                timeout_seconds: Math.max(timeoutSpec.min, Math.min(timeoutSpec.max, timeout || timeoutSpec.default)),
            };
        }
        return settings;
    }

    async function saveAgent() {
        const name = $('#editName').value.trim();
        const errorEl = $('#agentFormError');
        if (!name) {
            errorEl.textContent = '请填写 Agent 名称';
            errorEl.classList.remove('d-none');
            return;
        }
        const capabilities = selectedCapabilities();
        if (!editingId && !capabilities.length) {
            errorEl.textContent = '新建 Agent 至少选择一项能力';
            errorEl.classList.remove('d-none');
            return;
        }
        const existing = editingId ? agentById(editingId) : null;
        const isSpecial = editingId === 'inspection_agent' || editingId === 'log_agent';
        const payload = {
            display_name: name,
            description: $('#editDescription').value.trim(),
            persona: $('#editPersona').value.trim(),
            model_provider_id: $('#editModel').value,
            enabled: $('#editEnabled').checked,
            capabilities: capabilities,
            schedule: {
                enabled: $('#editScheduleEnabled').checked,
                time: $('#editScheduleTime').value || '08:30',
                type: 'daily',
            },
            settings: formSettings(existing),
        };
        if (!isSpecial && editingId !== 'orchestrator') {
            payload.intents = capabilities;
        }
        try {
            if (editingId) {
                await api('/api/agents/' + encodeURIComponent(editingId), {method: 'PATCH', body: payload});
            } else {
                await api('/api/agents', {method: 'POST', body: payload});
            }
            agentModal().hide();
            await load();
        } catch (error) {
            errorEl.textContent = error.message || '保存失败';
            errorEl.classList.remove('d-none');
        }
    }

    async function deleteAgent() {
        if (!editingId) return;
        const item = agentById(editingId) || {};
        if (!window.confirm('删除「' + (item.display_name || editingId) + '」？运行历史会保留，但名册不可恢复。')) return;
        try {
            await api('/api/agents/' + encodeURIComponent(editingId), {method: 'DELETE'});
            agentModal().hide();
            await load();
        } catch (error) {
            const errorEl = $('#agentFormError');
            errorEl.textContent = error.message;
            errorEl.classList.remove('d-none');
        }
    }

    // ------------------------------------------------------------------
    // 运行历史
    // ------------------------------------------------------------------
    async function reloadRuns(agentId) {
        try {
            const data = await api('/api/agents/runs?limit=60&agent_id=' + encodeURIComponent(agentId || ''));
            runs = data.runs || [];
            renderRuns();
        } catch (error) {
            $('#runRows').innerHTML = '<tr><td colspan="7" class="text-danger text-center py-4">'
                + esc(error.message) + '</td></tr>';
        }
    }

    async function viewRun(runId) {
        showLoading('读取运行记录');
        try {
            const data = await api('/api/agents/runs/' + encodeURIComponent(runId));
            const run = data.run || {};
            showResult({
                title: run.agent_name || '运行记录',
                meta: runBadge(run.status) + '<span>' + esc(shortTime(run.created_at))
                    + '</span><span>' + esc(durationText(run.duration_ms)) + '</span>'
                    + '<span>' + esc(run.trigger || '') + '</span>',
                output: run.output || run.error || run.summary || '（无输出）',
                isError: run.status === 'error',
            });
        } catch (error) {
            showResult({title: '读取失败', output: error.message, isError: true});
        }
    }

    // ------------------------------------------------------------------
    // 事件
    // ------------------------------------------------------------------
    function bind() {
        const resultEl = $('#agentResultModal');
        if (resultEl) {
            resultEl.addEventListener('hidden.bs.modal', () => { resultModalShown = false; });
        }
        $('#agentRefresh').addEventListener('click', load);
        $('#runtimeSettings').addEventListener('click', () => {
            $('#runtimeError').classList.add('d-none');
            renderRuntime();
            bootstrap.Modal.getOrCreateInstance($('#runtimeModal')).show();
        });
        $('#runtimeSave').addEventListener('click', saveRuntime);
        $('#agentCreate').addEventListener('click', openCreate);
        $('#agentSave').addEventListener('click', saveAgent);
        $('#agentDelete').addEventListener('click', deleteAgent);
        $('#capabilityPicker').addEventListener('change', updateCapabilityCount);

        $('#agentCenter').addEventListener('click', async (event) => {
            const button = event.target.closest('[data-act]');
            if (!button) return;
            const card = button.closest('[data-agent]');
            if (!card) return;
            const agentId = card.dataset.agent;
            const action = button.dataset.act;
            if (action === 'edit') {
                openEdit(agentId);
                return;
            }
            if (action === 'delete') {
                const item = agentById(agentId) || {};
                editingId = agentId;
                await deleteAgent();
                return;
            }
            if (action === 'toggle') {
                const item = agentById(agentId) || {};
                try {
                    await api('/api/agents/' + encodeURIComponent(agentId) + '/toggle',
                        {method: 'POST', body: {enabled: !item.enabled}});
                    await load();
                } catch (error) {
                    showResult({title: '操作失败', output: error.message, isError: true});
                }
                return;
            }
            if (action === 'run') {
                const item = agentById(agentId) || {};
                const defaults = {
                    inspection_agent: '生成今天的巡检日报',
                    log_agent: '分析最近 24 小时运行日志，指出异常与建议',
                    device_agent: '检查设备在线状态，列出离线设备',
                };
                const goal = window.prompt('要让「' + (item.display_name || agentId) + '」做什么？',
                    defaults[agentId] || item.description || '执行一次检查');
                if (goal === null) return;
                await runAgent(agentId, {goal: goal || defaults[agentId] || ''});
            }
        });

        $('#runRows').addEventListener('click', async (event) => {
            const cancelBtn = event.target.closest('[data-cancel-run]');
            if (cancelBtn) {
                await cancelRun(cancelBtn.dataset.cancelRun, cancelBtn);
                setTimeout(() => reloadRuns($('#runFilter').value), 700);
                return;
            }
            const button = event.target.closest('[data-run]');
            if (button) viewRun(button.dataset.run);
        });

        $('#runFilter').addEventListener('change', (event) => reloadRuns(event.target.value));

        $('#dispatchForm').addEventListener('submit', async (event) => {
            event.preventDefault();
            const goal = $('#dispatchGoal').value.trim();
            if (!goal) {
                $('#dispatchGoal').focus();
                return;
            }
            const agentId = $('#dispatchAgent').value;
            showLoading('主 Agent 正在派单');
            try {
                const result = await api('/api/agents/dispatch', {
                    method: 'POST', body: {
                        goal: goal,
                        agent_id: agentId,
                        parallel: $('#dispatchParallel').checked,
                    },
                });
                let output = result.output || '';
                if (!output && result.data) output = JSON.stringify(result.data, null, 2);
                if (!output && result.error) output = result.error;
                let approve = null;
                if (result.status === 'pending_confirmation' && result.pending_agent) {
                    approve = async function () {
                        resultModal().hide();
                        await runAgent(result.pending_agent, {
                            goal: goal,
                            confirmed: true,
                            intent: (result.pending || {}).intent || '',
                            arguments: (result.pending || {}).arguments || {},
                        });
                    };
                }
                showResult({
                    title: '派单结果',
                    meta: resultMeta(result),
                    output: output || '（没有返回内容）',
                    approve,
                    isError: result.status === 'error',
                });
                await load();
            } catch (error) {
                showResult({title: '派单失败', output: error.message, isError: true});
            }
        });
    }

    // ------------------------------------------------------------------
    // 加载
    // ------------------------------------------------------------------
    async function load() {
        try {
            const data = await api('/api/agents');
            agents = data.agents || [];
            catalog = data.catalog || [];
            providers = data.providers || [];
            runs = data.runs || [];
            runtime = data.runtime || runtime;
            Object.assign(snapshot, data);
            renderAll();
        } catch (error) {
            $('#agentGrid').innerHTML = '<div class="alert alert-danger">加载 Agent 名册失败：'
                + esc(error.message) + '</div>';
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        bind();
        if (!agents.length) {
            load();
        } else {
            renderAll();
        }
    });
})();
