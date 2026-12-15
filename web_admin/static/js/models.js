/* 模型服务中心交互：原生 JS，不引入前端框架。 */
(function () {
    'use strict';

    const PAGE = window.MC_PAGE || {};
    const $ = (id) => document.getElementById(id);
    const esc = (value) => String(value == null ? '' : value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

    async function api(url, options) {
        const opts = Object.assign({ headers: { 'Content-Type': 'application/json' } }, options || {});
        const response = await fetch(url, opts);
        let data = null;
        try { data = await response.json(); } catch (err) { data = {}; }
        if (!response.ok) {
            throw new Error((data && (data.error || data.message)) || ('请求失败（HTTP ' + response.status + '）'));
        }
        if (data && data.status === 'error' && !data.ok) {
            throw new Error(data.error || '操作失败');
        }
        return data || {};
    }

    function modal(id) {
        return $(id);
    }

    function showModal(el) {
        if (!el) return;
        el.classList.add('show');
        el.style.display = 'block';
        el.removeAttribute('aria-hidden');
        document.body.classList.add('modal-open');
        if (!document.querySelector('.modal-backdrop')) {
            const backdrop = document.createElement('div');
            backdrop.className = 'modal-backdrop fade show';
            backdrop.addEventListener('click', () => hideModal(el));
            document.body.appendChild(backdrop);
        }
    }

    function hideModal(el) {
        if (!el) return;
        el.classList.remove('show');
        el.style.display = 'none';
        el.setAttribute('aria-hidden', 'true');
        if (!document.querySelector('.modal.show')) {
            document.body.classList.remove('modal-open');
            document.querySelectorAll('.modal-backdrop').forEach((node) => node.remove());
        }
    }

    function initial(name) {
        const text = String(name || '?').trim();
        return text ? text.slice(0, 1).toUpperCase() : '?';
    }

    function splitModels(value) {
        return String(value || '').replace(/，/g, ',').split(',')
            .map((x) => x.trim()).filter(Boolean);
    }

    function unique(list) {
        return Array.from(new Set((list || []).filter(Boolean)));
    }

    function providerLabel(kind) {
        return kind === 'anthropic' ? 'Anthropic' : 'OpenAI 兼容';
    }

    function nativeSearchValue(p) {
        const extra = (p && p.extra) || {};
        const explicit = Object.prototype.hasOwnProperty.call(extra, 'native_web_search')
            ? ['1', 'true', 'on', 'yes'].includes(String(extra.native_web_search).toLowerCase())
            : null;
        const base = String((p && p.base_url) || '').toLowerCase();
        const model = String((p && p.model) || '').toLowerCase();
        const flash = model === 'deepseek-flash' || model.startsWith('deepseek-flash-') || model.startsWith('deepseek-v4-flash');
        if (explicit === false) return false;
        if (base.includes('deepseek.com')) return flash;
        return explicit === true;
    }

    function balanceText(balance) {
        if (!balance) return '点击查询余额';
        if (balance.supported === false) return balance.detail || '余额接口不支持';
        if (balance.kind === 'quota') {
            if (balance.remaining != null && balance.limit != null) return '额度 ' + balance.remaining + ' / ' + balance.limit;
            if (balance.used != null) return '已用 ' + balance.used + ' 次';
            return '额度未知';
        }
        if (typeof balance.remaining === 'number') {
            const symbol = balance.currency === 'USD' ? '$' : '¥';
            return symbol + ' ' + balance.remaining.toFixed(2);
        }
        return balance.detail || '余额未知';
    }

    function balanceDetail(balance) {
        if (!balance) return '';
        if (balance.kind === 'quota') {
            return [balance.used != null ? '已用 ' + balance.used + ' 次' : '', balance.plan || '', balance.fetched_at || '']
                .filter(Boolean).join(' · ');
        }
        return [balance.currency || '', balance.fetched_at || ''].filter(Boolean).join(' · ');
    }

    function setProbe(el, text, cls) {
        if (!el) return;
        el.className = 'mc-probe-body' + (cls ? ' ' + cls : '');
        el.innerHTML = text;
    }

    function setModelStatus(text, cls) {
        const el = $('pvModelStatus');
        if (!el) return;
        el.className = 'mc-model-status' + (cls ? ' ' + cls : '');
        el.textContent = text || '';
    }

    function showBalance(el, balance) {
        if (!el) return;
        if (!balance) { el.innerHTML = ''; return; }
        if (balance.supported === false) {
            el.innerHTML = '<span class="mc-muted">' + esc(balance.detail || '该提供商没有公开余额接口') + '</span>';
            return;
        }
        el.innerHTML = '<strong>' + esc(balanceText(balance)) + '</strong>'
            + (balanceDetail(balance) ? ' <span class="mc-muted">' + esc(balanceDetail(balance)) + '</span>' : '');
    }

    // ==================================================================
    // 模型提供商
    // ==================================================================
    let providers = (PAGE.providers || []).slice();
    const presets = PAGE.presets || [];
    let providerModal = null;
    let lastProbe = { sig: '', ok: false };

    function renderProviderSummary(note) {
        const box = $('providerSummary');
        if (!box) return;
        const enabled = providers.filter((p) => p.enabled).length;
        const defaults = providers.filter((p) => p.is_default && p.enabled).length;
        box.innerHTML = [
            '共 <b>' + providers.length + '</b> 个',
            '启用 <b>' + enabled + '</b>',
            '默认 <b>' + (defaults || '未设置') + '</b>',
            note ? '<span>' + esc(note) + '</span>' : '',
        ].filter(Boolean).join('');
    }

    function renderProviders() {
        const grid = $('providerGrid');
        const empty = $('providerEmpty');
        if (!grid) return;
        renderProviderSummary();
        if (empty) empty.hidden = providers.length > 0;
        grid.innerHTML = providers.map((p) => {
            const cached = (p.extra && p.extra.balance) || null;
            const models = (p.models || []).slice(0, 4);
            return '<article class="mc-card ' + (p.enabled ? '' : 'off') + '" data-id="' + esc(p.id) + '">'
                + '<div class="mc-card-head"><div class="mc-avatar">' + esc(initial(p.name)) + '</div>'
                + '<div class="mc-card-title"><h3>' + esc(p.name) + '</h3><small>' + esc(p.base_url || '未填写 Base URL') + '</small>'
                + '<div class="mc-badges">'
                + (p.is_default ? '<span class="mc-tag default">默认</span>' : '')
                + '<span class="mc-tag ' + (p.enabled ? 'on' : '') + '">' + (p.enabled ? '启用' : '停用') + '</span>'
                + '<span class="mc-tag">' + esc(providerLabel(p.kind)) + '</span>'
                + (p.vision ? '<span class="mc-tag">视觉</span>' : '')
                + (nativeSearchValue(p) ? '<span class="mc-tag">原生联网</span>' : '')
                + '</div></div></div>'
                + '<div class="mc-card-body">'
                + '<div class="mc-line"><i class="fas fa-microchip"></i><span>默认模型 <b>' + esc(p.model || '未设置') + '</b></span></div>'
                + '<div class="mc-model-chips">' + models.map((m) => '<span title="' + esc(m) + '">' + esc(m) + '</span>').join('') + '</div>'
                + '<div class="mc-balance"><span><i class="fas fa-wallet"></i> 余额</span><strong>' + esc(balanceText(cached)) + '</strong></div>'
                + '</div>'
                + '<div class="mc-card-actions">'
                + '<button class="mc-btn ghost" data-act="edit">编辑</button>'
                + '<button class="mc-btn ghost" data-act="test">测试</button>'
                + '<button class="mc-btn ghost" data-act="balance">余额</button>'
                + (p.is_default ? '' : '<button class="mc-btn ghost" data-act="default">设为默认</button>')
                + '</div></article>';
        }).join('');
    }

    async function loadProviders(note) {
        try {
            const data = await api('/api/models/providers');
            providers = data.providers || [];
            renderProviders();
            if (note) renderProviderSummary(note);
        } catch (err) {
            renderProviderSummary('加载失败：' + err.message);
        }
    }

    function setModelOptions(models, selected) {
        const list = unique(models || []);
        if (selected && !list.includes(selected)) list.unshift(selected);
        const select = $('pvModelSelect');
        const custom = $('pvModelCustom');
        if (!select) return;
        select.innerHTML = '<option value="" disabled>请选择或自定义模型 ID</option>'
            + list.map((m) => '<option value="' + esc(m) + '">' + esc(m) + '</option>').join('')
            + '<option value="__custom__">自定义模型 ID…</option>';
        // 空字符串是明确选择“留空”，不能自动落到第一项；
        // 只有未传 selected（undefined/null）时才给调用方一个默认值。
        if (selected == null && list.length) selected = list[0];
        if (!selected) {
            select.value = '';
            if (custom) { custom.hidden = true; custom.value = ''; }
        } else if (list.includes(selected)) {
            select.value = selected;
            if (custom) { custom.hidden = true; custom.value = ''; }
        } else {
            select.value = '__custom__';
            if (custom) { custom.hidden = false; custom.value = selected; }
        }
    }

    function currentModel() {
        const select = $('pvModelSelect');
        const custom = $('pvModelCustom');
        if (select && select.value === '__custom__') return custom ? custom.value.trim() : '';
        return select ? select.value.trim() : '';
    }

    function providerSignature(payload) {
        return [payload.kind || '', payload.base_url || '', payload.model || '',
            payload.api_key || 'stored', $('pvNativeSearch').checked ? 'native' : ''].join('|');
    }

    function providerProbePayload() {
        return {
            provider_id: $('pvId').value || '',
            name: $('pvName').value.trim(),
            kind: $('pvKind').value,
            base_url: $('pvBaseUrl').value.trim(),
            model: currentModel(),
            api_key: $('pvApiKey').value,
        };
    }

    function openProvider(id) {
        const p = providers.find((x) => x.id === id) || null;
        providerModal = providerModal || modal('providerModal');
        $('pvId').value = p ? p.id : '';
        $('providerModalTitle').textContent = p ? '编辑模型提供商' : '新建模型提供商';
        $('providerModalSub').textContent = p
            ? (p.has_key ? '密钥已保存 ' + (p.api_key_mask || '****') : '尚未保存 API Key')
            : '连接参数只在本机保存';
        $('pvPreset').value = '';
        $('pvPresetNote').textContent = '选择预设会填入 Base URL、接口类型和候选模型，仍可手动改。';
        $('pvName').value = p ? (p.name || '') : '';
        $('pvKind').value = p ? (p.kind || 'openai') : 'openai';
        $('pvBaseUrl').value = p ? (p.base_url || '') : '';
        $('pvApiKey').value = '';
        $('pvApiKey').placeholder = p && p.has_key ? ('已保存：' + (p.api_key_mask || '****') + '，留空不修改') : '填写部署者自己的 API Key';
        $('pvKeyMask').textContent = p && p.has_key ? '页面只显示掩码；留空表示继续使用已保存的 Key。' : '公开仓库不包含任何密钥，请填部署环境自己的 Key。';
        $('pvModels').value = p ? (p.models || []).join(', ') : '';
        $('pvTemperature').value = p && p.temperature != null ? p.temperature : 0.3;
        $('pvMaxTokens').value = p && p.max_tokens != null ? p.max_tokens : 2048;
        $('pvEnabled').checked = p ? !!p.enabled : true;
        $('pvDefault').checked = p ? !!p.is_default : false;
        $('pvVision').checked = p ? !!p.vision : true;
        $('pvNativeSearch').checked = p ? nativeSearchValue(p) : false;
        $('pvDelete').hidden = !p;
        setModelOptions(p ? (p.models || []) : [], p ? (p.model || '') : '');
        setModelStatus(
            p
                ? (p.model ? '当前模型：' + p.model + '；可改选、手填或重新获取。' : '还没有模型 ID；可手填或点“获取模型”。')
                : '可以直接手填自定义模型 ID；也可以填好 Base URL 和 Key 后点“获取模型”。',
            '',
        );
        lastProbe = { sig: '', ok: false };
        setProbe($('pvProbeBody'), '还没有测试。填写参数后点“测试连接”，会真实调用一次模型并尝试拉取模型清单与余额。', '');
        showBalance($('pvProbeBalance'), null);
        if (providerModal) showModal(providerModal);
    }

    async function testProvider() {
        const btn = $('pvTest');
        const payload = providerProbePayload();
        if (!payload.base_url) { setProbe($('pvProbeBody'), '请先填写 Base URL。', 'bad'); return null; }
        if (!payload.model) { setModelStatus('请先填写或获取模型 ID。', 'bad'); return null; }
        if (btn) btn.disabled = true;
        setProbe($('pvProbeBody'), '正在真实调用模型…', '');
        try {
            const data = await api('/api/models/providers/test', { method: 'POST', body: JSON.stringify(payload) });
            if (!data.ok) throw new Error(data.error || '测试失败');
            lastProbe = { sig: providerSignature(payload), ok: true };
            let html = '<div>连接成功 · ' + (data.latency_ms != null ? data.latency_ms + 'ms' : '已响应')
                + ' · 模型 <b>' + esc(data.model || payload.model) + '</b></div>';
            if (data.reply) html += '<div class="mc-muted">回复：' + esc(data.reply) + '</div>';
            if (data.usage && data.usage.total_tokens != null) {
                html += '<div class="mc-muted">本次用量：' + esc(data.usage.total_tokens) + ' tokens（输入 '
                    + esc(data.usage.prompt_tokens != null ? data.usage.prompt_tokens : (data.usage.input_tokens != null ? data.usage.input_tokens : '—'))
                    + ' / 输出 ' + esc(data.usage.completion_tokens != null ? data.usage.completion_tokens : (data.usage.output_tokens != null ? data.usage.output_tokens : '—')) + '）</div>';
            }
            if (data.models && data.models.length) {
                html += '<div class="mc-muted">获取到 ' + data.models.length + ' 个模型，已填入选择器。</div>';
                setModelOptions(data.models, currentModel());
                $('pvModels').value = data.models.slice(0, 30).join(', ');
                setModelStatus('连接成功；已获取 ' + data.models.length + ' 个模型，可改选或手填。', 'ok');
            } else if (data.models_error) {
                html += '<div class="mc-muted">模型清单未获取：' + esc(data.models_error) + '，仍可手填模型 ID。</div>';
                setModelStatus('连接成功；模型清单未获取，仍可手填模型 ID。', '');
            } else {
                setModelStatus('连接成功。', 'ok');
            }
            if (data.balance_error) {
                html += '<div class="mc-muted">余额未获取：' + esc(data.balance_error) + '</div>';
            }
            setProbe($('pvProbeBody'), html, 'ok');
            showBalance($('pvProbeBalance'), data.balance || null);
            return data;
        } catch (err) {
            lastProbe = { sig: '', ok: false };
            setModelStatus('连接测试失败：' + err.message, 'bad');
            setProbe($('pvProbeBody'), '测试失败：' + esc(err.message), 'bad');
            return null;
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function fetchProviderModels() {
        const btn = $('pvFetchModels');
        const payload = {
            provider_id: $('pvId').value || '',
            name: $('pvName').value.trim(),
            kind: $('pvKind').value,
            base_url: $('pvBaseUrl').value.trim(),
            api_key: $('pvApiKey').value,
        };
        if (btn) btn.disabled = true;
        setModelStatus('正在获取模型清单…', '');
        setProbe($('pvProbeBody'), '正在拉取模型清单…', '');
        try {
            const data = await api('/api/models/providers/models', { method: 'POST', body: JSON.stringify(payload) });
            if (data.ok === false || data.status === 'error') throw new Error(data.error || '获取失败');
            const models = data.models || [];
            if (!models.length) {
                setModelStatus('接口没有返回模型；可以手动填写模型 ID。', 'bad');
                setProbe($('pvProbeBody'), '没有获取到模型清单，仍可手动填写模型 ID。', 'bad');
                return;
            }
            const previous = currentModel();
            const selected = previous || models[0];
            setModelOptions(models, selected);
            $('pvModels').value = models.slice(0, 40).join(', ');
            setModelStatus('获取成功：' + models.length + ' 个模型；当前为 ' + selected + '，可改选或手填。', 'ok');
            setProbe($('pvProbeBody'), '获取到 ' + models.length + ' 个模型，已填入选择器和候选清单。', 'ok');
        } catch (err) {
            setModelStatus('获取模型失败：' + err.message + '；仍可手动填写模型 ID。', 'bad');
            setProbe($('pvProbeBody'), '获取模型失败：' + esc(err.message) + '。仍可手动填写模型 ID。', 'bad');
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function saveProvider() {
        const id = $('pvId').value;
        const existing = providers.find((x) => x.id === id);
        const extra = Object.assign({}, (existing && existing.extra) || {});
        extra.native_web_search = $('pvNativeSearch').checked;
        const payload = {
            name: $('pvName').value.trim(),
            kind: $('pvKind').value,
            base_url: $('pvBaseUrl').value.trim(),
            model: currentModel(),
            models: splitModels($('pvModels').value),
            api_key: $('pvApiKey').value,
            temperature: Number($('pvTemperature').value) || 0.3,
            max_tokens: Number($('pvMaxTokens').value) || 2048,
            enabled: $('pvEnabled').checked,
            is_default: $('pvDefault').checked,
            vision: $('pvVision').checked,
            extra: extra,
        };
        if (!payload.name) { setProbe($('pvProbeBody'), '请填写名称。', 'bad'); return; }
        if (!payload.base_url) { setProbe($('pvProbeBody'), '请填写 Base URL。', 'bad'); return; }
        if (!payload.model) { setModelStatus('请填写模型 ID，或点“获取模型”后选择。', 'bad'); return; }
        if (!payload.models.includes(payload.model)) payload.models.unshift(payload.model);
        const btn = $('pvSave');
        if (btn) btn.disabled = true;
        const signature = providerSignature(payload);
        if (!lastProbe.ok || lastProbe.sig !== signature) {
            setProbe($('pvProbeBody'), '保存前自动测试连接…', '');
            try {
                const probePayload = Object.assign({}, payload, { provider_id: id });
                const check = await api('/api/models/providers/test', {
                    method: 'POST', body: JSON.stringify(probePayload),
                });
                if (!check.ok) throw new Error(check.error || '测试失败');
                lastProbe = { sig: signature, ok: true };
            } catch (err) {
                if (!confirm('连接测试未通过：' + err.message + '\n\n仍要保存这份配置吗？')) {
                    setProbe($('pvProbeBody'), '已取消保存：连接未通过。', 'bad');
                    if (btn) btn.disabled = false;
                    return;
                }
            }
        }
        try {
            if (id) await api('/api/models/providers/' + encodeURIComponent(id), { method: 'PATCH', body: JSON.stringify(payload) });
            else await api('/api/models/providers', { method: 'POST', body: JSON.stringify(payload) });
            if (providerModal) hideModal(providerModal);
            await loadProviders('已保存');
        } catch (err) {
            setProbe($('pvProbeBody'), '保存失败：' + esc(err.message), 'bad');
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function deleteProvider() {
        const id = $('pvId').value;
        if (!id) return;
        if (!confirm('删除这个模型提供商？使用它的对话历史不会被删除，但需要重新选择模型。')) return;
        try {
            await api('/api/models/providers/' + encodeURIComponent(id), { method: 'DELETE' });
            if (providerModal) hideModal(providerModal);
            await loadProviders('已删除');
        } catch (err) {
            setProbe($('pvProbeBody'), '删除失败：' + esc(err.message), 'bad');
        }
    }

    async function refreshProviderBalance(id, button) {
        if (button) button.disabled = true;
        try {
            const data = await api('/api/models/providers/' + encodeURIComponent(id) + '/balance');
            const p = providers.find((x) => x.id === id);
            if (p) {
                p.extra = p.extra || {};
                p.extra.balance = data;
            }
            renderProviders();
        } catch (err) {
            const p = providers.find((x) => x.id === id);
            if (p) {
                p.extra = p.extra || {};
                p.extra.balance = { supported: false, detail: err.message };
            }
            renderProviders();
        } finally {
            if (button) button.disabled = false;
        }
    }

    async function refreshAllBalances() {
        const enabled = providers.filter((p) => p.enabled);
        if (!enabled.length) return;
        await Promise.all(enabled.map((p) => refreshProviderBalance(p.id).catch(() => null)));
    }

    function bindProviders() {
        if (!$('providerGrid')) return;
        renderProviders();
        $('newProvider').addEventListener('click', () => openProvider(''));
        $('refreshAllBalances').addEventListener('click', refreshAllBalances);
        $('pvTest').addEventListener('click', testProvider);
        $('pvFetchModels').addEventListener('click', fetchProviderModels);
        $('pvSave').addEventListener('click', saveProvider);
        $('pvDelete').addEventListener('click', deleteProvider);
        $('pvPreset').addEventListener('change', () => {
            const preset = presets.find((x) => x.key === $('pvPreset').value);
            if (!preset) return;
            $('pvName').value = $('pvName').value || preset.name;
            $('pvKind').value = preset.kind || 'openai';
            $('pvBaseUrl').value = preset.base_url || '';
            $('pvModels').value = (preset.models || []).join(', ');
            $('pvVision').checked = !!preset.vision;
            $('pvNativeSearch').checked = !!preset.native_web_search;
            $('pvPresetNote').textContent = preset.note || '已填入预设，可继续手动修改。';
            setModelOptions(preset.models || [], '');
            setModelStatus('已套用预设，模型 ID 仍为空；请手动填写、从下拉选择，或点“获取模型”。', '');
        });
        $('pvModelSelect').addEventListener('change', () => {
            const custom = $('pvModelCustom');
            if (!custom) return;
            custom.hidden = $('pvModelSelect').value !== '__custom__';
            if (!custom.hidden) custom.focus();
        });
        $('providerGrid').addEventListener('click', (event) => {
            const button = event.target.closest('[data-act]');
            const card = event.target.closest('[data-id]');
            if (!card) return;
            const id = card.getAttribute('data-id');
            const act = button ? button.getAttribute('data-act') : 'edit';
            if (act === 'edit') openProvider(id);
            else if (act === 'test') { openProvider(id); setTimeout(testProvider, 120); }
            else if (act === 'balance') refreshProviderBalance(id, button);
            else if (act === 'default') {
                api('/api/models/providers/' + encodeURIComponent(id) + '/default', { method: 'POST' })
                    .then(() => loadProviders('默认模型已切换'))
                    .catch((err) => renderProviderSummary('切换失败：' + err.message));
            }
        });
    }

    // ==================================================================
    // 外部服务（MCP）
    // ==================================================================
    let services = (PAGE.services || []).slice();
    let serviceModal = null;

    function dateText(value, empty) {
        if (!value) return empty || '尚未同步';
        if (typeof value === 'number') return new Date(value * 1000).toLocaleString();
        const parsed = new Date(String(value).replace(' ', 'T'));
        return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString();
    }

    function renderServices() {
        const grid = $('serviceGrid');
        if (!grid) return;
        const summary = $('serviceSummary');
        if (summary) {
            summary.innerHTML = '共 <b>' + services.length + '</b> 个 · 启用 <b>'
                + services.filter((s) => s.enabled).length + '</b> · 已同步工具 <b>'
                + services.reduce((sum, s) => sum + ((s.tools || []).length), 0) + '</b>';
        }
        const empty = $('serviceEmpty');
        if (empty) empty.hidden = services.length > 0;
        grid.innerHTML = services.map((s) => {
            const tools = s.tools || [];
            const last = dateText(s.last_sync, '尚未同步');
            return '<article class="mc-card ' + (s.enabled ? '' : 'off') + '" data-id="' + esc(s.id) + '">'
                + '<div class="mc-card-head"><div class="mc-avatar"><i class="fas fa-plug"></i></div>'
                + '<div class="mc-card-title"><h3>' + esc(s.name) + '</h3><small>' + esc(s.url) + '</small>'
                + '<div class="mc-badges"><span class="mc-tag ' + (s.enabled ? 'on' : '') + '">' + (s.enabled ? '启用' : '停用') + '</span>'
                + (s.requires_confirmation ? '<span class="mc-tag warn">写操作需确认</span>' : '<span class="mc-tag">不确认</span>')
                + '</div></div></div>'
                + '<div class="mc-card-body">'
                + '<div class="mc-line"><i class="fas fa-screwdriver-wrench"></i><span><b>' + tools.length + '</b> 个工具</span></div>'
                + '<div class="mc-line"><i class="fas fa-clock"></i><span>最近同步 ' + esc(last) + '</span></div>'
                + '<div class="mc-line"><i class="fas fa-triangle-exclamation"></i><span>' + (s.last_error ? esc(s.last_error) : '无错误') + '</span></div>'
                + '<div class="mc-model-chips">' + tools.slice(0, 5).map((t) => '<span>' + esc(t.name || t.title || 'tool') + '</span>').join('') + '</div>'
                + '</div>'
                + '<div class="mc-card-actions"><button class="mc-btn ghost" data-act="edit">编辑</button>'
                + '<button class="mc-btn ghost" data-act="sync">同步工具</button>'
                + '<button class="mc-btn ghost" data-act="delete">删除</button></div></article>';
        }).join('');
    }

    function serviceToolsHtml(s) {
        const tools = (s && s.tools) || [];
        if (!tools.length) return '还没有工具。保存后点“同步工具”读取服务端清单。';
        return '<div class="mc-muted">共 ' + tools.length + ' 个：</div><ul>' + tools.map((t) =>
            '<li><b>' + esc(t.name || t.title || 'tool') + '</b>'
            + (t.description ? ' · ' + esc(t.description) : '') + '</li>').join('') + '</ul>';
    }

    function openService(id) {
        const s = services.find((x) => x.id === id) || null;
        serviceModal = serviceModal || modal('serviceModal');
        $('svId').value = s ? s.id : '';
        $('serviceModalTitle').textContent = s ? '编辑外部服务' : '新增外部服务';
        $('svName').value = s ? (s.name || '') : '';
        $('svUrl').value = s ? (s.url || '') : '';
        $('svToken').value = '';
        $('svToken').placeholder = s && s.has_token ? '已保存 Token，留空不修改' : '可留空';
        $('svTokenHint').textContent = s && s.has_token ? '已保存 Token；留空表示继续使用。' : '只保存在本机，页面不显示明文。';
        $('svEnabled').checked = s ? !!s.enabled : true;
        $('svConfirm').checked = s ? !!s.requires_confirmation : true;
        $('svDelete').hidden = !s;
        $('svTools').innerHTML = serviceToolsHtml(s);
        if (serviceModal) showModal(serviceModal);
    }

    async function saveService(syncAfter) {
        const id = $('svId').value;
        const payload = {
            name: $('svName').value.trim(),
            url: $('svUrl').value.trim(),
            token: $('svToken').value,
            enabled: $('svEnabled').checked,
            requires_confirmation: $('svConfirm').checked,
        };
        if (!payload.name) { $('svTools').textContent = '请填写服务名称。'; return null; }
        if (!payload.url) { $('svTools').textContent = '请填写服务地址。'; return null; }
        try {
            const data = id
                ? await api('/api/models/services/' + encodeURIComponent(id), { method: 'PATCH', body: JSON.stringify(payload) })
                : await api('/api/models/services', { method: 'POST', body: JSON.stringify(payload) });
            const saved = data.service;
            if (saved) {
                const index = services.findIndex((x) => x.id === saved.id);
                if (index >= 0) services[index] = saved; else services.push(saved);
                $('svId').value = saved.id;
                $('svDelete').hidden = false;
            }
            renderServices();
            if (syncAfter && saved) {
                if (serviceModal) hideModal(serviceModal);
                await syncService(saved.id);
            }
            return saved;
        } catch (err) {
            $('svTools').textContent = '保存失败：' + err.message;
            return null;
        }
    }

    async function syncService(id) {
        try {
            const data = await api('/api/models/services/' + encodeURIComponent(id) + '/sync', { method: 'POST' });
            const s = services.find((x) => x.id === id);
            if (s) {
                s.tools = data.tools || [];
                s.last_sync = Date.now() / 1000;
                s.last_error = '';
            }
            renderServices();
        } catch (err) {
            const s = services.find((x) => x.id === id);
            if (s) s.last_error = err.message;
            renderServices();
        }
    }

    async function deleteService(id) {
        if (!confirm('删除这个外部服务？已同步的工具会一并从能力清单移除。')) return;
        try {
            await api('/api/models/services/' + encodeURIComponent(id), { method: 'DELETE' });
            services = services.filter((x) => x.id !== id);
            if (serviceModal) hideModal(serviceModal);
            renderServices();
        } catch (err) { alert(err.message); }
    }

    function bindServices() {
        if (!$('serviceGrid')) return;
        renderServices();
        $('newService').addEventListener('click', () => openService(''));
        $('svSave').addEventListener('click', () => saveService(false));
        $('svSync').addEventListener('click', async () => {
            const saved = await saveService(false);
            if (saved) await syncService(saved.id);
        });
        $('svDelete').addEventListener('click', () => deleteService($('svId').value));
        $('serviceGrid').addEventListener('click', (event) => {
            const card = event.target.closest('[data-id]');
            if (!card) return;
            const id = card.getAttribute('data-id');
            const button = event.target.closest('[data-act]');
            const act = button ? button.getAttribute('data-act') : 'edit';
            if (act === 'edit') openService(id);
            else if (act === 'sync') syncService(id);
            else if (act === 'delete') deleteService(id);
        });
    }

    // ==================================================================
    // 联网搜索
    // ==================================================================
    let searchSources = (PAGE.search || []).slice();
    let searchModal = null;

    function searchBalanceText(balance) {
        if (!balance) return '点击查询额度';
        if (balance.supported === false) return balance.detail || '无余额接口';
        if (balance.kind === 'quota') {
            if (balance.remaining != null && balance.limit != null) return '额度 ' + balance.remaining + ' / ' + balance.limit;
            if (balance.used != null) return '已用 ' + balance.used + ' 次';
            return '额度未知';
        }
        if (typeof balance.remaining === 'number') return '¥ ' + Number(balance.remaining).toFixed(2);
        return balance.detail || '额度未知';
    }

    function renderSearch() {
        const grid = $('searchGrid');
        if (!grid) return;
        const summary = $('searchSummary');
        if (summary) {
            const active = searchSources.filter((s) => s.enabled);
            const defaultSource = active.find((s) => s.is_default) || active[0];
            summary.innerHTML = '共 <b>' + searchSources.length + '</b> 个 · 启用 <b>'
                + searchSources.filter((s) => s.enabled).length + '</b> · 生效默认 <b>'
                + esc(defaultSource ? defaultSource.name : '未设置') + '</b>';
        }
        const empty = $('searchEmpty');
        if (empty) empty.hidden = searchSources.length > 0;
        grid.innerHTML = searchSources.map((s) => {
            const balance = (s.extra && s.extra.balance) || null;
            return '<article class="mc-card ' + (s.enabled ? '' : 'off') + '" data-id="' + esc(s.id) + '">'
                + '<div class="mc-card-head"><div class="mc-avatar"><i class="fas fa-magnifying-glass"></i></div>'
                + '<div class="mc-card-title"><h3>' + esc(s.name) + '</h3><small>' + esc(s.endpoint || '默认端点') + '</small>'
                + '<div class="mc-badges"><span class="mc-tag ' + (s.enabled ? 'on' : '') + '">' + (s.enabled ? '启用' : '停用') + '</span>'
                + (s.is_default ? '<span class="mc-tag default">默认</span>' : '')
                + '<span class="mc-tag">' + esc(s.provider) + '</span></div></div></div>'
                + '<div class="mc-card-body"><div class="mc-line"><i class="fas fa-list"></i><span>返回 <b>' + s.max_results + '</b> 条 · 超时 ' + s.timeout + 's</span></div>'
                + '<div class="mc-line"><i class="fas fa-key"></i><span>' + (s.has_key ? 'Key 已保存 ' + esc(s.api_key_mask || '') : '未保存 Key') + '</span></div>'
                + '<div class="mc-balance"><span><i class="fas fa-gauge-high"></i> 额度</span><strong>' + esc(searchBalanceText(balance)) + '</strong></div>'
                + '</div><div class="mc-card-actions"><button class="mc-btn ghost" data-act="edit">编辑</button>'
                + '<button class="mc-btn ghost" data-act="test">测试</button>'
                + '<button class="mc-btn ghost" data-act="balance">查额度</button>'
                + (s.is_default ? '' : '<button class="mc-btn ghost" data-act="default">设为默认</button>')
                + '</div></article>';
        }).join('');
    }

    function openSearch(id) {
        const s = searchSources.find((x) => x.id === id) || null;
        searchModal = searchModal || modal('searchModal');
        $('wsId').value = s ? s.id : '';
        $('searchModalTitle').textContent = s ? '编辑搜索源' : '新增搜索源';
        $('wsName').value = s ? (s.name || '') : '';
        $('wsProvider').value = s ? (s.provider || 'tavily') : 'tavily';
        $('wsEndpoint').value = s ? (s.endpoint || '') : '';
        $('wsKey').value = '';
        $('wsKey').placeholder = s && s.has_key ? '已保存 Key，留空不修改' : '填写搜索服务 API Key';
        $('wsKeyMask').textContent = s && s.has_key ? '已保存：' + (s.api_key_mask || '****') + '；留空表示继续使用。' : 'Key 加密保存在本机，页面只显示掩码。';
        $('wsMax').value = s ? s.max_results : 5;
        $('wsTimeout').value = s ? s.timeout : 15;
        $('wsEnabled').checked = s ? !!s.enabled : true;
        $('wsDefault').checked = s ? !!s.is_default : false;
        $('wsDelete').hidden = !s;
        $('wsProbe').className = 'mc-probe-body';
        $('wsProbe').textContent = '保存前先测一次，确认真实能返回结果。';
        $('wsBalance').innerHTML = '';
        if (searchModal) showModal(searchModal);
    }

    function searchPayload() {
        return {
            name: $('wsName').value.trim(),
            provider: $('wsProvider').value,
            endpoint: $('wsEndpoint').value.trim(),
            api_key: $('wsKey').value,
            max_results: Number($('wsMax').value) || 5,
            timeout: Number($('wsTimeout').value) || 15,
            enabled: $('wsEnabled').checked,
            is_default: $('wsDefault').checked,
        };
    }

    async function testSearch() {
        const id = $('wsId').value;
        const btn = $('wsTest');
        if (btn) btn.disabled = true;
        $('wsProbe').className = 'mc-probe-body';
        $('wsProbe').textContent = '正在检索…';
        try {
            const payload = Object.assign(searchPayload(), { provider_id: $('wsId').value });
            const data = await api('/api/models/search/test', { method: 'POST', body: JSON.stringify(payload) });
            const sample = data.sample || (data.results || [])[0] || {};
            let html = '检索成功 · ' + (data.count || 0) + ' 条 · ' + (data.elapsed_ms || 0) + 'ms';
            if (sample.title) html += '\n第一条：' + esc(sample.title);
            if (sample.url) html += '\n' + esc(sample.url);
            if (data.notice) html += '\n' + esc(data.notice);
            $('wsProbe').className = 'mc-probe-body ok';
            $('wsProbe').textContent = html;
        } catch (err) {
            $('wsProbe').className = 'mc-probe-body bad';
            $('wsProbe').textContent = '测试失败：' + err.message;
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function searchBalance(id) {
        try {
            const data = await api('/api/models/search/' + encodeURIComponent(id) + '/balance');
            const s = searchSources.find((x) => x.id === id);
            if (s) { s.extra = s.extra || {}; s.extra.balance = data; }
            renderSearch();
            $('wsBalance').innerHTML = '<strong>' + esc(searchBalanceText(data)) + '</strong>';
        } catch (err) {
            $('wsBalance').innerHTML = '<span class="mc-muted">' + esc(err.message) + '</span>';
        }
    }

    async function saveSearch() {
        const id = $('wsId').value;
        const payload = searchPayload();
        if (!payload.name) { $('wsProbe').textContent = '请填写名称。'; return null; }
        try {
            const data = id
                ? await api('/api/models/search/' + encodeURIComponent(id), { method: 'PATCH', body: JSON.stringify(payload) })
                : await api('/api/models/search', { method: 'POST', body: JSON.stringify(payload) });
            const saved = data.provider;
            if (saved) {
                const index = searchSources.findIndex((x) => x.id === saved.id);
                if (index >= 0) searchSources[index] = saved; else searchSources.push(saved);
                $('wsId').value = saved.id;
                $('wsDelete').hidden = false;
            }
            renderSearch();
            if (searchModal) hideModal(searchModal);
            return saved;
        } catch (err) {
            $('wsProbe').className = 'mc-probe-body bad';
            $('wsProbe').textContent = '保存失败：' + err.message;
            return null;
        }
    }

    async function deleteSearch(id) {
        if (!confirm('删除这个搜索源？助手将不能再使用它联网。')) return;
        try {
            await api('/api/models/search/' + encodeURIComponent(id), { method: 'DELETE' });
            searchSources = searchSources.filter((x) => x.id !== id);
            if (searchModal) hideModal(searchModal);
            renderSearch();
        } catch (err) { alert(err.message); }
    }

    function bindSearch() {
        if (!$('searchGrid')) return;
        renderSearch();
        $('newSearch').addEventListener('click', () => openSearch(''));
        $('wsTest').addEventListener('click', testSearch);
        $('wsSave').addEventListener('click', saveSearch);
        $('wsDelete').addEventListener('click', () => deleteSearch($('wsId').value));
        $('wsProvider').addEventListener('change', () => {
            const value = $('wsProvider').value;
            $('wsEndpoint').value = '';
            $('wsEndpoint').placeholder = value === 'tavily' ? 'https://api.tavily.com/search'
                : value === 'bocha' ? 'https://api.bocha.cn/v1/web-search' : 'https://your-search.example.com/search';
        });
        $('searchGrid').addEventListener('click', (event) => {
            const card = event.target.closest('[data-id]');
            if (!card) return;
            const id = card.getAttribute('data-id');
            const button = event.target.closest('[data-act]');
            const act = button ? button.getAttribute('data-act') : 'edit';
            if (act === 'edit') openSearch(id);
            else if (act === 'test') { openSearch(id); setTimeout(testSearch, 100); }
            else if (act === 'balance') searchBalance(id);
            else if (act === 'default') {
                api('/api/models/search/' + encodeURIComponent(id) + '/default', { method: 'POST' })
                    .then(() => api('/api/models/search')).then((data) => {
                        searchSources = data.providers || [];
                        renderSearch();
                    }).catch((err) => alert(err.message));
            }
        });
    }

    // ==================================================================
    // Dify
    // ==================================================================
    let difyConfig = PAGE.dify || {};

    function applyDifyPreview(config) {
        const layout = document.querySelector('.mc-preview');
        if (!layout) return;
        const hint = $('difyPreviewHint');
        if (!config.enabled || !config.embed_url) {
            layout.querySelectorAll('iframe').forEach((el) => el.remove());
            let empty = $('difyPreviewEmpty');
            if (!empty) {
                empty = document.createElement('div');
                empty.id = 'difyPreviewEmpty';
                empty.className = 'mc-preview-empty';
                empty.innerHTML = '<i class="fas fa-window-maximize"></i><strong>Dify 面板未启用</strong><span>保存一个可嵌入的 Dify 地址并打开开关，这里会出现真实预览。</span>';
                layout.appendChild(empty);
            }
            if (hint) hint.textContent = '未启用';
            return;
        }
        const empty = $('difyPreviewEmpty');
        if (empty) empty.remove();
        let frame = $('difyFrame');
        if (!frame) {
            frame = document.createElement('iframe');
            frame.id = 'difyFrame';
            frame.loading = 'lazy';
            frame.referrerPolicy = 'strict-origin-when-cross-origin';
            frame.setAttribute('allow', 'clipboard-read; clipboard-write; microphone');
            layout.appendChild(frame);
        }
        frame.title = config.title || 'Dify';
        frame.src = config.embed_url;
        if (hint) hint.textContent = '已加载';
    }

    function bindDify() {
        if (!$('difySave')) return;
        $('difySave').addEventListener('click', async () => {
            const payload = {
                title: $('difyTitle').value.trim(),
                note: $('difyNote').value.trim(),
                embed: $('difyEmbed').value.trim(),
                enabled: $('difyEnabled').checked,
            };
            try {
                const data = await api('/api/models/dify', { method: 'PATCH', body: JSON.stringify(payload) });
                difyConfig = data.dify || {};
                const state = $('difyState');
                if (state) {
                    state.textContent = difyConfig.enabled ? '已启用' : '未启用';
                    state.className = 'mc-pill' + (difyConfig.enabled ? ' on' : '');
                }
                applyDifyPreview(difyConfig);
            } catch (err) { alert(err.message); }
        });
        $('difyParse').addEventListener('click', async () => {
            try {
                const data = await api('/api/models/dify/parse', {
                    method: 'POST', body: JSON.stringify({ embed: $('difyEmbed').value.trim() }),
                });
                $('difyEmbed').value = data.url || '';
            } catch (err) { alert(err.message); }
        });
        $('difyReload').addEventListener('click', () => {
            const frame = $('difyFrame');
            if (!frame) { applyDifyPreview(difyConfig); return; }
            const url = new URL(frame.src, window.location.href);
            url.searchParams.set('_mc_reload', String(Date.now()));
            frame.src = url.toString();
            const hint = $('difyPreviewHint');
            if (hint) hint.textContent = '已重载 ' + new Date().toLocaleTimeString();
        });
    }

    // ==================================================================
    // 启动
    // ==================================================================
    bindProviders();
    bindServices();
    bindSearch();
    bindDify();

    // 弹窗关闭按钮与 Esc：不依赖 Bootstrap JS 是否加载成功。
    document.addEventListener('click', (event) => {
        const dismiss = event.target.closest('[data-bs-dismiss="modal"]');
        if (dismiss) hideModal(dismiss.closest('.modal'));
    });
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
            document.querySelectorAll('.modal.show').forEach((node) => hideModal(node));
        }
    });
})();
