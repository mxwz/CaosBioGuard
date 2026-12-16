/* ==========================================================================
   Caos BioGuard · AI 助手前端
   - 双实例折叠：内置 Agent / Dify（状态落 localStorage）
   - 自建对话：SSE 流式、工具卡片、写操作确认、附件与图片
   ========================================================================== */
(function () {
    'use strict';

    const state = {
        boot: null,
        providers: [],
        providerId: '',
        model: '',
        conversations: [],
        conversationId: '',
        searchQuery: '',
        attachments: [],
        pendingFiles: 0,
        streaming: false,
        abort: null,
        activeMessageId: '',
        cancelRequested: false,
        cancelTimer: null,
        panel: 'native',
    };

    const el = {};

    // ------------------------------------------------------------------
    // 工具函数
    // ------------------------------------------------------------------
    function qs(selector, root) {
        return (root || document).querySelector(selector);
    }

    function esc(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function formatTime(ts) {
        if (!ts) return '';
        const date = new Date(ts * 1000);
        const now = new Date();
        const sameDay = date.toDateString() === now.toDateString();
        const pad = (n) => String(n).padStart(2, '0');
        return sameDay
            ? `${pad(date.getHours())}:${pad(date.getMinutes())}`
            : `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
    }

    function formatSize(bytes) {
        if (!bytes) return '';
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
        return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
    }

    async function api(path, options) {
        const response = await fetch(path, Object.assign({
            headers: { 'Content-Type': 'application/json' },
        }, options || {}));
        let data = null;
        try { data = await response.json(); } catch (err) { data = null; }
        if (!response.ok) {
            const message = (data && (data.error || data.message)) || `请求失败（HTTP ${response.status}）`;
            throw new Error(message);
        }
        return data;
    }

    function toast(message, kind) {
        const node = document.createElement('div');
        node.className = `assistant-toast ${kind || ''}`;
        node.textContent = message;
        document.body.appendChild(node);
        setTimeout(() => node.classList.add('is-show'), 10);
        setTimeout(() => {
            node.classList.remove('is-show');
            setTimeout(() => node.remove(), 260);
        }, 3200);
    }

    // ------------------------------------------------------------------
    // 面板折叠
    // ------------------------------------------------------------------
    function setPanel(name, skipSave) {
        state.panel = name;
        document.querySelectorAll('.agent-switch').forEach((button) => {
            const active = button.dataset.panel === name;
            button.classList.toggle('is-open', active);
            button.setAttribute('aria-expanded', active ? 'true' : 'false');
        });
        document.querySelectorAll('.agent-panel').forEach((panel) => {
            panel.hidden = panel.dataset.panel !== name;
        });
        if (!skipSave) {
            try { localStorage.setItem('caos-assistant-panel', name); } catch (err) { /* ignore */ }
        }
        if (name === 'dify') mountDify();
        if (name === 'native') {
            const stream = qs('#chatStream');
            if (stream) stream.scrollTop = stream.scrollHeight;
        }
    }

    function bindPanelSwitches() {
        document.querySelectorAll('.agent-switch').forEach((button) => {
            button.addEventListener('click', () => {
                const name = button.dataset.panel;
                setPanel(state.panel === name ? 'none' : name);
            });
        });
    }

    // ------------------------------------------------------------------
    // Dify
    // ------------------------------------------------------------------
    function mountDify() {
        const frame = qs('#difyFrame');
        if (!frame) return;
        const src = frame.dataset.src;
        if (!src) return;
        if (!frame.getAttribute('src')) {
            frame.setAttribute('src', src);
        }
    }

    function bindDifyReload() {
        const button = qs('#difyReload');
        if (!button) return;
        button.addEventListener('click', () => {
            const frame = qs('#difyFrame');
            if (!frame || !frame.dataset.src) return;
            frame.setAttribute('src', 'about:blank');
            setTimeout(() => frame.setAttribute('src', frame.dataset.src), 120);
            toast('Dify 面板已重新加载');
        });
    }

    // ------------------------------------------------------------------
    // 会话列表
    // ------------------------------------------------------------------
    function renderConversations() {
        const list = qs('#conversationList');
        if (!list) return;
        const keyword = (state.searchQuery || '').trim().toLowerCase();
        const visible = keyword
            ? state.conversations.filter((conv) => String(conv.title || '').toLowerCase().includes(keyword))
            : state.conversations;
        if (!visible.length) {
            list.innerHTML = keyword
                ? `<div class="rail-empty is-search">没有找到包含“${esc(state.searchQuery.trim())}”的会话</div>`
                : '还没有会话。<br>直接在下方提问即可自动创建。';
            updateChatHeader();
            return;
        }
        list.innerHTML = visible.map((conv) => {
            const active = conv.id === state.conversationId ? ' is-active' : '';
            return `
                <div class="conv-item${active}" data-id="${esc(conv.id)}">
                    <span class="conv-title">${esc(conv.title || '新对话')}</span>
                    <span class="conv-meta">
                        <i class="fas fa-comment-dots"></i>${conv.message_count || 0}
                        <span>·</span>${formatTime(conv.updated_at)}
                    </span>
                    <span class="conv-actions">
                        <button class="conv-act" data-act="rename" title="重命名"><i class="fas fa-pen"></i></button>
                        <button class="conv-act danger" data-act="delete" title="删除"><i class="fas fa-trash"></i></button>
                    </span>
                </div>`;
        }).join('');

        list.querySelectorAll('.conv-item').forEach((item) => {
            item.addEventListener('click', (event) => {
                const action = event.target.closest('.conv-act');
                if (action) {
                    event.stopPropagation();
                    const id = item.dataset.id;
                    if (action.dataset.act === 'rename') renameConversation(id);
                    if (action.dataset.act === 'delete') deleteConversation(id);
                    return;
                }
                openConversation(item.dataset.id);
            });
        });
        updateChatHeader();
    }

    function updateChatHeader() {
        const titleNode = qs('#chatTitle');
        const subNode = qs('#chatSub');
        if (!titleNode || !subNode) return;
        const conv = state.conversations.find((item) => item.id === state.conversationId);
        titleNode.textContent = conv ? (conv.title || '新对话') : '新对话';
        const provider = providerById(state.providerId);
        const modelText = provider ? `${provider.name} · ${state.model || provider.model}` : '未选择模型';
        const count = conv ? (conv.message_count || 0) : 0;
        subNode.textContent = conv
            ? `${count} 条消息 · ${modelText}`
            : modelText;
    }

    let ctxBadgeSeq = 0;

    async function refreshContextBadge() {
        const badge = qs('#ctxBadge');
        if (!badge) return;
        if (!state.conversationId) {
            badge.textContent = '—';
            badge.className = '';
            badge.title = '尚未创建会话';
            return;
        }
        const seq = ++ctxBadgeSeq;
        const conversationId = state.conversationId;
        try {
            const data = await api(`/api/assistant/conversations/${conversationId}/context`);
            if (seq !== ctxBadgeSeq || conversationId !== state.conversationId) return;
            const ctx = data.context || {};
            const pct = Math.round(ctx.percent || 0);
            badge.textContent = `${pct}%`;
            badge.className = pct >= 90 ? 'is-danger' : (pct >= 65 ? 'is-warn' : '');
            badge.title = `送入模型的上下文：${ctx.active_chars || 0} / ${ctx.limit_chars || 0} 字（${ctx.active_messages || 0} 条消息）`;
        } catch (err) { /* 静默 */ }
    }

    async function refreshConversations() {
        try {
            const data = await api('/api/assistant/conversations');
            state.conversations = (data && data.conversations) || [];
            renderConversations();
        } catch (err) { /* 静默 */ }
    }

    async function createConversation() {
        const data = await api('/api/assistant/conversations', {
            method: 'POST',
            body: JSON.stringify({
                title: '新对话',
                provider_id: state.providerId,
                model: state.model,
            }),
        });
        const conv = data.conversation;
        state.conversations.unshift(conv);
        state.conversationId = conv.id;
        try { localStorage.setItem('caos-assistant-conv', conv.id); } catch (err) { /* ignore */ }
        renderConversations();
        refreshContextBadge();
        return conv;
    }

    async function renameConversation(id) {
        const current = state.conversations.find((item) => item.id === id);
        const title = window.prompt('重命名会话', (current && current.title) || '');
        if (title === null) return;
        try {
            await api(`/api/assistant/conversations/${id}`, {
                method: 'PATCH', body: JSON.stringify({ title }),
            });
            await refreshConversations();
        } catch (err) { toast(err.message, 'error'); }
    }

    async function deleteConversation(id) {
        if (!window.confirm('删除这个会话及其消息？此操作不可恢复。')) return;
        try {
            await api(`/api/assistant/conversations/${id}`, { method: 'DELETE' });
            if (state.conversationId === id) resetChat();
            await refreshConversations();
        } catch (err) { toast(err.message, 'error'); }
    }

    function resetChat() {
        state.conversationId = '';
        state.attachments = [];
        state.activeMessageId = '';
        try { localStorage.removeItem('caos-assistant-conv'); } catch (err) { /* ignore */ }
        const stream = qs('#chatStream');
        if (stream) {
            stream.innerHTML = '';
            stream.appendChild(buildEmptyState());
        }
        renderConversations();
        renderAttachments();
        refreshContextBadge();
        closeContextModal();
        updateSendState();
    }

    // ------------------------------------------------------------------
    // 消息渲染
    // ------------------------------------------------------------------
    function buildEmptyState() {
        const wrapper = document.createElement('div');
        wrapper.className = 'chat-empty';
        wrapper.id = 'chatEmpty';
        wrapper.innerHTML = `
            <div class="empty-orb"><i class="fas fa-robot"></i></div>
            <h2>内置 Agent 已就绪</h2>
            <p>它直接连着本系统的工具、技能与 MCP：既能查考勤、设备、日志，也能在确认后改配置、触发同步、维护人脸库。</p>
            <div class="suggest-grid">
                <button class="suggest-chip" data-prompt="汇总最近 7 天的考勤情况，按日期列出出勤、迟到和拒绝通行数量"><i class="fas fa-chart-column"></i>汇总最近 7 天考勤</button>
                <button class="suggest-chip" data-prompt="现在有哪些设备离线？列出设备 ID 和最后心跳时间"><i class="fas fa-tower-broadcast"></i>检查设备在线状态</button>
                <button class="suggest-chip" data-prompt="今天有哪些人被拒绝通行？按人员汇总，并说明可能原因"><i class="fas fa-user-shield"></i>排查拒绝通行</button>
                <button class="suggest-chip" data-prompt="把数据同步间隔改成 60 秒"><i class="fas fa-sliders"></i>调整同步间隔</button>
            </div>`;
        wrapper.querySelectorAll('.suggest-chip').forEach((chip) => {
            chip.addEventListener('click', () => {
                const input = qs('#chatInput');
                input.value = chip.dataset.prompt || '';
                input.focus();
                autoGrow(input);
            });
        });
        return wrapper;
    }

    function ensureStreamReady() {
        const stream = qs('#chatStream');
        const empty = qs('#chatEmpty');
        if (empty) empty.remove();
        return stream;
    }

    function scrollToBottom(force) {
        const stream = qs('#chatStream');
        if (!stream) return;
        const nearBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 140;
        if (force || nearBottom) stream.scrollTop = stream.scrollHeight;
    }

    function buildUserMessage(content, attachments) {
        const node = document.createElement('div');
        node.className = 'msg user';
        const chips = (attachments || []).map((item) => {
            if (item.kind === 'image') {
                return `<a class="attach-chip" href="${esc(item.preview_url || '#')}" target="_blank" rel="noopener">
                    <img src="${esc(item.preview_url || '')}" alt="">
                    <span class="name">${esc(item.name)}</span></a>`;
            }
            return `<span class="attach-chip"><i class="fas fa-file-lines"></i><span class="name">${esc(item.name)}</span></span>`;
        }).join('');
        node.innerHTML = `
            <div class="msg-avatar"><i class="fas fa-user"></i></div>
            <div class="msg-body">
                <div class="msg-meta"><strong>${esc((state.boot && state.boot.user) || '我')}</strong></div>
                <div class="msg-bubble">
                    <div class="msg-text">${esc(content)}</div>
                    ${chips ? `<div class="tool-stack">${chips}</div>` : ''}
                </div>
            </div>`;
        return node;
    }

    function buildAssistantMessage(messageId, meta) {
        const node = document.createElement('div');
        node.className = 'msg assistant';
        node.dataset.id = messageId || '';
        const info = meta || {};
        node.innerHTML = `
            <div class="msg-avatar"><i class="fas fa-robot"></i></div>
            <div class="msg-body">
                <div class="msg-meta">
                    <strong>Caos Agent</strong>
                    <span>${esc(info.provider_name || '')}</span>
                    <span>${esc(info.model || '')}</span>
                </div>
                <div class="msg-bubble">
                    <div class="msg-text typing-caret"></div>
                    <div class="tool-stack"></div>
                    <div class="pending-stack"></div>
                </div>
            </div>`;
        return node;
    }

    function renderToolCard(messageNode, ev) {
        const stack = qs('.tool-stack', messageNode);
        if (!stack) return null;
        const card = document.createElement('details');
        card.className = 'tool-card';
        card.dataset.tool = ev.name || '';
        card.innerHTML = `
            <summary>
                <span class="tool-ico"><i class="fas fa-screwdriver-wrench"></i></span>
                <span class="tool-name">${esc(ev.label || ev.name || '工具')}</span>
                <span class="tool-status is-run"><span class="dot"></span>执行中</span>
            </summary>
            <div class="tool-detail"></div>`;
        stack.appendChild(card);
        return card;
    }

    function updateToolCard(card, ev) {
        if (!card) return;
        const status = qs('.tool-status', card);
        const detail = qs('.tool-detail', card);
        const ok = ev.status === 'ok';
        const rejected = ev.status === 'rejected';
        status.className = `tool-status ${ok ? 'is-ok' : (rejected ? '' : 'is-error')}`;
        status.innerHTML = `<span class="dot"></span>${ok ? '完成' : (rejected ? '已拒绝' : '失败')}${ev.duration_ms ? ` · ${ev.duration_ms}ms` : ''}`;
        const lines = [];
        if (ev.arguments) lines.push(`参数：${JSON.stringify(ev.arguments, null, 2)}`);
        if (ev.preview) lines.push(`结果：${ev.preview}`);
        if (ev.error) lines.push(`错误：${ev.error}`);
        detail.textContent = lines.join('\n\n');
    }

    function renderPendingCard(messageNode, messageId, calls, content) {
        const stack = qs('.pending-stack', messageNode);
        if (!stack) return;
        const items = (calls || []).map((call) => `
            <div class="pending-item">
                <code>${esc(call.display || call.name)}</code>
                <div>${esc(call.hint || '')}</div>
                <div><code>${esc(call.arguments || '')}</code></div>
            </div>`).join('');
        stack.innerHTML = `
            <div class="pending-card">
                <div class="pending-head"><i class="fas fa-triangle-exclamation"></i>需要你确认的高风险操作</div>
                <div class="pending-list">${items}</div>
                <div class="pending-hint">确认后才会真正执行，并写入管理员审计日志。</div>
                <div class="pending-actions">
                    <button class="btn btn-primary btn-sm" data-confirm="1">批准执行</button>
                    <button class="btn btn-ghost btn-sm" data-confirm="0">拒绝</button>
                </div>
            </div>`;
        stack.querySelectorAll('[data-confirm]').forEach((button) => {
            button.addEventListener('click', async () => {
                const approve = button.dataset.confirm === '1';
                stack.innerHTML = '';
                await resume(messageId, approve, messageNode, content);
            });
        });
    }

    function setMessageActions(messageId, node, kind, content) {
        const body = qs('.msg-body', node);
        if (!body) return;
        const old = qs('.msg-actions', body);
        if (old) old.remove();
        if (!kind) return;
        const bar = document.createElement('div');
        bar.className = `msg-actions msg-actions-${kind}`;
        const label = kind === 'interrupted' ? '已中断' : '生成失败';
        const buttonLabel = kind === 'interrupted' ? '继续' : '重试';
        const icon = kind === 'interrupted' ? 'fa-circle-pause' : 'fa-circle-exclamation';
        bar.innerHTML = `
            <span class="msg-state"><i class="fas ${icon}"></i>${label}</span>
            <button type="button" class="msg-continue"><i class="fas fa-play"></i>${buttonLabel}</button>`;
        body.appendChild(bar);
        qs('.msg-continue', bar).addEventListener('click', () => {
            continueMessage(messageId, node, content);
        });
    }

    function clearMessageError(node) {
        const bubble = qs('.msg-bubble', node);
        if (!bubble) return;
        bubble.classList.remove('is-error');
        bubble.querySelectorAll('.msg-error-detail').forEach((item) => item.remove());
        bubble.querySelectorAll('.pending-stack').forEach((item) => { item.innerHTML = ''; });
    }

    async function continueMessage(messageId, node, currentText) {
        if (!messageId || !state.conversationId) return;
        if (state.streaming) {
            toast('当前有回答正在生成，请先等待或停止');
            return;
        }
        clearMessageError(node);
        setMessageActions(messageId, node, '', '');
        const textNode = qs('.msg-text', node);
        if (textNode) {
            if (!currentText) {
                textNode.textContent = '';
            }
            textNode.classList.add('typing-caret');
            // 续写时先回到纯文本模式，增量到达后再逐步显示
            if (currentText) textNode.textContent = currentText;
            textNode.classList.remove('is-rendered');
        }
        state.activeMessageId = messageId;
        state.cancelRequested = false;
        setStreaming(true);
        const ctx = {
            node, text: currentText || '', messageId,
            conversationId: state.conversationId, lastCard: null, title: '', continued: true,
        };
        try {
            await streamRequest('/api/assistant/chat/continue', {
                conversation_id: state.conversationId,
                message_id: messageId,
            }, (event, data) => handleStreamEvent(event, data, ctx));
        } catch (err) {
            if (err.name === 'AbortError') {
                finishAborted(ctx);
                return;
            }
            toast(err.message, 'error');
            const textEl = qs('.msg-text', node);
            if (textEl) textEl.classList.remove('typing-caret');
            setMessageActions(messageId, node, 'error', ctx.text || currentText || '');
            setStreaming(false);
        } finally {
            setStreaming(false);
            await refreshConversations();
            refreshContextBadge();
            if (!qs('#contextModal').hidden) loadContext();
        }
    }

    function renderHistoryMessage(message) {
        if (message.role === 'user') {
            return buildUserMessage(message.content, message.meta.attachments || []);
        }
        const node = buildAssistantMessage(message.id, message.meta);
        const text = qs('.msg-text', node);
        text.classList.remove('typing-caret');
        if (message.html) {
            text.classList.add('is-rendered');
            text.innerHTML = message.html;
        } else {
            text.textContent = message.content || '';
        }
        const stack = qs('.tool-stack', node);
        (message.meta.tool_results || []).forEach((result) => {
            const card = document.createElement('details');
            card.className = 'tool-card';
            const ok = result.status === 'ok';
            card.innerHTML = `
                <summary>
                    <span class="tool-ico"><i class="fas fa-screwdriver-wrench"></i></span>
                    <span class="tool-name">${esc(result.name || '工具')}</span>
                    <span class="tool-status ${ok ? 'is-ok' : 'is-error'}"><span class="dot"></span>${ok ? '完成' : (result.status === 'rejected' ? '已拒绝' : '失败')}</span>
                </summary>
                <div class="tool-detail">${esc(result.preview || '')}</div>`;
            stack.appendChild(card);
        });
        if (message.meta.error) {
            const bubble = qs('.msg-bubble', node);
            bubble.classList.add('is-error');
            const error = document.createElement('div');
            error.className = 'tool-detail msg-error-detail';
            error.textContent = message.meta.error;
            bubble.appendChild(error);
        }
        if ((message.meta.pending || []).length) {
            renderPendingCard(node, message.id, message.meta.pending, message.content || '');
        } else if (message.meta.status === 'interrupted') {
            setMessageActions(message.id, node, 'interrupted', message.content || '');
        } else if (message.meta.status === 'error') {
            setMessageActions(message.id, node, 'error', message.content || '');
        }
        return node;
    }

    async function openConversation(id) {
        if (state.streaming) {
            toast('当前回答还没结束，先停止再切换会话');
            return;
        }
        try {
            const data = await api(`/api/assistant/conversations/${id}/messages`);
            state.conversationId = id;
            try { localStorage.setItem('caos-assistant-conv', id); } catch (err) { /* ignore */ }
            const stream = qs('#chatStream');
            stream.innerHTML = '';
            const messages = (data && data.messages) || [];
            if (!messages.length) {
                stream.appendChild(buildEmptyState());
            } else {
                messages.forEach((message) => stream.appendChild(renderHistoryMessage(message)));
            }
            const conv = data.conversation || {};
            if (conv.provider_id) applyProvider(conv.provider_id, conv.model || '');
            renderConversations();
            refreshContextBadge();
            scrollToBottom(true);
        } catch (err) {
            toast(err.message, 'error');
        }
    }

    // ------------------------------------------------------------------
    // 上下文管理弹窗
    // ------------------------------------------------------------------
    async function openContextModal() {
        if (!state.conversationId) {
            toast('还没有会话，先发一条消息吧');
            return;
        }
        const modal = qs('#contextModal');
        if (!modal) return;
        modal.hidden = false;
        document.body.classList.add('ctx-open');
        await loadContext();
    }

    function closeContextModal() {
        const modal = qs('#contextModal');
        if (!modal || modal.hidden) return;
        modal.hidden = true;
        document.body.classList.remove('ctx-open');
    }

    async function loadContext() {
        const container = qs('#ctxList');
        if (!container) return;
        if (!state.conversationId) {
            container.innerHTML = '<div class="ctx-empty">当前没有会话</div>';
            const stats = qs('#ctxStats');
            if (stats) stats.innerHTML = '';
            return;
        }
        try {
            const data = await api(`/api/assistant/conversations/${state.conversationId}/context`);
            renderContext(data.context || {});
        } catch (err) {
            container.innerHTML = `<div class="ctx-empty">加载上下文失败：${esc(err.message)}</div>`;
        }
    }

    function formatChars(value) {
        const number = Number(value) || 0;
        if (number >= 10000) return `${(number / 10000).toFixed(1)} 万`;
        if (number >= 1000) return `${(number / 1000).toFixed(1)}k`;
        return `${number}`;
    }

    function renderContext(ctx) {
        const stats = qs('#ctxStats');
        const container = qs('#ctxList');
        if (!stats || !container) return;
        const percent = Math.min(100, Number(ctx.percent) || 0);
        const tone = percent >= 90 ? 'is-danger' : (percent >= 65 ? 'is-warn' : '');
        stats.innerHTML = `
            <div class="ctx-meter"><div class="ctx-meter-fill ${tone}" style="width:${percent}%"></div></div>
            <div class="ctx-meter-line">
                <span>当前送入模型的上下文 <b>${formatChars(ctx.active_chars)}</b> / ${formatChars(ctx.limit_chars)} 字（${percent.toFixed(percent % 1 ? 1 : 0)}%）</span>
                <span>可用消息 ${ctx.active_messages || 0} 条${ctx.trimmed_messages ? ` · 已裁剪 ${ctx.trimmed_messages} 条` : ''}</span>
            </div>
            <div class="ctx-stat-grid">
                <div class="ctx-stat"><span>会话消息</span><b>${ctx.message_count || 0}<small>条</small></b></div>
                <div class="ctx-stat"><span>我的提问</span><b>${ctx.user_count || 0}<small>条</small></b></div>
                <div class="ctx-stat"><span>Agent 回复</span><b>${ctx.assistant_count || 0}<small>条</small></b></div>
                <div class="ctx-stat"><span>消息总字数</span><b>${formatChars(ctx.total_chars)}<small>字</small></b></div>
            </div>`;
        const messages = ctx.messages || [];
        if (!messages.length) {
            container.innerHTML = '<div class="ctx-empty">这个会话还没有消息。<br>发送第一条消息后，这里会显示哪些内容被带进了模型上下文。</div>';
            return;
        }
        container.innerHTML = messages.map((message) => {
            const isUser = message.role === 'user';
            const tags = [];
            if (message.active) {
                tags.push('<span class="ctx-tag is-active"><i class="fas fa-check"></i>送入上下文</span>');
            } else {
                tags.push('<span class="ctx-tag">已裁剪 · 不送入模型</span>');
            }
            if (message.status === 'interrupted') tags.push('<span class="ctx-tag is-warn">已中断 · 可继续</span>');
            if (message.status === 'error') tags.push('<span class="ctx-tag is-danger">生成失败</span>');
            if (message.status === 'streaming') tags.push('<span class="ctx-tag is-warn">生成中</span>');
            if (message.pending) tags.push('<span class="ctx-tag is-warn">待确认</span>');
            if (message.tool_calls) tags.push(`<span class="ctx-tag">工具 ×${message.tool_calls}</span>`);
            return `
                <div class="ctx-item ${message.active ? '' : 'is-trimmed'}" data-id="${esc(message.id)}">
                    <span class="ctx-role ${isUser ? 'is-user' : 'is-assistant'}">
                        <i class="fas ${isUser ? 'fa-user' : 'fa-robot'}"></i>
                    </span>
                    <div class="ctx-main">
                        <div class="ctx-text">${esc(message.preview || '（空）') || '（空）'}</div>
                        <div class="ctx-sub">
                            <span>${isUser ? '我' : 'Agent'} · ${formatTime(message.created_at)} · ${message.chars || 0} 字</span>
                            ${tags.join('')}
                        </div>
                    </div>
                    <button type="button" class="ctx-del" data-del="${esc(message.id)}" title="删除这条消息">
                        <i class="fas fa-trash-can"></i>
                    </button>
                </div>`;
        }).join('');
        container.querySelectorAll('[data-del]').forEach((button) => {
            button.addEventListener('click', () => deleteContextMessage(button.dataset.del));
        });
    }

    async function waitStreamingStopped(maxMs) {
        const started = Date.now();
        while (state.streaming && Date.now() - started < maxMs) {
            await new Promise((resolve) => setTimeout(resolve, 80));
        }
        if (state.streaming && state.abort) {
            try { state.abort.abort(); } catch (err) { /* ignore */ }
            await new Promise((resolve) => setTimeout(resolve, 150));
        }
    }

    async function deleteContextMessage(messageId) {
        if (!state.conversationId) return;
        try {
            if (state.streaming) {
                await stopStreaming();
                await waitStreamingStopped(2600);
            }
            await api(`/api/assistant/messages/${messageId}`, { method: 'DELETE' });
            toast('已删除该条消息');
            await refreshConversations();
            await openConversation(state.conversationId);
            await refreshContextBadge();
            if (!qs('#contextModal').hidden) await loadContext();
        } catch (err) {
            toast(err.message, 'error');
        }
    }

    async function clearContext() {
        if (!state.conversationId) return;
        if (!window.confirm('清空当前会话的全部消息？清空后模型不再记得本次对话，且不可恢复。')) return;
        try {
            if (state.streaming) {
                await stopStreaming();
                await waitStreamingStopped(2600);
            }
            await api(`/api/assistant/conversations/${state.conversationId}/messages`, { method: 'DELETE' });
            toast('上下文已清空');
            closeContextModal();
            await refreshConversations();
            await openConversation(state.conversationId);
            refreshContextBadge();
        } catch (err) {
            toast(err.message, 'error');
        }
    }

    function bindContextModal() {
        const modal = qs('#contextModal');
        if (!modal) return;
        qs('#contextBtn').addEventListener('click', openContextModal);
        qs('#ctxClose').addEventListener('click', closeContextModal);
        modal.querySelectorAll('[data-close]').forEach((node) => node.addEventListener('click', closeContextModal));
        qs('#ctxRefresh').addEventListener('click', loadContext);
        qs('#ctxClear').addEventListener('click', clearContext);
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape' && !modal.hidden) closeContextModal();
        });
    }

    // ------------------------------------------------------------------
    // 附件
    // ------------------------------------------------------------------
    function renderAttachments() {
        const strip = qs('#attachStrip');
        if (!strip) return;
        strip.innerHTML = state.attachments.map((item) => {
            const thumb = item.kind === 'image' && item.preview_url
                ? `<img src="${esc(item.preview_url)}" alt="">` : '<i class="fas fa-file-lines"></i>';
            const uploading = item.uploading ? ' is-uploading' : '';
            return `<span class="attach-chip${uploading}" data-id="${esc(item.localId)}">
                ${thumb}<span class="name">${esc(item.name)}</span>
                ${item.uploading ? '<i class="fas fa-spinner fa-spin"></i>' : `<button class="remove" type="button" title="移除"><i class="fas fa-xmark"></i></button>`}
            </span>`;
        }).join('');
        strip.querySelectorAll('.remove').forEach((button) => {
            button.addEventListener('click', () => {
                const chip = button.closest('.attach-chip');
                state.attachments = state.attachments.filter((item) => item.localId !== chip.dataset.id);
                renderAttachments();
                updateSendState();
            });
        });
    }

    async function uploadFile(file) {
        const localId = `local-${Date.now()}-${Math.random().toString(16).slice(2)}`;
        const isImage = (file.type || '').startsWith('image/');
        const item = {
            localId, name: file.name, kind: isImage ? 'image' : 'file',
            uploading: true, size: file.size,
            preview_url: isImage ? URL.createObjectURL(file) : '',
        };
        state.attachments.push(item);
        renderAttachments();
        updateSendState();
        const form = new FormData();
        form.append('file', file);
        try {
            const response = await fetch('/api/assistant/upload', { method: 'POST', body: form });
            const data = await response.json().catch(() => null);
            if (!response.ok) throw new Error((data && data.error) || '上传失败');
            const uploaded = data.upload;
            item.id = uploaded.id;
            item.name = uploaded.name;
            item.kind = uploaded.kind;
            item.preview_url = uploaded.preview_url;
            item.chars = uploaded.chars;
            item.uploading = false;
        } catch (err) {
            state.attachments = state.attachments.filter((entry) => entry.localId !== localId);
            toast(err.message, 'error');
        }
        renderAttachments();
        updateSendState();
    }

    function handleFiles(files) {
        Array.from(files || []).forEach((file) => {
            if (file.size > 12 * 1024 * 1024) {
                toast(`${file.name} 超过 12MB，已跳过`, 'error');
                return;
            }
            uploadFile(file);
        });
    }

    function bindAttachments() {
        const input = qs('#fileInput');
        qs('#attachBtn').addEventListener('click', () => input.click());
        input.addEventListener('change', () => {
            handleFiles(input.files);
            input.value = '';
        });

        const composer = qs('#composer');
        ['dragenter', 'dragover'].forEach((type) => {
            composer.addEventListener(type, (event) => {
                event.preventDefault();
                composer.classList.add('is-drag');
            });
        });
        ['dragleave', 'drop'].forEach((type) => {
            composer.addEventListener(type, (event) => {
                event.preventDefault();
                composer.classList.remove('is-drag');
            });
        });
        composer.addEventListener('drop', (event) => {
            if (event.dataTransfer && event.dataTransfer.files) {
                handleFiles(event.dataTransfer.files);
            }
        });

        const textarea = qs('#chatInput');
        textarea.addEventListener('paste', (event) => {
            const items = (event.clipboardData && event.clipboardData.items) || [];
            const files = [];
            for (const item of items) {
                if (item.kind === 'file') {
                    const file = item.getAsFile();
                    if (file) files.push(file);
                }
            }
            if (files.length) {
                event.preventDefault();
                handleFiles(files);
            }
        });
    }

    // ------------------------------------------------------------------
    // 模型选择
    // ------------------------------------------------------------------
    function providerById(id) {
        return state.providers.find((item) => item.id === id) || null;
    }

    function buildModelOptions() {
        const select = qs('#modelSelect');
        if (!select) return;
        if (!state.providers.length) {
            select.innerHTML = '<option value="">未配置模型</option>';
            select.disabled = true;
            return;
        }
        select.disabled = false;
        const options = [];
        state.providers.filter((p) => p.enabled).forEach((provider) => {
            const models = (provider.models && provider.models.length) ? provider.models : [provider.model];
            models.forEach((model) => {
                if (!model) return;
                options.push({
                    value: `${provider.id}::${model}`,
                    label: `${provider.name} · ${model}`,
                });
            });
        });
        select.innerHTML = options.map((option) =>
            `<option value="${esc(option.value)}">${esc(option.label)}</option>`).join('');
        const current = `${state.providerId}::${state.model}`;
        if (options.some((option) => option.value === current)) {
            select.value = current;
        } else if (options.length) {
            select.value = options[0].value;
            applySelectValue(select.value);
        }
    }

    function applySelectValue(value) {
        const parts = String(value || '').split('::');
        state.providerId = parts[0] || '';
        state.model = parts[1] || '';
        updateNativeMeta();
    }

    function applyProvider(providerId, model) {
        state.providerId = providerId || state.providerId;
        state.model = model || '';
        buildModelOptions();
    }

    function updateNativeMeta() {
        const meta = qs('#nativeMeta');
        if (!meta) return;
        if (!state.providers.length) {
            meta.textContent = '未配置模型';
            return;
        }
        const provider = providerById(state.providerId);
        meta.textContent = provider ? `${provider.name} · ${state.model || provider.model}` : '选择模型开始';
    }

    function bindModelSelect() {
        const select = qs('#modelSelect');
        if (!select) return;
        select.addEventListener('change', () => {
            applySelectValue(select.value);
            updateChatHeader();
            if (state.conversationId) {
                try { localStorage.setItem('caos-assistant-conv', state.conversationId); } catch (err) { /* ignore */ }
            }
        });
    }

    // ------------------------------------------------------------------
    // SSE 对话
    // ------------------------------------------------------------------
    function parseSSEChunk(chunk) {
        let event = 'message';
        let data = '';
        chunk.split('\n').forEach((line) => {
            if (line.startsWith('event:')) event = line.slice(6).trim();
            else if (line.startsWith('data:')) data += line.slice(5).trim();
        });
        if (!data) return null;
        try { return { event, data: JSON.parse(data) }; } catch (err) { return null; }
    }

    async function streamRequest(url, body, onEvent) {
        const controller = new AbortController();
        state.abort = controller;
        try {
            let response;
            try {
                response = await fetch(url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                    signal: controller.signal,
                });
            } catch (err) {
                if (err && err.name === 'AbortError') throw err;
                throw new Error('无法连接服务，请确认后台仍在运行');
            }
            if (!response.ok) {
                let message = `请求失败（HTTP ${response.status}）`;
                try {
                    const data = await response.json();
                    if (data && data.error) message = data.error;
                } catch (err) { /* ignore */ }
                throw new Error(message);
            }
            const reader = response.body.getReader();
            const decoder = new TextDecoder('utf-8');
            let buffer = '';
            while (true) {
                const { done, value } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                let index;
                while ((index = buffer.indexOf('\n\n')) >= 0) {
                    const chunk = buffer.slice(0, index);
                    buffer = buffer.slice(index + 2);
                    const parsed = parseSSEChunk(chunk);
                    if (parsed) onEvent(parsed.event, parsed.data);
                }
            }
            buffer += decoder.decode();
            if (buffer.trim()) {
                const parsed = parseSSEChunk(buffer);
                if (parsed) onEvent(parsed.event, parsed.data);
            }
        } finally {
            if (state.abort === controller) state.abort = null;
        }
    }

    function setStreaming(flag) {
        state.streaming = flag;
        if (!flag) {
            state.activeMessageId = '';
            if (state.cancelTimer) {
                clearTimeout(state.cancelTimer);
                state.cancelTimer = null;
            }
            scheduleMiniRefresh(120);
        }
        const button = qs('#sendBtn');
        if (!button) return;
        button.classList.toggle('is-stop', flag);
        button.classList.remove('is-stopping');
        button.innerHTML = flag
            ? '<i class="fas fa-stop"></i>'
            : '<i class="fas fa-paper-plane"></i>';
        updateSendState();
    }

    function updateSendState() {
        const button = qs('#sendBtn');
        const textarea = qs('#chatInput');
        if (!button || !textarea) return;
        // 发送按钮始终保持可点击（不再用 disabled 让鼠标变成禁止符号）
        button.disabled = false;
        if (state.streaming) {
            button.classList.remove('is-idle');
            button.title = '停止生成';
            return;
        }
        const hasText = textarea.value.trim().length > 0;
        const uploading = state.attachments.some((item) => item.uploading);
        const idle = (!hasText && !state.attachments.length) || uploading;
        button.classList.toggle('is-idle', idle);
        button.title = idle ? (uploading ? '附件上传中…' : '输入内容后发送') : '发送';
    }

    function showBanner(message, link) {
        const banner = qs('#chatBanner');
        if (!banner) return;
        if (!message) {
            banner.hidden = true;
            banner.innerHTML = '';
            return;
        }
        banner.hidden = false;
        banner.innerHTML = link
            ? `${esc(message)} <a href="${esc(link)}">去配置 →</a>`
            : esc(message);
    }

    function handleStreamEvent(event, data, ctx) {
        if (event === 'meta') {
            ctx.messageId = data.message_id;
            ctx.conversationId = data.conversation_id;
            state.activeMessageId = data.message_id || '';
            if (ctx.node) ctx.node.dataset.id = data.message_id || '';
            if (data.continued) {
                clearMessageError(ctx.node);
                setMessageActions(data.message_id, ctx.node, '', '');
            }
            if (data.provider && data.provider.name) {
                const meta = qs('.msg-meta', ctx.node);
                if (meta) {
                    const spans = meta.querySelectorAll('span');
                    if (spans[0]) spans[0].textContent = data.provider.name;
                    if (spans[1]) spans[1].textContent = data.model || '';
                }
            }
            return;
        }
        if (event === 'delta') {
            ctx.text += data.text || '';
            const node = qs('.msg-text', ctx.node);
            if (node) node.textContent = ctx.text;
            scrollToBottom();
            return;
        }
        if (event === 'tool_start') {
            const card = renderToolCard(ctx.node, data);
            ctx.lastCard = card;
            scrollToBottom();
            return;
        }
        if (event === 'tool') {
            updateToolCard(ctx.lastCard, data);
            scrollToBottom();
            return;
        }
        if (event === 'pending') {
            ctx.text = data.content || ctx.text;
            const node = qs('.msg-text', ctx.node);
            if (node) {
                node.classList.remove('typing-caret');
                if (data.html) {
                    node.classList.add('is-rendered');
                    node.innerHTML = data.html;
                } else {
                    node.textContent = ctx.text;
                }
            }
            renderPendingCard(ctx.node, data.message_id || ctx.messageId, data.calls || [], ctx.text);
            setStreaming(false);
            toast('有一个高风险操作等待你确认');
            scrollToBottom(true);
            return;
        }
        if (event === 'cancelled') {
            const text = data.content != null ? data.content : ctx.text;
            ctx.text = text;
            const node = qs('.msg-text', ctx.node);
            if (node) {
                node.classList.remove('typing-caret');
                if (data.html) {
                    node.classList.add('is-rendered');
                    node.innerHTML = data.html;
                } else {
                    node.textContent = text;
                }
            }
            const messageId = data.message_id || ctx.messageId;
            if (messageId) setMessageActions(messageId, ctx.node, 'interrupted', text);
            ctx.finished = true;
            setStreaming(false);
            toast(data.reason === 'disconnected' ? '连接已断开，可点击“继续”接着写' : '已停止生成，可点击“继续”接着写');
            scrollToBottom();
            return;
        }
        if (event === 'done') {
            ctx.text = data.content != null ? data.content : ctx.text;
            const node = qs('.msg-text', ctx.node);
            if (node) {
                node.classList.remove('typing-caret');
                if (data.html) {
                    node.classList.add('is-rendered');
                    node.innerHTML = data.html;
                } else {
                    node.textContent = ctx.text;
                }
            }
            clearMessageError(ctx.node);
            setMessageActions(data.message_id || ctx.messageId, ctx.node, '', '');
            if (data.title) ctx.title = data.title;
            ctx.finished = true;
            setStreaming(false);
            scrollToBottom();
            return;
        }
        if (event === 'error') {
            const bubble = qs('.msg-bubble', ctx.node);
            if (bubble) {
                bubble.classList.add('is-error');
                const error = document.createElement('div');
                error.className = 'tool-detail msg-error-detail';
                error.textContent = data.message || '生成失败';
                bubble.appendChild(error);
            }
            const node = qs('.msg-text', ctx.node);
            if (node) node.classList.remove('typing-caret');
            const messageId = data.message_id || ctx.messageId;
            if (messageId) setMessageActions(messageId, ctx.node, 'error', ctx.text || '');
            setStreaming(false);
            toast(data.message || '生成失败', 'error');
        }
    }

    function finishAborted(ctx) {
        const textNode = qs('.msg-text', ctx.node);
        if (textNode) textNode.classList.remove('typing-caret');
        const messageId = ctx.messageId || state.activeMessageId;
        if (messageId) setMessageActions(messageId, ctx.node, 'interrupted', ctx.text || '');
        setStreaming(false);
        toast('已停止生成，可点击“继续”接着写');
    }

    async function stopStreaming() {
        if (!state.streaming || state.cancelRequested) return;
        state.cancelRequested = true;
        const messageId = state.activeMessageId || '';
        const conversationId = state.conversationId || '';
        const button = qs('#sendBtn');
        if (button) button.classList.add('is-stopping');
        try {
            await fetch('/api/assistant/chat/cancel', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message_id: messageId, conversation_id: conversationId }),
            });
        } catch (err) { /* ignore */ }
        // 服务端落库后会推送 cancelled 事件并结束；超时仍未结束再强制断开连接
        if (state.cancelTimer) clearTimeout(state.cancelTimer);
        state.cancelTimer = setTimeout(() => {
            if (state.streaming && state.abort) {
                try { state.abort.abort(); } catch (err) { /* ignore */ }
            }
        }, 2500);
    }

    async function sendMessage() {
        if (state.streaming) return;
        const textarea = qs('#chatInput');
        const text = textarea.value.trim();
        const uploading = state.attachments.some((item) => item.uploading);
        if (uploading) {
            toast('附件还在上传，稍等一下');
            return;
        }
        if (!text && !state.attachments.length) {
            toast('先输入内容或添加附件');
            textarea.focus();
            return;
        }
        if (!state.providers.length) {
            showBanner('还没有可用的模型提供商，请先添加一个。', (state.boot && state.boot.settings_url) || '/settings/assistant');
            toast('还没有可用的模型提供商', 'error');
            return;
        }

        if (!state.conversationId) {
            try {
                await createConversation();
            } catch (err) {
                toast(err.message, 'error');
                return;
            }
        }

        const attachments = state.attachments.map((item) => ({
            id: item.id, name: item.name, kind: item.kind, preview_url: item.preview_url,
        }));
        const stream = ensureStreamReady();
        stream.appendChild(buildUserMessage(text, attachments));
        const node = buildAssistantMessage('', { provider_name: '', model: state.model });
        stream.appendChild(node);
        scrollToBottom(true);

        textarea.value = '';
        autoGrow(textarea);
        state.attachments = [];
        state.activeMessageId = '';
        state.cancelRequested = false;
        renderAttachments();
        setStreaming(true);

        const ctx = {
            node, text: '', messageId: '', conversationId: state.conversationId,
            lastCard: null, title: '', finished: false,
        };
        try {
            await streamRequest('/api/assistant/chat', {
                conversation_id: state.conversationId,
                text,
                attachments: attachments.filter((item) => item.id).map((item) => item.id),
                provider_id: state.providerId,
                model: state.model,
            }, (event, data) => handleStreamEvent(event, data, ctx));
        } catch (err) {
            if (err.name === 'AbortError') {
                finishAborted(ctx);
                return;
            }
            const textNode = qs('.msg-text', node);
            if (textNode) textNode.classList.remove('typing-caret');
            const bubble = qs('.msg-bubble', node);
            if (bubble) {
                bubble.classList.add('is-error');
                const detail = document.createElement('div');
                detail.className = 'tool-detail msg-error-detail';
                detail.textContent = err.message || '请求失败';
                bubble.appendChild(detail);
            }
            if (ctx.messageId) setMessageActions(ctx.messageId, node, 'error', ctx.text || '');
            toast(err.message, 'error');
            setStreaming(false);
        } finally {
            setStreaming(false);
            await refreshConversations();
            refreshContextBadge();
            const modal = qs('#contextModal');
            if (modal && !modal.hidden) loadContext();
        }
    }

    async function resume(messageId, approve, messageNode, content) {
        if (state.streaming) return;
        clearMessageError(messageNode);
        setMessageActions(messageId, messageNode, '', '');
        state.activeMessageId = messageId;
        state.cancelRequested = false;
        setStreaming(true);
        const ctx = {
            node: messageNode, text: content || '', messageId,
            conversationId: state.conversationId, lastCard: null, title: '', finished: false,
        };
        try {
            await streamRequest('/api/assistant/chat/resume', {
                conversation_id: state.conversationId,
                message_id: messageId,
                approve,
            }, (event, data) => handleStreamEvent(event, data, ctx));
        } catch (err) {
            if (err.name === 'AbortError') {
                finishAborted(ctx);
                return;
            }
            toast(err.message, 'error');
            const textNode = qs('.msg-text', messageNode);
            if (textNode) textNode.classList.remove('typing-caret');
            setMessageActions(messageId, messageNode, 'error', ctx.text || content || '');
        } finally {
            setStreaming(false);
            await refreshConversations();
            refreshContextBadge();
        }
    }

    // ------------------------------------------------------------------
    // 输入区
    // ------------------------------------------------------------------
    function autoGrow(textarea) {
        textarea.style.height = 'auto';
        textarea.style.height = `${Math.min(textarea.scrollHeight, 168)}px`;
    }

    function bindComposer() {
        const form = qs('#composer');
        const textarea = qs('#chatInput');
        textarea.addEventListener('input', () => {
            autoGrow(textarea);
            updateSendState();
        });
        textarea.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
                event.preventDefault();
                sendMessage();
            }
        });
        form.addEventListener('submit', (event) => {
            event.preventDefault();
            if (state.streaming) {
                stopStreaming();
                return;
            }
            sendMessage();
        });
        qs('#newConversation').addEventListener('click', () => {
            if (state.streaming) {
                toast('先停止当前回答再新建会话');
                return;
            }
            resetChat();
        });
    }

    function bindConversationSearch() {
        const input = qs('#convSearch');
        if (!input) return;
        input.addEventListener('input', () => {
            state.searchQuery = input.value || '';
            renderConversations();
        });
    }

    // ------------------------------------------------------------------
    // 当前对话缩略导航（minimap）：右侧轮播转盘
    // - 只渲染当前消息附近的一段标记，其余随当前消息切换滑入/滑出
    // - 当前消息最大最亮，离当前越远越小越暗，超过范围完全淡出
    // ------------------------------------------------------------------
    let miniItems = [];
    let miniActive = -1;
    let miniRefreshTimer = null;
    let miniScrollRaf = 0;
    const MINI_ITEM_H = 12;
    const MINI_GAP = 18;
    const MINI_PITCH = MINI_ITEM_H + MINI_GAP;
    const MINI_VISIBLE_RANGE = 7;

    function scheduleMiniRefresh(delay) {
        clearTimeout(miniRefreshTimer);
        miniRefreshTimer = setTimeout(refreshMinimap, delay == null ? 60 : delay);
    }

    function messagePreviewText(node) {
        const textNode = qs('.msg-text', node);
        let text = (textNode ? (textNode.innerText || textNode.textContent) : '') || '';
        text = text.replace(/\s+/g, ' ').trim();
        if (!text) {
            const pending = qs('.pending-head', node);
            const error = qs('.msg-error-detail', node);
            const tool = qs('.tool-card .tool-name', node);
            if (pending) text = '需要确认：' + pending.textContent.trim();
            else if (error) text = '生成失败：' + error.textContent.trim();
            else if (tool) text = '工具调用：' + tool.textContent.trim();
            else text = node.classList.contains('user') ? '（空消息）' : '（回答生成中…）';
        }
        const attachments = node.querySelectorAll('.attach-chip .name');
        if (attachments.length) {
            const names = Array.from(attachments).map((item) => item.textContent.trim()).filter(Boolean);
            if (names.length) text = `${text} [附件：${names.join('、')}]`;
        }
        return text;
    }

    function hideMiniHover() {
        const hover = qs('#miniHover');
        if (hover) hover.hidden = true;
    }

    function showMiniHover(index, button) {
        const hover = qs('#miniHover');
        const minimap = qs('#chatMinimap');
        const item = miniItems[index];
        if (!hover || !minimap || !item) return;
        const preview = messagePreviewText(item.node);
        const roleLabel = item.isUser ? '我' : 'Agent';
        hover.innerHTML = `
            <div class="mini-hover-head">
                <span class="mini-hover-role ${item.isUser ? 'is-user' : 'is-assistant'}">
                    <i class="fas ${item.isUser ? 'fa-user' : 'fa-robot'}"></i>${roleLabel}
                </span>
                <span>第 ${index + 1} / ${miniItems.length} 条</span>
            </div>
            <p class="mini-hover-text">${esc(preview.slice(0, 260) || '（无内容）')}</p>`;
        hover.hidden = false;
        const mapRect = minimap.getBoundingClientRect();
        const btnRect = button.getBoundingClientRect();
        let top = btnRect.top - mapRect.top - 8;
        const maxTop = Math.max(4, minimap.clientHeight - hover.offsetHeight - 4);
        top = Math.max(4, Math.min(top, maxTop));
        hover.style.top = `${top}px`;
    }

    function scrollToMiniItem(index) {
        const stream = qs('#chatStream');
        const item = miniItems[index];
        if (!stream || !item) return;
        const streamRect = stream.getBoundingClientRect();
        const nodeRect = item.node.getBoundingClientRect();
        const top = stream.scrollTop + (nodeRect.top - streamRect.top) - 14;
        stream.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
        setMiniActive(index, true);
    }

    function applyMiniCarousel(active) {
        const track = qs('#miniTrack');
        const reel = qs('#miniReel');
        if (!track || !reel || !miniItems.length) return;
        miniItems.forEach((item, idx) => {
            const dist = Math.abs(idx - active);
            const hidden = dist > MINI_VISIBLE_RANGE;
            const scale = hidden ? 0.3 : (dist === 0 ? 1.45 : Math.max(0.32, 0.95 - (dist - 1) * 0.11));
            const opacity = hidden ? 0 : (dist === 0 ? 1 : Math.max(0.08, 0.86 - (dist - 1) * 0.13));
            item.button.style.setProperty('--mini-scale', scale.toFixed(2));
            item.button.style.setProperty('--mini-op', opacity.toFixed(2));
            item.button.style.pointerEvents = hidden ? 'none' : '';
            item.button.tabIndex = hidden ? -1 : 0;
            item.button.setAttribute('aria-hidden', hidden ? 'true' : 'false');
            item.button.classList.toggle('is-active', idx === active);
        });
        const center = track.clientHeight / 2;
        const offset = center - (active * MINI_PITCH + MINI_ITEM_H / 2);
        reel.style.transform = `translateY(${offset}px)`;
    }

    function setMiniActive(index, force) {
        if (!miniItems.length) return;
        const safe = Math.max(0, Math.min(index, miniItems.length - 1));
        if (!force && safe === miniActive) return;
        miniActive = safe;
        applyMiniCarousel(safe);
    }

    function syncMiniActive() {
        const stream = qs('#chatStream');
        if (!stream || !miniItems.length) return;
        const rect = stream.getBoundingClientRect();
        const line = rect.top + Math.min(150, rect.height * 0.34);
        let active = 0;
        for (let i = 0; i < miniItems.length; i += 1) {
            const nodeRect = miniItems[i].node.getBoundingClientRect();
            if (nodeRect.top <= line) active = i;
            else break;
        }
        setMiniActive(active, false);
    }

    function refreshMinimap() {
        const stream = qs('#chatStream');
        const minimap = qs('#chatMinimap');
        const track = qs('#miniTrack');
        const reel = qs('#miniReel');
        if (!stream || !minimap || !track || !reel) return;
        const stage = minimap.closest('.chat-stage');
        const nodes = Array.from(stream.querySelectorAll('.msg'));
        if (!nodes.length) {
            reel.innerHTML = '';
            minimap.hidden = true;
            if (stage) stage.classList.remove('has-minimap');
            miniItems = [];
            miniActive = -1;
            hideMiniHover();
            return;
        }
        minimap.hidden = false;
        if (stage) stage.classList.add('has-minimap');
        reel.classList.add('is-instant');
        const fragment = document.createDocumentFragment();
        miniItems = nodes.map((node, index) => {
            const isUser = node.classList.contains('user');
            const button = document.createElement('button');
            button.type = 'button';
            button.className = `mini-mark ${isUser ? 'is-user' : 'is-assistant'}`;
            button.dataset.index = String(index);
            button.setAttribute('aria-label', `第 ${index + 1} 条消息`);
            fragment.appendChild(button);
            return { node, button, isUser };
        });
        reel.innerHTML = '';
        reel.appendChild(fragment);
        miniActive = -1;
        syncMiniActive();
        requestAnimationFrame(() => reel.classList.remove('is-instant'));
    }

    function bindMinimap() {
        const stream = qs('#chatStream');
        const minimap = qs('#chatMinimap');
        const track = qs('#miniTrack');
        if (!stream || !minimap || !track) return;

        stream.addEventListener('scroll', () => {
            if (miniScrollRaf) return;
            miniScrollRaf = requestAnimationFrame(() => {
                miniScrollRaf = 0;
                syncMiniActive();
            });
        }, { passive: true });

        track.addEventListener('click', (event) => {
            const button = event.target.closest('.mini-mark');
            if (!button) return;
            scrollToMiniItem(Number(button.dataset.index));
        });
        track.addEventListener('mouseover', (event) => {
            const button = event.target.closest('.mini-mark');
            if (!button) return;
            showMiniHover(Number(button.dataset.index), button);
        });
        track.addEventListener('focusin', (event) => {
            const button = event.target.closest('.mini-mark');
            if (!button) return;
            showMiniHover(Number(button.dataset.index), button);
        });
        minimap.addEventListener('mouseleave', hideMiniHover);

        // 在缩略导航上滚动滚轮：直接带动对话滚动，轮播转盘随当前消息旋转
        minimap.addEventListener('wheel', (event) => {
            if (!miniItems.length) return;
            event.preventDefault();
            hideMiniHover();
            const delta = event.deltaMode === 1 ? event.deltaY * 32 : event.deltaY;
            stream.scrollTo({ top: stream.scrollTop + delta * 1.6, behavior: 'instant' });
        }, { passive: false });

        const observer = new MutationObserver(() => scheduleMiniRefresh(60));
        observer.observe(stream, { childList: true });
        window.addEventListener('resize', () => scheduleMiniRefresh(100));
        scheduleMiniRefresh(0);
    }

    // ------------------------------------------------------------------
    // 启动
    // ------------------------------------------------------------------
    async function init() {
        el.stream = qs('#chatStream');
        bindPanelSwitches();
        bindDifyReload();
        bindComposer();
        bindAttachments();
        bindModelSelect();
        bindContextModal();
        bindConversationSearch();
        bindMinimap();

        let savedPanel = 'native';
        try { savedPanel = localStorage.getItem('caos-assistant-panel') || 'native'; } catch (err) { /* ignore */ }
        setPanel(['native', 'dify', 'none'].includes(savedPanel) ? savedPanel : 'native', true);

        try {
            const boot = await api('/api/assistant/bootstrap');
            state.boot = boot;
            state.providers = (boot.providers || []).filter((item) => item.enabled);
            state.conversations = boot.conversations || [];
            const defaultId = boot.default_provider || (state.providers[0] && state.providers[0].id) || '';
            const provider = providerById(defaultId) || state.providers[0] || null;
            state.providerId = provider ? provider.id : '';
            state.model = provider ? provider.model : '';
            buildModelOptions();
            updateNativeMeta();

            const count = (boot.tools && boot.tools.total) || 0;
            const mcp = (boot.tools && boot.tools.mcp) || 0;
            const web = (boot.tools && boot.tools.web) || 0;
            const toolCount = qs('#toolCount');
            if (toolCount) {
                const extra = [];
                if (mcp) extra.push(`MCP ${mcp}`);
                if (web) extra.push(`联网 ${web}`);
                toolCount.textContent = extra.length ? `${count}（含 ${extra.join('、')}）` : `${count}`;
            }
            const difyName = qs('#difyName');
            if (difyName && boot.dify && boot.dify.title) difyName.textContent = boot.dify.title;

            renderConversations();
            if (!state.providers.length) {
                showBanner('还没有可用的模型提供商，配置后才能开始对话。', boot.settings_url);
            }

            let last = '';
            try { last = localStorage.getItem('caos-assistant-conv') || ''; } catch (err) { /* ignore */ }
            if (boot.dify && boot.dify.enabled && savedPanel === 'dify') mountDify();
            if (last && state.conversations.some((conv) => conv.id === last)) {
                await openConversation(last);
            } else if (state.conversations.length) {
                await openConversation(state.conversations[0].id);
            } else {
                state.conversationId = '';
                // 模板里已经渲染了一份空态；这里先移除，避免首屏出现上下两份一样的欢迎界面
                el.stream.querySelectorAll('.chat-empty').forEach((node) => node.remove());
                const empty = buildEmptyState();
                empty.id = 'chatEmpty';
                el.stream.appendChild(empty);
            }
        } catch (err) {
            showBanner(`加载助手配置失败：${err.message}`);
        }
        updateSendState();
        updateChatHeader();
        refreshContextBadge();
    }

    document.addEventListener('DOMContentLoaded', init);
})();