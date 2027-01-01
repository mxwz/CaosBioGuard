/* Externalized page script (strict script-src CSP compliant). */
const __DS_6d696e64 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_6d696e64(k) { return __DS_6d696e64[k] === undefined ? '' : __DS_6d696e64[k]; }
(function () {
    'use strict';
    var initial = {};
    try { initial = JSON.parse(__J_6d696e64('p0') || '{}'); } catch (e) { initial = {}; }
    var state = initial;

    var LANE_LABELS = { deliberate: '审议', archive: '归档', drop: '略过', paused: '暂停' };
    var EVENT_LABELS = {
        'auth.passed': '认证通过', 'auth.denied': '认证拒绝', 'device.online': '设备上线',
        'device.offline': '设备离线', 'device.seen': '设备心跳', 'system.unhealthy': '服务异常',
        'system.error': '错误告警', 'signal.unclassified': '未归类信号',
        'speech.requested': '请求发言', 'speech.spoken': '已发言', 'speech.live': '现场对话',
        'admin.feedback': '管理员反馈',
        'health.log_error_spike': '日志错误突增', 'health.disk_low': '磁盘空间不足',
        'agent.run.started': 'Agent 任务开始', 'agent.run.completed': 'Agent 任务完成',
        'agent.run.failed': 'Agent 任务失败',
        'qt.page.switch': '边缘页面切换', 'qt.admin.login.success': '边缘管理员登录成功',
        'qt.admin.login.failed': '边缘管理员登录失败', 'qt.admin.lock': '边缘管理员锁定',
        'qt.admin.required': '边缘要求管理员解锁', 'qt.conflict.triggered': '边缘识别到冲突'
    };
    var QT_LABELS = {
        'page.switch': '边缘页面切换', 'admin.login.success': '边缘管理员登录成功',
        'admin.login.failed': '边缘管理员登录失败', 'admin.lock': '边缘管理员锁定',
        'admin.required': '边缘要求管理员解锁', 'conflict.triggered': '边缘识别到冲突',
        'settings.changed': '边缘设置变更', 'alert.triggered': '边缘现场告警', 'enroll.completed': '边缘录入完成'
    };
    var NOTIF_STATUS_LABELS = { pending: '待确认', acked: '已确认', exhausted: '升级耗尽', deferred: '静默延迟' };
    var LIVE_STATUS_LABELS = { active: '对话中', ended: '已结束', handed_off: '已交回管理员', expired: '超时结束', failed: '失败' };
    var LIVE_END_LABELS = { timeout: '超时', max_turns: '达到轮次上限', admin_stopped: '管理员结束',
        paused: '急停中止', privilege_revoked: '管理员权限已收回',
        person_claimed_authorized: '现场人员自称授权人员', emergency_or_help_request: '现场求助/紧急情况',
        speak_failed: '播报失败', opening_failed: '开场失败' };
    var liveSessionId = null;
    var KIND_LABELS = { semantic: '语义', procedural: '程序', social: '关系', self: '自我', episodic: '情景' };
    var ACTION_LABELS = { speak: '语音播报', 'notify.admin': '通知管理员', 'speak.warn': '现场警示喊话', 'speak.live': '现场对话', 'privilege.grant': '授权管理员权限', 'privilege.revoke': '收回管理员权限' };
    var PROPOSAL_KIND_LABELS = { threshold: '阈值自适应', rule: '技能提炼规则' };
    var PROPOSAL_STATUS_LABELS = { shadow: '影子观察', promoted: '已晋升', rejected: '已拒绝', rolled_back: '已回滚' };
    var STATUS_LABELS = { done: '完成', failed: '失败', executing: '执行中', blocked: '租约占用', denied: '已拒绝', recovered: '已恢复', pending: '待批准', deferred: '静默延迟' };
    var GOAL_STATUS_LABELS = { proposed: '待批准', active: '生效中', paused: '已暂停', completed: '已完成', rejected: '已拒绝' };
    var PLAN_STATUS_LABELS = { active: '进行中', paused: '已暂停', completed: '已完成', abandoned: '已放弃' };
    var STEP_STATUS_LABELS = { pending: '待办', in_progress: '进行中', done: '完成', blocked: '阻塞' };
    var STEP_KIND_LABELS = { read_only: '只读', approval_gate: '审批门' };
    var HYP_STATUS_LABELS = { open: '开放', confirmed: '已证实', refuted: '已否定', expired: '已过期' };
    var THOUGHT_KIND_LABELS = { idle: '空闲思考', verification: '假设验证' };

    function esc(value) {
        return String(value === null || value === undefined ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }
    function fmtTs(ts) {
        if (!ts) return '—';
        var d = new Date(Number(ts) * 1000);
        if (isNaN(d.getTime())) return '—';
        function p(n) { return n < 10 ? '0' + n : '' + n; }
        return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
    }
    function eventLabel(t) {
        var key = String(t || '');
        if (EVENT_LABELS[key]) return EVENT_LABELS[key];
        if (key.indexOf('qt.') === 0) {
            var sub = key.slice(3);
            return QT_LABELS[sub] || ('边缘旁路：' + (sub || '信号'));
        }
        return key || '未知事件';
    }
    function toast(msg) {
        var el = document.getElementById('mindToast');
        el.textContent = msg;
        el.classList.add('show');
        setTimeout(function () { el.classList.remove('show'); }, 2200);
    }

    function renderStats() {
        var r = (state && state.runtime) || {};
        var s = (state && state.settings) || {};
        var p = (state && state.privileges) || {};
        var cards = [
            { k: '循环状态', v: r.running ? '运行中' : '未启动', s: r.paused ? '已暂停（只入原始事件）' : (r.enabled ? '常驻观察' : '已禁用') },
            { k: '权限级别', v: p.label || (p.level === 'admin' ? '管理员' : '普通用户'), s: p.granted ? ('已授权 · ' + (p.granted_by || 'admin') + ' · ' + fmtTs(p.granted_at).slice(5, 16)) : '默认普通用户（L0–L2）' },
            { k: '累计事件', v: r.events_total || 0, s: '近 24h ' + (r.events_24h || 0) + ' 条' },
            { k: '近 24h 审议', v: r.deliberate_24h || 0, s: '本小时 ' + (r.deliberate_hour || 0) + ' / 上限 ' + (s.max_deliberations_per_hour || 12) },
            { k: '账本记录', v: r.journal_total || 0, s: '近 24h ' + (r.journal_24h || 0) + ' 条' },
            { k: '长期记忆', v: r.memories_total || 0, s: '语义/自我等，仅复盘写入' },
            { k: '动作账本', v: r.actions_total || 0, s: '近 24h ' + (r.actions_24h || 0) + ' 次 · L1/L2/L3' },
            { k: '常设规则', v: ((state && state.rules) || []).length, s: '启用 ' + ((state && state.rules) || []).filter(function (x) { return x.enabled; }).length + ' 条' },
            { k: '影子提案', v: (((state && state.learning) || {}).proposals || []).filter(function (x) { return x.status === 'shadow'; }).length, s: '记忆冲突 ' + (((state && state.learning) || {}).conflicts || []).length + ' 条待裁决' },
            { k: '待确认通知', v: ((state && state.notifications) || []).filter(function (x) { return x.status === 'pending'; }).length, s: '最近通知 ' + (((state && state.notifications) || []).length) + ' 条 · 超时自动升级' },
            { k: '现场对话', v: ((state && state.live_sessions) || []).filter(function (x) { return x.status === 'active'; }).length, s: '最近会话 ' + (((state && state.live_sessions) || []).length) + ' 条 · 租约 + 音量快照' },
            { k: '最近复盘', v: r.last_reflection ? fmtTs(r.last_reflection.ts).slice(5, 16) : '尚未', s: r.last_reflection ? (r.last_reflection.engine === 'llm' ? '模型复盘' : '规则复盘') : '慢循环每小时一次' }
        ];
        var mx = (state && state.metrics) || {};
        var ls = mx.leases || {};
        var nt = mx.notifications || {};
        var lv = mx.live_sessions || {};
        var act = mx.actions || {};
        cards.push({
            k: '回执确认率', v: (nt.ack_rate === null || nt.ack_rate === undefined) ? '暂无' : (Math.round(nt.ack_rate * 1000) / 10 + '%'),
            s: '需回执 ' + (nt.receipt_required || 0) + ' · 已确认 ' + (nt.acked || 0) + ' · 升级 ' + (nt.escalated || 0) + ' · 延迟 ' + (nt.deferred || 0)
        });
        cards.push({
            k: '租约恢复成功率', v: (ls.restore_success_rate === null || ls.restore_success_rate === undefined) ? '暂无' : (Math.round(ls.restore_success_rate * 1000) / 10 + '%'),
            s: '恢复 ' + (ls.restore_ok || 0) + ' · 失败 ' + (ls.restore_failed || 0) + ' · 活跃 ' + (ls.active || 0) + ' · 现场对话 ' + (lv.total || 0) + '（远端 ' + (lv.remote || 0) + '）'
        });
        cards.push({
            k: '动作失败率', v: (act.failure_rate === null || act.failure_rate === undefined) ? '暂无' : (Math.round(act.failure_rate * 1000) / 10 + '%'),
            s: '动作 ' + (act.total || 0) + ' · 失败/拒绝/阻塞 ' + (act.failed || 0)
        });
        document.getElementById('mindStats').innerHTML = cards.map(function (c) {
            return '<div class="mind-stat"><div class="k">' + esc(c.k) + '</div><div class="v">' + esc(c.v) +
                '</div><div class="s">' + esc(c.s) + '</div></div>';
        }).join('');
        var btn = document.getElementById('mindPauseToggle');
        if (r.paused) {
            btn.innerHTML = '<i class="fas fa-play"></i> 恢复运行';
            btn.className = 'btn btn-primary btn-sm';
        } else {
            btn.innerHTML = '<i class="fas fa-pause"></i> 暂停（急停）';
            btn.className = 'btn btn-warning btn-sm';
        }
    }

    function renderJournal() {
        var items = (state && state.journal) || [];
        var box = document.getElementById('mindJournal');
        if (!items.length) {
            box.innerHTML = '<div class="mind-empty">还没有账本记录。同步一条认证事件，或在上方点击「刷新」。</div>';
            return;
        }
        box.innerHTML = items.map(function (j) {
            var lane = j.lane || 'archive';
            var chips = '<span class="mind-chip lane-' + esc(lane) + '">' + esc(LANE_LABELS[lane] || lane) + '</span>' +
                '<span class="mind-chip">' + esc(eventLabel(j.event_type)) + ' · ' + esc(j.node || '云端/本机') + '</span>' +
                '<span class="mind-chip">显著度 ' + Number(j.salience || 0).toFixed(2) + '</span>' +
                '<span class="mind-chip">' + (j.engine === 'llm' ? '模型审议' : '规则审议') + '</span>' +
                (j.needs_human ? '<span class="mind-chip warn">建议关注</span>' : '') +
                '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(j.ts)) + '</span>';
            var comp = j.components || {};
            var compHtml = '';
            if (lane === 'deliberate' && comp && Object.keys(comp).length) {
                compHtml = '<div class="mind-components">' + [
                    ['基线', comp.baseline_total], ['时段次数', comp.hour_count], ['重复', comp.repeats],
                    ['意外', comp.surprise], ['罕见', comp.rareness], ['风险', comp.risk],
                    ['新颖', comp.novelty], ['习惯化', comp.habituation], ['反馈', comp.feedback]
                ].filter(function (x) { return x[1] !== undefined; }).map(function (x) {
                    return '<span>' + esc(x[0]) + ' ' + esc(x[1]) + '</span>';
                }).join('') + '</div>';
            }
            var hyps = (j.hypotheses || []).map(function (h) {
                return '<li><span class="pct">' + Math.round(Number(h.confidence || 0) * 100) + '%</span> ' + esc(h.text) + '</li>';
            }).join('');
            var acts = (j.suggested_actions || []).map(function (a) {
                return '<span class="mind-act"><span class="risk">' + esc(a.risk || 'L0') + '</span>' + esc(a.action) +
                    (a.executed ? '（已执行）' : '（未执行）') + '</span>';
            }).join('');
            var fb = '';
            if (lane === 'deliberate') {
                if (j.feedback) {
                    fb = '<div class="mind-feedback"><span class="fb-done">已标记：' +
                        (j.feedback === 'important' ? '重要' : '不重要') + '</span></div>';
                } else {
                    fb = '<div class="mind-feedback">' +
                        '<button type="button" data-fb="important" data-id="' + esc(j.id) + '">重要</button>' +
                        '<button type="button" data-fb="not_important" data-id="' + esc(j.id) + '">不重要</button>' +
                        '<span style="font-size:.72rem;color:var(--muted)">反馈会调整此类事件以后的上心程度</span></div>';
                }
            }
            return '<div class="mind-item is-' + esc(lane) + '">' +
                '<div class="mind-item-top">' + chips + '</div>' +
                '<p class="mind-thought">' + esc(j.thought || '') + '</p>' +
                compHtml +
                (hyps ? '<div class="mind-subline"><b>假设</b><ul class="mind-hyps">' + hyps + '</ul></div>' : '') +
                (acts ? '<div class="mind-actions-row">' + acts + '</div>' : '') +
                fb + '</div>';
        }).join('');
    }

    function renderMemories() {
        var items = (state && state.memories) || [];
        var box = document.getElementById('mindMemories');
        if (!items.length) { box.innerHTML = '<div class="mind-empty">还没有长期记忆；慢循环复盘后会沉淀当日摘要与时段规律。</div>'; return; }
        box.innerHTML = items.map(function (m) {
            return '<div class="mind-mem"><span class="kind">' + esc(KIND_LABELS[m.kind] || m.kind) + '</span>' +
                esc(m.content) + '<div class="meta">置信度 ' + Number(m.confidence || 0).toFixed(2) +
                ' · 证据 ' + ((m.evidence || []).length) + ' 条 · ' + esc(fmtTs(m.updated_at)) + '</div></div>';
        }).join('<div style="height:1px;background:var(--border);margin:8px 0"></div>');
    }

    function renderReflections() {
        var items = (state && state.reflections) || [];
        var box = document.getElementById('mindReflections');
        if (!items.length) { box.innerHTML = '<div class="mind-empty">还没有复盘记录。</div>'; return; }
        box.innerHTML = items.map(function (r) {
            return '<div class="mind-mem">' + esc(r.content) + '<div class="meta">' + esc(fmtTs(r.ts)) +
                ' · ' + (r.engine === 'llm' ? '模型' : '规则') + ' · 新记忆 ' + (r.memories_created || 0) + ' 条</div></div>';
        }).join('<div style="height:1px;background:var(--border);margin:8px 0"></div>');
    }

    function renderVoice() {
        var v = (state && state.voice) || {};
        var box = document.getElementById('mindVoice');
        var leases = (state && state.leases) || [];
        var localStt = v.local_stt || {};
        var clone = v.voice_clone || {};
        var rows = [
            ['模型服务 TTS', v.provider_tts ? ('可用' + (v.provider_name ? '（' + v.provider_name + '）' : '')) : '未配置模型服务'],
            ['模型服务 STT', v.provider_stt ? ('可用（OpenAI 兼容 /audio/transcriptions' + (v.provider_name ? ' · ' + v.provider_name : '') + '）') : '未配置模型服务（失败时降级本地 STT）'],
            ['本地 STT 降级', 'faster-whisper ' + (localStt.faster_whisper ? ('✓（模型 ' + (localStt.whisper_model || 'tiny') + '）') : '✗') +
                ' · vosk ' + (localStt.vosk ? '✓' : '✗（需 VOSK_MODEL_PATH）')],
            ['语音克隆声明', clone.disclosure || '未配置音色；发言使用本机合成或模型服务音色'],
            ['espeak-ng / espeak', v.espeak ? '可用' : '未检测到'],
            ['pyttsx3', v.pyttsx3 ? '可用' : '未安装'],
            ['Windows SAPI', v.windows_sapi ? '可用' : '非 Windows'],
            ['本机播放', 'sounddevice ' + ((v.playback || {}).sounddevice ? '✓' : '✗') +
                ' · winsound ' + ((v.playback || {}).winsound ? '✓' : '✗') +
                ' · aplay ' + ((v.playback || {}).aplay ? '✓' : '✗')],
            ['当前占用租约', leases.length ? leases.map(function (l) { return (l.device || '—') + '（' + (l.purpose || '') + '）'; }).join('；') : '无']
        ];
        box.innerHTML = rows.map(function (r) {
            return '<div class="mind-mem"><span class="kind">' + esc(r[0]) + '</span>' + esc(r[1]) + '</div>';
        }).join('') + '<div class="meta" style="color:var(--muted);font-size:.74rem;line-height:1.6">' +
            esc((state && state.voice_policy) || '') + '</div>';
    }

    function renderActions() {
        var items = (state && state.actions) || [];
        var box = document.getElementById('mindActions');
        if (!items.length) {
            box.innerHTML = '<div class="mind-empty">还没有动作记录。在上方「生成式语音表达」发起一次现场播报，会留下租约、音量快照与恢复结果。</div>';
            return;
        }
        box.innerHTML = items.map(function (a) {
            var st = a.status || 'pending';
            var cls = st === 'done' ? 'ok' : (st === 'failed' || st === 'denied') ? 'danger' : (st === 'blocked' || st === 'recovered') ? 'warn' : '';
            var res = a.result || {};
            var restore = a.restore || {};
            var restoreText;
            if (restore.skipped) {
                restoreText = '未调整音量 / 无需恢复';
            } else if (restore.ok === true) {
                restoreText = '已恢复（音量 ' + restore.level + '%，' + (restore.muted ? '静音' : '非静音') + '）';
            } else if (restore.ok === false) {
                restoreText = '恢复失败：' + (restore.error || '未知原因');
            } else {
                restoreText = '—';
            }
            var chips = '<span class="mind-chip warn">' + esc(a.risk || 'L1') + '</span>' +
                '<span class="mind-chip">' + esc(ACTION_LABELS[a.action] || a.action) + '</span>' +
                '<span class="mind-chip ' + cls + '">' + esc(STATUS_LABELS[st] || st) + '</span>' +
                (res.engine ? '<span class="mind-chip">' + esc(res.engine) + '</span>' : '') +
                (res.handback ? '<span class="mind-chip warn">已交回管理员</span>' : '') +
                (res.level === 'critical' ? '<span class="mind-chip danger">critical</span>' : '') +
                (a.rule_id ? '<span class="mind-chip">规则 ' + esc(a.rule_id) + '</span>' : '') +
                '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(a.ts)) + '</span>';
            var pendingBtns = st === 'pending'
                ? '<div class="mind-feedback">' +
                  '<button type="button" class="ok" data-action-approve="' + esc(a.id) + '">批准并执行</button>' +
                  '<button type="button" class="danger" data-action-deny="' + esc(a.id) + '">拒绝</button>' +
                  '<span style="font-size:.72rem;color:var(--muted)">L3 需管理员授权后批准；拒绝则记入账本不执行</span></div>'
                : '';
            var who = '';
            if (a.requested_by) who += ' · 提出者 ' + esc(a.requested_by);
            if (a.approved_by) who += ' · 审批人 ' + esc(a.approved_by);
            var params = a.params || {};
            var extra = '';
            if (st === 'pending' && params.situation) {
                extra = '<div class="mind-subline"><b>情境</b>：' + esc(params.situation) + '</div>';
            }
            if (a.action === 'speak.live' && (res.session_id || params.situation)) {
                extra += '<div class="mind-subline"><b>现场对话</b>：' + (res.session_id ? '会话 ' + esc(res.session_id) + ' · ' : '') +
                    '轮次 ' + esc(res.turns || 0) +
                    (res.end_reason ? ' · 结束原因 ' + esc(LIVE_END_LABELS[res.end_reason] || res.end_reason) : '') +
                    (res.handback_reason ? ' · 交回原因 ' + esc(LIVE_END_LABELS[res.handback_reason] || res.handback_reason) : '') +
                    (params.situation && st !== 'pending' ? ' · 情境：' + esc(String(params.situation).slice(0, 160)) : '') + '</div>';
            }
            if (a.action === 'notify.admin' && (res.require_receipt || res.notification_id || res.receipt)) {
                var rcpt = res.receipt
                    ? ('已确认 · ' + esc(res.receipt.by || 'admin') + (res.receipt.note ? '（' + esc(res.receipt.note) + '）' : ''))
                    : (res.require_receipt ? '待确认 · 超时未确认将逐级升级' : '无需回执');
                extra += '<div class="mind-subline"><b>通知回执</b>：' + rcpt +
                    (res.notification_id ? ' · 记录 ' + esc(res.notification_id) : '') +
                    (res.receipt_deadline ? ' · 截止 ' + esc(fmtTs(res.receipt_deadline)) : '') + '</div>';
            }
            return '<div class="mind-item is-archive">' +
                '<div class="mind-item-top">' + chips + '</div>' +
                '<p class="mind-thought">' + (a.text ? '“' + esc(a.text) + '”' : '（未生成文本）') + '</p>' +
                extra +
                (a.error ? '<div class="mind-subline"><b>结果</b>：' + esc(a.error) + '</div>' : '') +
                '<div class="mind-subline"><b>现场恢复</b>：' + esc(restoreText) +
                (a.lease_id ? ' · 租约 ' + esc(a.lease_id) : '') +
                (res.duration_ms !== undefined && res.duration_ms !== null ? ' · 耗时 ' + esc(res.duration_ms) + ' ms' : '') +
                who + '</div>' + pendingBtns + '</div>';
        }).join('');
    }

    function renderPrivileges() {
        var p = (state && state.privileges) || {};
        var box = document.getElementById('privilegeBox');
        var isAdmin = !!p.granted || p.level === 'admin';
        var os = p.os || {};
        var osText = os.supported === false ? '未知' : (os.elevated ? '已提权（管理员）' : '普通用户进程');
        var lines = [
            ['认知运行时权限级别', (p.label || (isAdmin ? '管理员' : '普通用户')) + (isAdmin ? '（已持久授权）' : '（默认）')],
            ['授权信息', isAdmin ? ('授权人 ' + (p.granted_by || '—') + ' · 授权时间 ' + fmtTs(p.granted_at) + (p.note ? ' · 备注 ' + p.note : '')) : '尚未授权'],
            ['最近收回', p.revoked_at ? ((p.revoked_by || 'admin') + ' · ' + fmtTs(p.revoked_at)) : '—'],
            ['操作系统进程身份', osText + (os.detail ? ' · ' + os.detail : '')]
        ];
        var html = lines.map(function (r) {
            return '<div class="mind-mem"><span class="kind">' + esc(r[0]) + '</span>' + esc(r[1]) + '</div>';
        }).join('');
        html += '<div class="mind-form-foot">' +
            '<span class="mind-priv-os">' + esc(p.policy || '') + '</span>' +
            '<span>' + (isAdmin
                ? '<button type="button" class="mind-mini-btn danger" id="privilegeRevoke">收回管理员权限</button>'
                : '<button type="button" class="mind-mini-btn ok" id="privilegeGrant">授权并持久启用管理员权限</button>') +
            '</span></div>';
        box.innerHTML = html;
        var grantBtn = document.getElementById('privilegeGrant');
        if (grantBtn) grantBtn.addEventListener('click', function () {
            if (!window.confirm('将授权认知运行时持久使用管理员权限：可执行 L3 现场警示喊话（仍受常设规则与逐条审批约束），授权跨重启保留，可随时收回。继续？')) return;
            fetch('/api/mind/privileges/grant', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ confirm: true, requested_by: 'admin' })
            }).then(function (r) { return r.json(); }).then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '授权失败');
                toast('已授权管理员权限');
                refresh();
            }).catch(function (e) { toast('授权失败：' + e.message); });
        });
        var revokeBtn = document.getElementById('privilegeRevoke');
        if (revokeBtn) revokeBtn.addEventListener('click', function () {
            if (!window.confirm('收回管理员权限后，常设规则中的 L3 现场喊话与待批准动作将被拒绝并记入账本。继续？')) return;
            fetch('/api/mind/privileges/revoke', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ requested_by: 'admin' })
            }).then(function (r) { return r.json(); }).then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '收回失败');
                toast('已收回管理员权限');
                refresh();
            }).catch(function (e) { toast('收回失败：' + e.message); });
        });
    }

    function ruleHoursSummary(cond) {
        if (!cond || !cond.hours || !cond.hours.length) return '全天';
        return '时段 ' + cond.hours.join(',') + ' 时';
    }

    function renderRules() {
        var rules = (state && state.rules) || [];
        var box = document.getElementById('mindRulesList');
        if (!rules.length) {
            box.innerHTML = '<div class="mind-empty">还没有常设规则。管理员可在下方建立事先授权策略，例如：夜间「认证拒绝」显著度 ≥ 0.7 时自动现场警示喊话（需管理员授权）。</div>';
            return;
        }
        box.innerHTML = rules.map(function (r) {
            var cond = r.conditions || {};
            var params = r.action_params || {};
            var chips = '<span class="mind-chip ' + (r.enabled ? 'ok' : '') + '">' + (r.enabled ? '启用中' : '已停用') + '</span>' +
                '<span class="mind-chip">' + esc(eventLabel(r.event_type)) + '</span>' +
                '<span class="mind-chip">' + esc(ACTION_LABELS[r.action] || r.action) + '</span>' +
                '<span class="mind-chip">显著度 ≥ ' + esc(cond.min_salience !== undefined ? cond.min_salience : 0) + '</span>' +
                '<span class="mind-chip">' + esc(ruleHoursSummary(cond)) + '</span>' +
                '<span class="mind-chip">冷却 ' + esc(r.cooldown_seconds) + 's · 上限 ' + esc(r.max_per_hour) + '/h</span>' +
                (params.loud ? '<span class="mind-chip warn">提高音量</span>' : '') +
                '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(r.created_at)) + '</span>';
            var body = params.situation || params.content || '';
            return '<div class="mind-item is-archive">' +
                '<div class="mind-item-top">' + chips + '</div>' +
                '<p class="mind-thought"><b>' + esc(r.name || r.id) + '</b>' +
                (r.action === 'notify.admin' ? ' · 通知内容：' : ' · 情境：') + esc(body) + '</p>' +
                '<div class="mind-actions-row">' +
                '<button type="button" class="mind-mini-btn" data-rule-toggle="' + esc(r.id) + '" data-enabled="' + (r.enabled ? '0' : '1') + '">' + (r.enabled ? '停用' : '启用') + '</button>' +
                '<button type="button" class="mind-mini-btn danger" data-rule-delete="' + esc(r.id) + '">删除</button>' +
                '<span class="mind-chip">' + esc(r.id) + '</span></div></div>';
        }).join('');
    }

    function renderLearning() {
        var L = (state && state.learning) || {};
        var summaryBox = document.getElementById('learningSummary');
        var ev = L.last_eval || null;
        var m = (ev && ev.metrics) || {};
        var accText = (m.accuracy === null || m.accuracy === undefined) ? '暂无标注' : (Math.round(m.accuracy * 1000) / 10 + '%');
        summaryBox.innerHTML = '<div class="mind-mem"><span class="kind">最近回放评测</span>' +
            (ev ? ('准确率 ' + esc(accText) + ' · 标注 ' + esc(m.labeled || 0) + ' 条（重要 ' + esc(m.important || 0) +
                ' / 不重要 ' + esc(m.not_important || 0) + '）· 漏报 ' + esc(m.missed || 0) + ' · 打扰 ' + esc(m.disturbed || 0) +
                ' · 事件 ' + esc(m.events_total || 0) + ' 条 · ' + esc(fmtTs(ev.ts))) : '尚未运行') +
            '</div><div class="meta" style="color:var(--muted);font-size:.74rem;line-height:1.6">' +
            '上次自学习：' + esc(L.last_run_at ? fmtTs(L.last_run_at) : '尚未') +
            ' · 间隔 ' + esc(L.interval_seconds || 21600) + ' 秒 · ' + esc(L.policy || '') + '</div>';

        var proposals = L.proposals || [];
        var pBox = document.getElementById('mindProposals');
        if (!proposals.length) {
            pBox.innerHTML = '<div class="mind-empty">还没有影子提案。积累几条管理员反馈后点「运行一轮自学习」，会给出阈值自适应建议与从经历中提炼的常设规则草案。</div>';
        } else {
            pBox.innerHTML = proposals.map(function (p) {
                var status = p.status || 'shadow';
                var cls = status === 'promoted' ? 'ok' : (status === 'rejected' || status === 'rolled_back') ? 'danger' : 'warn';
                var shadow = p.shadow || {};
                var payload = p.payload || {};
                var chips = '<span class="mind-chip ' + cls + '">' + esc(PROPOSAL_STATUS_LABELS[status] || status) + '</span>' +
                    '<span class="mind-chip">' + esc(PROPOSAL_KIND_LABELS[p.kind] || p.kind) + '</span>' +
                    '<span class="mind-chip">' + esc(fmtTs(p.ts)) + '</span>';
                var detail = '';
                if (p.kind === 'threshold') {
                    var before = (payload.before || {}).thresholds || {};
                    var after = (payload.after || {}).thresholds || {};
                    var sb = shadow.before || {};
                    var sa = shadow.after || {};
                    detail = '<div class="mind-subline"><b>变更</b>：审议阈值 ' + esc(before.deliberate) + ' → ' + esc(after.deliberate) +
                        '（归档阈值 ' + esc(after.archive) + '）</div>' +
                        '<div class="mind-subline"><b>影子评测</b>：准确率 ' + esc(sb.accuracy) + ' → ' + esc(sa.accuracy) +
                        ' · 漏报 ' + esc(sb.missed) + ' → ' + esc(sa.missed) + ' · 打扰 ' + esc(sb.disturbed) + ' → ' + esc(sa.disturbed) + '</div>';
                } else {
                    var draft = payload.draft || {};
                    var cond = draft.conditions || {};
                    var ap = draft.action_params || {};
                    detail = '<div class="mind-subline"><b>草案</b>：事件 ' + esc(eventLabel(draft.event_type)) +
                        ' · 动作 ' + esc(ACTION_LABELS[draft.action] || draft.action) +
                        ' · 条件 ' + esc(JSON.stringify(cond)) + '</div>' +
                        '<div class="mind-subline"><b>模板</b>：' + esc(ap.situation || ap.content || '') + '</div>' +
                        '<div class="mind-subline"><b>影子评估</b>：历史命中 ' + esc(shadow.matched || 0) + ' 次 · 约 ' +
                        esc(shadow.triggers_per_day || 0) + ' 次/天 · 重要 ' + esc(shadow.important || 0) + ' / 不重要 ' +
                        esc(shadow.not_important || 0) + ' · 支撑 ' + esc(payload.support || 0) + ' 条账本</div>';
                }
                var err = p.result && p.result.rule && p.result.rule_id ? ' · 规则 ' + p.result.rule_id : '';
                var btns = '';
                if (status === 'shadow') {
                    btns = '<button type="button" class="mind-mini-btn ok" data-proposal-promote="' + esc(p.id) + '">晋升生效</button>' +
                        '<button type="button" class="mind-mini-btn danger" data-proposal-reject="' + esc(p.id) + '">拒绝</button>';
                } else if (status === 'promoted') {
                    btns = '<button type="button" class="mind-mini-btn warn" data-proposal-rollback="' + esc(p.id) + '">回滚</button>' + esc(err);
                }
                return '<div class="mind-item is-archive">' +
                    '<div class="mind-item-top">' + chips + '</div>' +
                    '<p class="mind-thought">' + esc(p.title || p.id) + '</p>' + detail +
                    (p.note ? '<div class="mind-subline"><b>备注</b>：' + esc(p.note) + '</div>' : '') +
                    (p.decided_by ? '<div class="mind-subline">处理人 ' + esc(p.decided_by) + ' · ' + esc(fmtTs(p.decided_at)) + '</div>' : '') +
                    (btns ? '<div class="mind-actions-row">' + btns + '</div>' : '') +
                    '</div>';
            }).join('');
        }

        var conflicts = L.conflicts || [];
        var cBox = document.getElementById('mindConflicts');
        if (!conflicts.length) {
            cBox.innerHTML = '<div class="mind-empty">没有待裁决的记忆冲突。</div>';
        } else {
            cBox.innerHTML = conflicts.map(function (c) {
                return '<div class="mind-item is-archive">' +
                    '<div class="mind-item-top"><span class="mind-chip warn">待裁决</span>' +
                    '<span class="mind-chip">' + esc(KIND_LABELS[c.kind] || c.kind) + ' · ' + esc(c.key) + '</span>' +
                    '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(c.ts)) + '</span></div>' +
                    '<div class="mind-subline"><b>已有知识</b>（置信度 ' + esc(c.old_confidence) + '）：' + esc(c.old_content) + '</div>' +
                    '<div class="mind-subline"><b>新说法</b>（置信度 ' + esc(c.new_confidence) + '）：' + esc(c.new_content) + '</div>' +
                    '<div class="mind-actions-row">' +
                    '<button type="button" class="mind-mini-btn ok" data-conflict-accept="' + esc(c.id) + '">采纳新说法</button>' +
                    '<button type="button" class="mind-mini-btn danger" data-conflict-reject="' + esc(c.id) + '">保留旧知识</button>' +
                    '</div></div>';
            }).join('');
        }
    }

    function renderNotifications() {
        var items = (state && state.notifications) || [];
        var box = document.getElementById('mindNotifications');
        if (!items.length) {
            box.innerHTML = '<div class="mind-empty">还没有需要回执的通知。带 require_receipt 的通知（页面、常设规则或接口发起）会出现在这里，超时未确认会自动逐级升级。</div>';
            return;
        }
        box.innerHTML = items.map(function (n) {
            var st = n.status || 'pending';
            var cls = st === 'acked' ? 'ok' : (st === 'exhausted' ? 'danger' : 'warn');
            var chips = '<span class="mind-chip ' + cls + '">' + esc(NOTIF_STATUS_LABELS[st] || st) + '</span>' +
                '<span class="mind-chip">' + esc(eventLabel(n.event_type)) + '</span>' +
                '<span class="mind-chip ' + (n.level === 'critical' ? 'danger' : 'warn') + '">' + esc(n.level || 'warning') + '</span>' +
                (n.escalated ? '<span class="mind-chip danger">已升级 ' + esc(n.escalated) + '/' + esc(n.max_escalations) + '</span>' : '') +
                '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(n.ts)) + '</span>';
            var meta = '';
            if (st === 'pending') {
                meta = '<div class="mind-subline"><b>回执截止</b>：' + esc(fmtTs(n.deadline)) +
                    (n.next_escalation_at ? ' · 下次升级 ' + esc(fmtTs(n.next_escalation_at)) : '') + '</div>';
            } else if (st === 'acked') {
                meta = '<div class="mind-subline"><b>已确认</b>：' + esc(n.acked_by || 'admin') + ' · ' + esc(fmtTs(n.acked_at)) +
                    (n.ack_note ? ' · ' + esc(n.ack_note) : '') + '</div>';
            } else if (st === 'deferred') {
                meta = '<div class="mind-subline"><b>静默延迟</b>：当前处于静默时段，将于 ' +
                    esc(fmtTs(((n.meta || {}).deliver_at) || n.next_escalation_at)) + ' 自动补发（critical 可配置为不延迟）。</div>';
            } else {
                meta = '<div class="mind-subline"><b>升级耗尽</b>：已达到最大升级次数仍未确认，请人工核实。</div>';
            }
            var btns = st === 'pending'
                ? '<div class="mind-actions-row"><button type="button" class="mind-mini-btn ok" data-notif-ack="' + esc(n.id) + '">确认收到（停止升级）</button>' +
                  '<span class="mind-chip">' + esc(n.id) + '</span></div>'
                : '<div class="mind-actions-row"><span class="mind-chip">' + esc(n.id) + '</span></div>';
            var hist = (n.history || []).map(function (h) {
                var stage = h.stage === 'ack' ? '确认' : (h.stage === 'exhausted' ? '耗尽' : ('第 ' + h.stage + ' 级'));
                return stage + ' ' + fmtTs(h.ts).slice(5, 16) + (h.level ? ' · ' + h.level : '') + (h.by ? ' · ' + h.by : '');
            }).join('；');
            return '<div class="mind-item is-archive">' +
                '<div class="mind-item-top">' + chips + '</div>' +
                '<p class="mind-thought"><b>' + esc(n.title || n.id) + '</b></p>' +
                '<div class="mind-subline">' + esc(String(n.content || '').slice(0, 400)) + '</div>' +
                meta +
                (hist ? '<div class="mind-subline" style="color:var(--muted)"><b>回执历史</b>：' + esc(hist) + '</div>' : '') +
                btns + '</div>';
        }).join('');
    }

    function renderLive() {
        var sessions = (state && state.live_sessions) || [];
        var box = document.getElementById('liveActiveBox');
        var trBox = document.getElementById('liveTranscript');
        var current = null;
        if (liveSessionId) {
            current = sessions.filter(function (s) { return s.id === liveSessionId; })[0] || null;
        }
        if (!current) {
            current = sessions.filter(function (s) { return s.status === 'active'; })[0] || sessions[0] || null;
            liveSessionId = current ? current.id : null;
        }
        if (!current) {
            box.style.display = 'none';
            trBox.innerHTML = '';
            return;
        }
        box.style.display = 'flex';
        var active = current.status === 'active';
        var html = '<div class="mind-item-top" style="margin-bottom:4px">' +
            '<span class="mind-chip ' + (active ? 'warn' : (current.status === 'failed' ? 'danger' : 'ok')) + '">' +
            esc(LIVE_STATUS_LABELS[current.status] || current.status) + '</span>' +
            '<span class="mind-chip">' + esc(current.node || 'local') + '</span>' +
            '<span class="mind-chip">轮次 ' + esc(current.turns_used || 0) + ' / ' + esc(current.max_turns || 0) + '</span>' +
            (current.end_reason ? '<span class="mind-chip">' + esc(LIVE_END_LABELS[current.end_reason] || current.end_reason) + '</span>' : '') +
            (current.restore && current.restore.ok === false ? '<span class="mind-chip danger">音量恢复失败</span>' : '') +
            '<span style="margin-left:auto;color:var(--muted)">' + esc(current.id) + '</span></div>';
        html += (current.transcript || []).map(function (t) {
            var role = t.role === 'mind' ? '认知运行时' : '现场人员';
            var color = t.role === 'mind' ? 'var(--accent)' : 'var(--text)';
            return '<div style="font-size:.82rem;line-height:1.55"><b style="color:' + color + '">' + role +
                (t.kind === 'opening' ? '（开场）' : '') + (t.kind === 'handback_trigger' ? '（触发交回）' : '') + '：</b>' +
                esc(t.text || '') + '</div>';
        }).join('');
        if (current.remote && current.remote.enabled) {
            html = '<div class="mind-chip">远端节点 ' + esc(current.remote.node || current.node || '') +
                ' · 命令 ' + esc(current.remote.start_command_id || '—') + '</div>' + html;
        }
        trBox.innerHTML = html;
        document.getElementById('liveTurnBtn').disabled = !active;
        document.getElementById('liveEndBtn').disabled = !active;
        document.getElementById('liveUtterance').disabled = !active;
    }

    var AUDIT_ACTION_LABELS = { create: '创建规则', enable: '启用规则', disable: '停用规则',
        delete: '删除规则', update: '更新治理策略', import: '导入技能包',
        goal_approve: '批准内驱目标', goal_reject: '拒绝内驱目标',
        goal_pause: '暂停内驱目标', goal_complete: '完成内驱目标' };

    function pctText(value) {
        if (value === null || value === undefined) return '暂无';
        return (Math.round(Number(value) * 1000) / 10) + '%';
    }

    function renderGovernance() {
        var s = (state && state.settings) || {};
        var q = s.quiet_hours || {};
        var goalsBox = document.getElementById('govGoals');
        if (goalsBox) goalsBox.value = JSON.stringify(s.goals || [], null, 1);
        document.getElementById('govQuietEnabled').checked = !!q.enabled;
        document.getElementById('govQuietStart').value = q.start !== undefined ? q.start : 22;
        document.getElementById('govQuietEnd').value = q.end !== undefined ? q.end : 7;
        document.getElementById('govCriticalBypass').checked = q.critical_bypass !== false;
        document.getElementById('govDualActions').value = (s.dual_control_actions || []).join(', ');
        document.getElementById('govOnCall').value = JSON.stringify(s.on_call_schedule || [], null, 1);
        document.getElementById('govRoster').value = JSON.stringify(s.on_site_roster || [], null, 1);
        document.getElementById('govDailyReport').checked = s.daily_report_enabled !== false;
        document.getElementById('govDailyHour').value = s.daily_report_hour !== undefined ? s.daily_report_hour : 9;
        document.getElementById('govHealthInterval').value = s.health_interval_seconds || 300;
        document.getElementById('govLogThreshold').value = s.log_error_threshold || 20;
        document.getElementById('govAudioRetention').value = s.live_audio_retention_days !== undefined ? s.live_audio_retention_days : 0;
        document.getElementById('govLlmSkill').checked = s.llm_skill_induction !== false;
        document.getElementById('govQtEvents').checked = s.qt_events_enabled !== false;
        document.getElementById('govAutonomyEnabled').checked = s.autonomy_enabled !== false;
        document.getElementById('govAutonomyInterval').value = s.autonomy_interval_seconds || 1800;
        document.getElementById('govAutonomyLlm').checked = s.autonomy_llm !== false;
        document.getElementById('govAutonomyMaxGoals').value = s.autonomy_max_goals || 2;
        document.getElementById('govAutonomyMaxHyp').value = s.autonomy_max_hypotheses || 4;
        document.getElementById('govAutonomyHorizon').value = s.autonomy_plan_horizon_days || 7;
        var voice = (state && state.voice) || {};
        var clone = voice.voice_clone || {};
        var disc = document.getElementById('govVoiceDisclosure');
        if (disc) disc.textContent = '语音克隆声明：' + (clone.disclosure || '未配置音色；发言使用本机合成或模型服务音色') +
            (s.on_call_now ? (' · 当前值班人：' + s.on_call_now) : ' · 当前无值班人');
        var btn = document.getElementById('privilegeGrant');
        if (btn) btn.title = '仅内置超级管理员 admin 可授予或收回认知运行时管理员权限';
    }

    function renderAutonomy() {
        var a = (state && state.autonomy) || {};
        var st = a.stats || {};
        var summary = document.getElementById('autonomySummary');
        if (summary) {
            var cards = [
                ['自主审议', a.enabled !== false ? '启用' : '已关闭', '间隔 ' + (a.interval_seconds || 1800) + ' 秒 · 模型参与 ' + (a.llm !== false ? '是' : '否')],
                ['思考记录', st.thoughts_total || 0, '近 24h ' + (st.thoughts_24h || 0) + ' 条 · 最近 ' + (a.last_run_at ? fmtTs(a.last_run_at).slice(5, 16) : '尚未运行')],
                ['内驱目标', (st.goals_active || 0) + ' 生效', '待批准 ' + (st.goals_proposed || 0) + ' 个'],
                ['跨天计划', st.plans_active || 0, '只读观察与审批门步骤'],
                ['开放假设', st.hypotheses_open || 0, '只读探针验证']
            ];
            summary.innerHTML = cards.map(function (c) {
                return '<div class="mind-mem"><span class="kind">' + esc(c[0]) + '</span><b>' + esc(c[1]) +
                    '</b> · ' + esc(c[2]) + '</div>';
            }).join('');
        }
        var hint = document.getElementById('autonomyPolicyHint');
        if (hint && a.policy) hint.textContent = a.policy;

        var tBox = document.getElementById('autonomyThoughts');
        var thoughts = a.thoughts || [];
        if (tBox) {
            if (!thoughts.length) {
                tBox.innerHTML = '<div class="mind-empty">还没有自主思考记录。慢循环会按间隔运行，也可点击「立即自主审议」。</div>';
            } else {
                tBox.innerHTML = thoughts.slice(0, 10).map(function (t) {
                    var meta = t.meta || {};
                    var qs = (meta.questions || []).filter(function (x) { return !!x; });
                    return '<div class="mind-item is-archive"><div class="mind-item-top">' +
                        '<span class="mind-chip">' + esc(THOUGHT_KIND_LABELS[t.kind] || t.kind) + '</span>' +
                        '<span class="mind-chip">' + esc(t.engine === 'llm' ? '模型' : '规则') + '</span>' +
                        (meta.trigger ? '<span class="mind-chip">触发 ' + esc(meta.trigger) + '</span>' : '') +
                        '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(t.ts)) + '</span></div>' +
                        '<div class="mind-subline">' + esc(t.content) + '</div>' +
                        (qs.length ? '<div class="mind-subline"><b>待追问</b>：' + esc(qs.join('；')) + '</div>' : '') +
                        '</div>';
                }).join('');
            }
        }

        var gBox = document.getElementById('autonomyGoals');
        var goals = a.goals || [];
        if (gBox) {
            if (!goals.length) {
                gBox.innerHTML = '<div class="mind-empty">还没有候选目标。出现异常模式或模型在空闲审议中提出建议后会显示在这里。</div>';
            } else {
                gBox.innerHTML = goals.slice(0, 15).map(function (g) {
                    var gid = esc(g.id);
                    var status = g.status || 'proposed';
                    var btns = '';
                    if (status === 'proposed') {
                        btns = '<button type="button" class="mind-mini-btn ok" data-goal-action="approve" data-goal-id="' + gid + '">批准并生成计划</button>' +
                            '<button type="button" class="mind-mini-btn" data-goal-action="reject" data-goal-id="' + gid + '">拒绝</button>';
                    } else if (status === 'active') {
                        btns = '<button type="button" class="mind-mini-btn" data-goal-action="pause" data-goal-id="' + gid + '">暂停</button>' +
                            '<button type="button" class="mind-mini-btn ok" data-goal-action="complete" data-goal-id="' + gid + '">标记完成</button>';
                    } else if (status === 'paused') {
                        btns = '<button type="button" class="mind-mini-btn ok" data-goal-action="approve" data-goal-id="' + gid + '">恢复</button>' +
                            '<button type="button" class="mind-mini-btn" data-goal-action="complete" data-goal-id="' + gid + '">标记完成</button>';
                    }
                    var kws = (g.keywords || []).map(function (k) { return '<span class="mind-chip">' + esc(k) + '</span>'; }).join('');
                    return '<div class="mind-item"><div class="mind-item-top">' +
                        '<span class="mind-chip ' + (status === 'active' ? 'ok' : (status === 'proposed' ? 'warn' : '')) + '">' + esc(GOAL_STATUS_LABELS[status] || status) + '</span>' +
                        '<span class="mind-chip">' + esc(g.source === 'llm' ? '模型提案' : '规则提案') + '</span>' +
                        '<span class="mind-chip">优先级 ' + esc(g.priority) + '</span>' +
                        '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(g.ts)) + '</span></div>' +
                        '<div class="mind-subline"><b>' + esc(g.title) + '</b></div>' +
                        (g.description ? '<div class="mind-subline">' + esc(g.description) + '</div>' : '') +
                        (g.rationale ? '<div class="mind-subline" style="color:var(--muted)">依据：' + esc(g.rationale) + '</div>' : '') +
                        (kws ? '<div class="mind-subline">' + kws + '</div>' : '') +
                        (btns ? '<div class="mind-subline" style="display:flex;gap:6px;flex-wrap:wrap">' + btns + '</div>' : '') +
                        '</div>';
                }).join('');
            }
        }

        var pBox = document.getElementById('autonomyPlans');
        var plans = a.plans || [];
        var goalTitle = {};
        goals.forEach(function (g) { goalTitle[g.id] = g.title; });
        if (pBox) {
            if (!plans.length) {
                pBox.innerHTML = '<div class="mind-empty">还没有跨天计划。批准生效目标后会自动拆成只读观察与审批门步骤。</div>';
            } else {
                pBox.innerHTML = plans.slice(0, 10).map(function (p) {
                    var steps = p.steps || [];
                    var done = steps.filter(function (s) { return s.status === 'done'; }).length;
                    var html = '<div class="mind-item"><div class="mind-item-top">' +
                        '<span class="mind-chip ' + (p.status === 'active' ? 'ok' : '') + '">' + esc(PLAN_STATUS_LABELS[p.status] || p.status) + '</span>' +
                        '<span class="mind-chip">跨度 ' + esc(p.horizon_days) + ' 天</span>' +
                        '<span class="mind-chip">进度 ' + done + '/' + steps.length + '</span>' +
                        '<span style="margin-left:auto;color:var(--muted)">' + esc(p.title) + '</span></div>' +
                        ((p.goal_id && goalTitle[p.goal_id]) ? '<div class="mind-subline" style="color:var(--muted)">目标：' + esc(goalTitle[p.goal_id]) + '</div>' : '') +
                        steps.map(function (s) {
                            var nexts = [];
                            if (s.status === 'pending') nexts = ['in_progress', 'done', 'blocked'];
                            else if (s.status === 'in_progress') nexts = ['done', 'blocked'];
                            else if (s.status === 'blocked') nexts = ['in_progress', 'done'];
                            else nexts = ['in_progress'];
                            var btns = nexts.map(function (ns) {
                                return '<button type="button" class="mind-mini-btn" data-plan-id="' + esc(p.id) + '" data-step-id="' + esc(s.id) + '" data-step-status="' + esc(ns) + '">' + esc(STEP_STATUS_LABELS[ns] || ns) + '</button>';
                            }).join('');
                            return '<div class="mind-mem" style="flex-direction:column;align-items:stretch;gap:4px">' +
                                '<div class="mind-item-top"><span class="mind-chip">' + esc(STEP_KIND_LABELS[s.kind] || s.kind || '步骤') + '</span>' +
                                '<span class="mind-chip ' + (s.status === 'done' ? 'ok' : (s.status === 'blocked' ? 'danger' : '')) + '">' + esc(STEP_STATUS_LABELS[s.status] || s.status) + '</span>' +
                                '<span style="color:var(--muted)">' + esc(s.title) + '</span></div>' +
                                '<div class="mind-subline" style="color:var(--muted)">计划时间 ' + esc(fmtTs(s.due_at)) + (s.note ? (' · ' + esc(s.note)) : '') + '</div>' +
                                '<div class="mind-subline" style="display:flex;gap:6px;flex-wrap:wrap">' + btns + '</div></div>';
                        }).join('') + '</div>';
                    return html;
                }).join('');
            }
        }

        var hBox = document.getElementById('autonomyHypotheses');
        var hyps = a.hypotheses || [];
        if (hBox) {
            if (!hyps.length) {
                hBox.innerHTML = '<div class="mind-empty">还没有假设。自主审议会从异常模式或模型建议中生成可验证假设。</div>';
            } else {
                hBox.innerHTML = hyps.slice(0, 15).map(function (h) {
                    var status = h.status || 'open';
                    var checks = h.checks || [];
                    var lastCheck = checks.length ? checks[checks.length - 1] : null;
                    var btn = status === 'open'
                        ? '<button type="button" class="mind-mini-btn" data-verify-id="' + esc(h.id) + '"><i class="fas fa-vial"></i> 只读验证</button>'
                        : '';
                    return '<div class="mind-item"><div class="mind-item-top">' +
                        '<span class="mind-chip ' + (status === 'confirmed' ? 'ok' : (status === 'refuted' ? 'danger' : '')) + '">' + esc(HYP_STATUS_LABELS[status] || status) + '</span>' +
                        '<span class="mind-chip">置信度 ' + esc(Math.round(Number(h.confidence || 0) * 100)) + '%</span>' +
                        '<span class="mind-chip">' + esc(h.source === 'llm' ? '模型' : '规则') + '</span>' +
                        '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(h.ts)) + '</span></div>' +
                        '<div class="mind-subline">' + esc(h.statement) + '</div>' +
                        (lastCheck ? '<div class="mind-subline" style="color:var(--muted)">最近验证：' + esc(lastCheck.summary || '') + '</div>' : '') +
                        (btn ? '<div class="mind-subline">' + btn + '</div>' : '') +
                        '</div>';
                }).join('');
            }
        }
    }

    function renderMetrics() {
        var m = (state && state.metrics) || {};
        var ls = m.leases || {};
        var nt = m.notifications || {};
        var lv = m.live_sessions || {};
        var act = m.actions || {};
        var fb = m.feedback || {};
        var rp = m.replay || {};
        var rt = m.runtime || {};
        var rows = [
            ['租约与现场恢复', '共 ' + (ls.total || 0) + ' · 活跃 ' + (ls.active || 0) + ' · 恢复成功 ' + (ls.restore_ok || 0) +
                ' · 失败 ' + (ls.restore_failed || 0) + ' · 跳过 ' + (ls.restore_skipped || 0) +
                ' · 过期恢复成功 ' + (ls.recovered_ok || 0) + ' · 成功率 ' + pctText(ls.restore_success_rate)],
            ['通知回执与升级', '共 ' + (nt.total || 0) + ' · 需回执 ' + (nt.receipt_required || 0) + ' · 已确认 ' + (nt.acked || 0) +
                ' · 静默延迟 ' + (nt.deferred || 0) + ' · 已升级 ' + (nt.escalated || 0) +
                ' · 确认率 ' + pctText(nt.ack_rate) + ' · 升级率 ' + pctText(nt.escalation_rate)],
            ['现场对话', '共 ' + (lv.total || 0) + ' · 活跃 ' + (lv.active || 0) + ' · 交回 ' + (lv.handback || 0) +
                ' · 恢复失败 ' + (lv.restore_failed || 0) + ' · 远端 ' + (lv.remote || 0) + ' · 交回率 ' + pctText(lv.handback_rate)],
            ['动作账本', '共 ' + (act.total || 0) + ' · 失败/拒绝/阻塞 ' + (act.failed || 0) + ' · 失败率 ' + pctText(act.failure_rate)],
            ['回放评测', '最近准确率 ' + pctText(rp.accuracy) + ' · 精确率 ' + pctText(rp.precision) + ' · 召回率 ' + pctText(rp.recall) +
                ' · 评测次数 ' + (((m.evals || {}).count) || 0) + ' · 标注 ' + (fb.labeled || 0) + ' 条'],
            ['运行时', '暂停 ' + (rt.paused ? '是' : '否') + ' · 总线积压 ' + (rt.bus_size || 0) + ' · 丢弃 ' + (rt.bus_dropped || 0) +
                ' · 值班 ' + (rt.on_call || '无') + ' · 静默时段 ' + ((rt.quiet_hours || {}).active ? '生效中' : '未生效')]
        ];
        document.getElementById('metricsBox').innerHTML = rows.map(function (r) {
            return '<div class="mind-mem"><span class="kind">' + esc(r[0]) + '</span>' + esc(r[1]) + '</div>';
        }).join('');

        var h = (state && state.health) || null;
        var hBox = document.getElementById('healthBox');
        if (!h) {
            hBox.innerHTML = '<div class="mind-empty">尚未执行健康检查；慢循环会按间隔自动运行，也可点击上方「立即健康检查」。</div>';
            return;
        }
        var anomalies = h.anomalies || [];
        var html = '<div class="mind-item is-archive"><div class="mind-item-top">' +
            '<span class="mind-chip ' + (h.ok ? 'ok' : 'danger') + '">' + (h.ok ? '健康' : ('异常 ' + anomalies.length + ' 项')) + '</span>' +
            '<span class="mind-chip">检查时间 ' + esc(fmtTs(h.ts)) + '</span>' +
            ((h.disk || {}).free_ratio !== undefined ? '<span class="mind-chip">磁盘剩余 ' + esc((Number(h.disk.free_ratio) * 100).toFixed(1)) + '%</span>' : '') +
            ((h.logs || {}).threshold !== undefined ? '<span class="mind-chip">日志新错误 ' + esc(h.logs.new_errors || 0) + ' / 阈值 ' + esc(h.logs.threshold) + '</span>' : '') +
            '</div>' +
            (h.disk && h.disk.low ? '<div class="mind-subline"><b>磁盘偏低</b>：' + esc(h.disk.path || '') + ' · 剩余 ' + esc(Math.round((h.disk.free_bytes || 0) / 1048576)) + ' MB</div>' : '') +
            ((h.store || {}).ok === false ? '<div class="mind-subline"><b>存储异常</b>：' + esc(h.store.error || '') + '</div>' : '') +
            anomalies.filter(function (a) { return a.kind === 'log_error_spike'; }).map(function (a) {
                return '<div class="mind-subline"><b>日志突增</b>：' + esc(a.file || '') + ' 新增 ERROR/CRITICAL ' + esc(a.errors || a.new_errors || 0) + ' 条（阈值 ' + esc(a.threshold || '') + '）</div>';
            }).join('') +
            '</div>';
        hBox.innerHTML = html;
    }

    function renderRuleAudits() {
        var items = (state && state.rule_audits) || [];
        var box = document.getElementById('mindRuleAudits');
        if (!items.length) {
            box.innerHTML = '<div class="mind-empty">还没有规则审计记录。新建、启停、删除规则，晋升技能规则或更新治理策略都会留痕。</div>';
            return;
        }
        box.innerHTML = items.map(function (a) {
            var after = a.after || {};
            var before = a.before || {};
            var delta = '';
            if (a.action === 'create') delta = (after.name || '') + (after.event_type ? (' · ' + eventLabel(after.event_type) + ' → ' + (ACTION_LABELS[after.action] || after.action || '')) : '');
            else if (a.action === 'enable' || a.action === 'disable') delta = (after.name || a.rule_id || '') + (a.rule_id ? (' · ' + a.rule_id) : '');
            else if (a.action === 'delete') delta = (before.name || a.rule_id || '');
            else if (a.action === 'update') delta = '变更字段：' + Object.keys(after || {}).join(', ');
            else if (a.action === 'import') delta = '来源 ' + (after.source_node || '未知') + ' · 影子提案 ' + (after.proposals || 0) + ' · 记忆 ' + (after.memories || 0);
            return '<div class="mind-item is-archive"><div class="mind-item-top">' +
                '<span class="mind-chip">' + esc(AUDIT_ACTION_LABELS[a.action] || a.action) + '</span>' +
                '<span class="mind-chip">操作者 ' + esc(a.actor || 'admin') + '</span>' +
                (a.rule_id ? '<span class="mind-chip">' + esc(a.rule_id) + '</span>' : '') +
                '<span style="margin-left:auto;color:var(--muted)">' + esc(fmtTs(a.ts)) + '</span></div>' +
                (a.note ? '<div class="mind-subline">' + esc(a.note) + '</div>' : '') +
                (delta ? '<div class="mind-subline">' + esc(String(delta).slice(0, 300)) + '</div>' : '') +
                '</div>';
        }).join('');
    }

    function renderAll() {
        renderStats(); renderPrivileges(); renderJournal(); renderMemories(); renderReflections(); renderVoice();
        renderRules(); renderLearning(); renderActions(); renderNotifications(); renderLive();
        renderGovernance(); renderAutonomy(); renderMetrics(); renderRuleAudits();
    }

    function refresh() {
        fetch('/api/mind/status', { credentials: 'same-origin' })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '读取失败');
                state = data;
                renderAll();
                toast('已刷新');
            })
            .catch(function (e) { toast('刷新失败：' + e.message); });
    }

    document.getElementById('mindRefresh').addEventListener('click', refresh);
    document.getElementById('mindReflect').addEventListener('click', function () {
        fetch('/api/mind/reflections', { method: 'POST', credentials: 'same-origin' })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '复盘失败');
                toast('复盘完成：写入 ' + (data.reflection.memories_created || 0) + ' 条记忆');
                refresh();
            })
            .catch(function (e) { toast('复盘失败：' + e.message); });
    });
    document.getElementById('mindPauseToggle').addEventListener('click', function () {
        var paused = !!(state && state.runtime && state.runtime.paused);
        var url = paused ? '/api/mind/resume' : '/api/mind/pause';
        fetch(url, { method: 'POST', credentials: 'same-origin' })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '操作失败');
                toast(paused ? '已恢复运行' : '已暂停：事件只入原始记录，不做审议');
                refresh();
            })
            .catch(function (e) { toast('操作失败：' + e.message); });
    });
    document.getElementById('mindJournal').addEventListener('click', function (ev) {
        var btn = ev.target.closest('button[data-fb]');
        if (!btn) return;
        fetch('/api/mind/feedback', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ journal_id: Number(btn.getAttribute('data-id')), verdict: btn.getAttribute('data-fb') })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '反馈失败');
            toast('已记录反馈');
            refresh();
        }).catch(function (e) { toast('反馈失败：' + e.message); });
    });

    document.getElementById('mindActions').addEventListener('click', function (ev) {
        var approveBtn = ev.target.closest('button[data-action-approve]');
        var denyBtn = ev.target.closest('button[data-action-deny]');
        if (!approveBtn && !denyBtn) return;
        var isApprove = !!approveBtn;
        var id = (approveBtn || denyBtn).getAttribute(isApprove ? 'data-action-approve' : 'data-action-deny');
        var tip = isApprove
            ? '批准后将立即通过本机扬声器现场生成并播报警示喊话，播报期间可能提高音量，播完恢复。继续？'
            : '确认拒绝这条待批准的 L3 动作？';
        if (!window.confirm(tip)) return;
        var note = window.prompt('备注（可选）', '') || '';
        fetch('/api/mind/actions/' + encodeURIComponent(id) + (isApprove ? '/approve' : '/deny'), {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ approver: 'admin', note: note })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '操作失败');
            var res = data.result || {};
            if (isApprove && res.code === 'awaiting_second_approval') {
                toast(res.message || '已记录第一审批，等待另一名管理员复核');
            } else {
                toast(isApprove ? '已批准并执行' : '已拒绝');
            }
            refresh();
        }).catch(function (e) { toast('操作失败：' + e.message); });
    });

    document.getElementById('mindRulesList').addEventListener('click', function (ev) {
        var toggleBtn = ev.target.closest('button[data-rule-toggle]');
        var deleteBtn = ev.target.closest('button[data-rule-delete]');
        if (toggleBtn) {
            var rid = toggleBtn.getAttribute('data-rule-toggle');
            var enabled = toggleBtn.getAttribute('data-enabled') === '1';
            fetch('/api/mind/rules/' + encodeURIComponent(rid) + '/toggle', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled: enabled })
            }).then(function (r) { return r.json(); }).then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '操作失败');
                toast(enabled ? '规则已启用' : '规则已停用');
                refresh();
            }).catch(function (e) { toast('操作失败：' + e.message); });
        } else if (deleteBtn) {
            var delId = deleteBtn.getAttribute('data-rule-delete');
            if (!window.confirm('删除这条常设规则？已发生的动作记录仍保留在账本中。')) return;
            fetch('/api/mind/rules/' + encodeURIComponent(delId) + '/delete', {
                method: 'POST', credentials: 'same-origin'
            }).then(function (r) { return r.json(); }).then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '删除失败');
                toast('规则已删除');
                refresh();
            }).catch(function (e) { toast('删除失败：' + e.message); });
        }
    });

    function parseHoursInput(raw) {
        var text = String(raw || '').trim();
        if (!text) return [];
        var hours = [];
        text.split(/[,，\s]+/).forEach(function (part) {
            if (!part) return;
            var m = part.match(/^(\d{1,2})\s*[-~—到]\s*(\d{1,2})$/);
            if (m) {
                var a = Number(m[1]), b = Number(m[2]);
                if (a >= 0 && a <= 23 && b >= 0 && b <= 23) {
                    var h = a;
                    for (var i = 0; i < 24; i++) {
                        hours.push(h);
                        if (h === b) break;
                        h = (h + 1) % 24;
                    }
                }
                return;
            }
            var n = Number(part);
            if (!isNaN(n) && n >= 0 && n <= 23) hours.push(Math.floor(n));
        });
        return hours.filter(function (v, i, arr) { return arr.indexOf(v) === i; });
    }

    document.getElementById('ruleCreate').addEventListener('click', function () {
        var btn = this;
        var action = document.getElementById('ruleAction').value;
        var body = document.getElementById('ruleBody').value.trim();
        var name = document.getElementById('ruleName').value.trim();
        var eventType = document.getElementById('ruleEventType').value;
        var box = document.getElementById('ruleResult');
        if (!body) {
            toast(action === 'notify.admin' ? '请填写通知正文模板' : '请填写情境描述（不存固定台词，由模型现场生成）');
            return;
        }
        var hours = parseHoursInput(document.getElementById('ruleHours').value);
        var actionParams;
        if (action === 'speak.warn' || action === 'speak.live') {
            actionParams = { situation: body, loud: true };
            if (action === 'speak.live') {
                actionParams.max_turns = Number(document.getElementById('ruleLiveTurns').value || 4);
                actionParams.max_seconds = Number(document.getElementById('ruleLiveSeconds').value || 120);
            }
        } else {
            actionParams = { title: document.getElementById('ruleTitle').value.trim(), content: body };
            if (document.getElementById('ruleRequireReceipt').checked) {
                actionParams.require_receipt = true;
                actionParams.receipt_timeout_seconds = 300;
                actionParams.max_escalations = 2;
            }
        }
        var payload = {
            name: name,
            event_type: eventType,
            action: action,
            conditions: {
                min_salience: Number(document.getElementById('ruleMinSalience').value || 0),
                hours: hours
            },
            action_params: actionParams,
            max_per_hour: Number(document.getElementById('ruleMaxPerHour').value || 3),
            cooldown_seconds: Number(document.getElementById('ruleCooldown').value || 300),
            enabled: true
        };
        btn.disabled = true;
        box.textContent = '正在保存常设规则…';
        fetch('/api/mind/rules', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '创建失败');
            box.textContent = '已创建规则：' + ((data.rule && data.rule.name) || '');
            document.getElementById('ruleBody').value = '';
            toast('常设规则已创建');
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            box.textContent = '失败：' + e.message;
            toast('创建规则失败：' + e.message);
        });
    });

    document.getElementById('learningEval').addEventListener('click', function () {
        var btn = this;
        var box = document.getElementById('learningResult');
        btn.disabled = true;
        box.textContent = '正在回放历史事件与反馈标注…';
        fetch('/api/mind/learning/eval', { method: 'POST', credentials: 'same-origin' })
            .then(function (r) { return r.json(); }).then(function (data) {
                btn.disabled = false;
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '评测失败');
                var m = data.metrics || {};
                box.textContent = '回放评测完成：事件 ' + (m.events_total || 0) + ' 条，标注 ' + (m.labeled || 0) +
                    ' 条，准确率 ' + (m.accuracy === null || m.accuracy === undefined ? '暂无' : m.accuracy) +
                    '，漏报 ' + (m.missed || 0) + '，打扰 ' + (m.disturbed || 0) + '。';
                toast('回放评测完成');
                refresh();
            }).catch(function (e) {
                btn.disabled = false;
                box.textContent = '失败：' + e.message;
                toast('评测失败：' + e.message);
            });
    });

    document.getElementById('learningRun').addEventListener('click', function () {
        var btn = this;
        var box = document.getElementById('learningResult');
        btn.disabled = true;
        box.textContent = '正在回放评测并生成影子提案…';
        fetch('/api/mind/learning/run', { method: 'POST', credentials: 'same-origin' })
            .then(function (r) { return r.json(); }).then(function (data) {
                btn.disabled = false;
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '运行失败');
                var s = data.summary || {};
                var tp = s.threshold_proposal || {};
                var sk = (s.skill_proposals || []).length;
                box.textContent = '自学习完成：' + (tp.ok ? ('阈值提案 ' + (tp.duplicate ? '已存在' : '已生成')) :
                    ('阈值未调参（' + (tp.code || 'no_gain') + '）')) + '；技能规则提案 ' + sk + ' 条；待裁决冲突 ' +
                    (s.conflicts_pending || 0) + ' 条。影子提案需管理员晋升才生效。';
                toast('自学习完成（影子提案待晋升）');
                refresh();
            }).catch(function (e) {
                btn.disabled = false;
                box.textContent = '失败：' + e.message;
                toast('自学习失败：' + e.message);
            });
    });

    document.getElementById('mindProposals').addEventListener('click', function (ev) {
        var promoteBtn = ev.target.closest('button[data-proposal-promote]');
        var rejectBtn = ev.target.closest('button[data-proposal-reject]');
        var rollbackBtn = ev.target.closest('button[data-proposal-rollback]');
        if (!promoteBtn && !rejectBtn && !rollbackBtn) return;
        var btn = promoteBtn || rejectBtn || rollbackBtn;
        var pid = promoteBtn ? promoteBtn.getAttribute('data-proposal-promote') :
            rejectBtn ? rejectBtn.getAttribute('data-proposal-reject') : rollbackBtn.getAttribute('data-proposal-rollback');
        var suffix = promoteBtn ? 'promote' : (rejectBtn ? 'reject' : 'rollback');
        var tips = {
            promote: '晋升后该提案立即生效（阈值写入配置，或新建并启用常设规则）。可随后回滚。继续？',
            reject: '确认拒绝这条影子提案？',
            rollback: '回滚后恢复到提案生效前的配置（阈值恢复原值 / 规则停用）。继续？'
        };
        if (!window.confirm(tips[suffix])) return;
        fetch('/api/mind/proposals/' + encodeURIComponent(pid) + '/' + suffix, {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ approver: 'admin' })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '操作失败');
            toast(suffix === 'promote' ? '提案已晋升生效' : (suffix === 'reject' ? '提案已拒绝' : '提案已回滚'));
            refresh();
        }).catch(function (e) { toast('操作失败：' + e.message); });
    });

    document.getElementById('mindConflicts').addEventListener('click', function (ev) {
        var acceptBtn = ev.target.closest('button[data-conflict-accept]');
        var rejectBtn = ev.target.closest('button[data-conflict-reject]');
        if (!acceptBtn && !rejectBtn) return;
        var accept = !!acceptBtn;
        var cid = (acceptBtn || rejectBtn).getAttribute(accept ? 'data-conflict-accept' : 'data-conflict-reject');
        if (!window.confirm(accept ? '采纳新说法会覆盖已有知识并在历史中保留旧值，继续？' : '保留旧知识，拒绝新说法？')) return;
        fetch('/api/mind/memories/conflicts/' + encodeURIComponent(cid) + '/resolve', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ accept: accept, resolved_by: 'admin' })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '裁决失败');
            toast(accept ? '已采纳新说法' : '已保留旧知识');
            refresh();
        }).catch(function (e) { toast('裁决失败：' + e.message); });
    });

    document.getElementById('mindNotifications').addEventListener('click', function (ev) {
        var ackBtn = ev.target.closest('button[data-notif-ack]');
        if (!ackBtn) return;
        var nid = ackBtn.getAttribute('data-notif-ack');
        if (!window.confirm('确认已收到这条通知？确认后将停止后续升级。')) return;
        fetch('/api/mind/notifications/' + encodeURIComponent(nid) + '/ack', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ by: 'admin', note: '' })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '确认失败');
            toast('已确认回执，停止升级');
            refresh();
        }).catch(function (e) { toast('确认失败：' + e.message); });
    });

    document.getElementById('notifSend').addEventListener('click', function () {
        var btn = this;
        var title = document.getElementById('notifTitle').value.trim();
        var content = document.getElementById('notifContent').value.trim();
        var box = document.getElementById('notifResult');
        if (!title || !content) { toast('请填写通知标题和正文'); return; }
        var requireReceipt = document.getElementById('notifRequireReceipt').checked;
        var payload = {
            title: title, content: content, level: 'warning', require_receipt: requireReceipt,
            receipt_timeout_seconds: Number(document.getElementById('notifTimeout').value || 300),
            max_escalations: Number(document.getElementById('notifMaxEsc').value || 2)
        };
        btn.disabled = true;
        box.textContent = '正在发送通知…';
        fetch('/api/mind/notify', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '发送失败');
            var res = data.result || {};
            if (data.result && data.result.deferred) {
                box.textContent = '处于静默时段：通知已登记为延迟补发（' + (res.deliver_at_text || fmtTs(res.deliver_at)) + '），记录 ' + (res.notification_id || '') + '。';
            } else {
                box.textContent = '通知已发送' + (res.notification_id ? ('，已登记回执 ' + res.notification_id + '，超时未确认将逐级升级') : '（无需回执）') + '。';
            }
            document.getElementById('notifContent').value = '';
            toast(data.result && data.result.deferred ? '通知已延迟登记' : '通知已发送');
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            box.textContent = '失败：' + e.message;
            toast('发送失败：' + e.message);
        });
    });

    document.getElementById('notifEscalate').addEventListener('click', function () {
        var box = document.getElementById('notifResult');
        fetch('/api/mind/notifications/escalate', { method: 'POST', credentials: 'same-origin' })
            .then(function (r) { return r.json(); }).then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '检查失败');
                var outs = data.outcomes || [];
                var esc = outs.filter(function (o) { return o.stage !== 'exhausted'; }).length;
                var ex = outs.filter(function (o) { return o.stage === 'exhausted'; }).length;
                box.textContent = '升级检查完成：新升级 ' + esc + ' 条，标记耗尽 ' + ex + ' 条。';
                toast('已检查到期回执');
                refresh();
            }).catch(function (e) { box.textContent = '失败：' + e.message; toast('检查失败：' + e.message); });
    });

    document.getElementById('liveStartBtn').addEventListener('click', function () {
        var btn = this;
        var situation = document.getElementById('liveSituation').value.trim();
        var box = document.getElementById('liveResult');
        if (!situation) { toast('请填写现场情境（模型据此现场生成开场与每轮回应）'); return; }
        if (!window.confirm('将开始 L3 现场多轮对话：通过本机扬声器现场生成开场并临时提高音量，会话期间保持租约，结束/超时/交回时恢复现场并通知管理员。继续？')) return;
        btn.disabled = true;
        box.textContent = '正在生成开场并启动现场对话…';
        fetch('/api/mind/live/start', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                situation: situation,
                purpose: document.getElementById('livePurpose').value,
                loud: document.getElementById('liveLoud').checked,
                max_turns: Number(document.getElementById('liveMaxTurns').value || 4),
                max_seconds: Number(document.getElementById('liveMaxSeconds').value || 120)
            })
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '启动失败');
            var res = data.result || {};
            liveSessionId = res.session_id || null;
            box.textContent = '已开始现场对话：' + (res.opening_text || '') + '（会话 ' + (res.session_id || '') + '，最多 ' + (res.max_turns || 0) + ' 轮）';
            toast('现场对话已开始');
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            box.textContent = '失败：' + e.message;
            toast('启动现场对话失败：' + e.message);
        });
    });

    document.getElementById('liveTurnBtn').addEventListener('click', function () {
        var sid = liveSessionId;
        var input = document.getElementById('liveUtterance');
        var utterance = input.value.trim();
        var box = document.getElementById('liveResult');
        if (!sid) { toast('当前没有进行中的现场对话'); return; }
        var audioB64 = liveAudioB64;
        var audioFormat = liveAudioFormat || 'wav';
        if (!utterance && !audioB64) { toast('请输入现场人员说的话，或先选择音频/录音'); return; }
        var btn = this;
        btn.disabled = true;
        box.textContent = audioB64 ? '正在转写现场音频并生成回应…' : '正在生成现场回应并播报…';
        var turnBody = audioB64
            ? { utterance: utterance, audio_b64: audioB64, audio_format: audioFormat }
            : { utterance: utterance };
        fetch('/api/mind/live/' + encodeURIComponent(sid) + '/turn', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(turnBody)
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            input.value = '';
            if (data && data.status === 'ok') {
                if (audioB64) {
                    liveAudioB64 = '';
                    liveAudioFormat = '';
                    document.getElementById('liveAudioFile').value = '';
                    setLiveAudio('', '', '');
                }
            }
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '回应失败');
            var res = data.result || {};
            if (res.handback) {
                box.textContent = (res.reply ? ('已回应：' + res.reply + '。') : '') +
                    (res.message || '现场对话已结束并交回管理员') +
                    (res.handback_reason ? '（原因：' + (LIVE_END_LABELS[res.handback_reason] || res.handback_reason) + '）' : '');
                toast('现场对话已结束并交回管理员');
            } else {
                box.textContent = '已回应：' + (res.reply || '') + '（剩余轮次 ' + (res.turns_left || 0) + '）';
            }
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            box.textContent = '失败：' + e.message;
            toast('现场回应失败：' + e.message);
            refresh();
        });
    });

    document.getElementById('liveEndBtn').addEventListener('click', function () {
        var sid = liveSessionId;
        if (!sid) return;
        if (!window.confirm('立即结束现场对话、恢复现场并交回管理员？')) return;
        fetch('/api/mind/live/' + encodeURIComponent(sid) + '/end', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ reason: 'admin_stopped' })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '结束失败');
            var sess = (data.result && data.result.session) || {};
            var restore = sess.restore || {};
            var sceneText = restore.ok === false ? '现场音量恢复失败，请立即人工检查并恢复'
                : (restore.skipped || restore.ok === null || restore.ok === undefined ? '未调整现场音量' : '现场音量已恢复');
            document.getElementById('liveResult').textContent = '现场对话已结束：' + sceneText + '，已释放租约并交回管理员。';
            toast(restore.ok === false ? '已结束现场对话，但音量恢复失败，请人工检查' : '已结束现场对话');
            refresh();
        }).catch(function (e) { toast('结束失败：' + e.message); });
    });

    document.getElementById('speakRun').addEventListener('click', function () {
        var btn = this;
        var payload = {
            purpose: document.getElementById('speakPurpose').value,
            situation: document.getElementById('speakSituation').value.trim(),
            text: document.getElementById('speakText').value.trim(),
            loud: document.getElementById('speakLoud').checked
        };
        var proposeMode = document.getElementById('speakPropose').checked;
        var box = document.getElementById('speakResult');
        if (!payload.text && !payload.situation) {
            toast('请填写情境描述，或直接填写要播报的文本');
            return;
        }
        if (proposeMode) {
            if (!window.confirm('提交为 L3 现场警示喊话请求（待批准）；需管理员已授权，且由管理员在动作账本中批准后才会执行。继续？')) return;
            btn.disabled = true;
            box.textContent = '正在提交待批准请求…';
            fetch('/api/mind/actions/propose', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    action: 'speak.warn', situation: payload.situation, text: payload.text,
                    purpose: payload.purpose || 'warn', loud: payload.loud, reason: '页面手动提出'
                })
            }).then(function (r) { return r.json(); }).then(function (data) {
                btn.disabled = false;
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '提交失败');
                box.textContent = '已提交待批准：' + ((data.result && data.result.action_id) || '') + '，请在右侧「动作账本」中批准或拒绝。';
                toast('已提交待批准请求');
                refresh();
            }).catch(function (e) {
                btn.disabled = false;
                box.textContent = '失败：' + e.message;
                toast('提交失败：' + e.message);
            });
            return;
        }
        var tip = payload.loud
            ? '将通过本机扬声器现场合成并播报；播报期间临时提高音量并取消静音，结束后恢复原状态。继续？'
            : '将通过本机扬声器现场合成并播报。继续？';
        if (!window.confirm(tip)) return;
        btn.disabled = true;
        box.textContent = '正在现场生成并发音…';
        fetch('/api/mind/speak', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '播报失败');
            var res = data.result || {};
            var text = '已播报：' + (res.text || '') + '（引擎 ' + (res.engine || '—') + '，耗时 ' + (res.duration_ms || 0) + ' ms）';
            var snap = res.volume_snapshot || {};
            var silentHint = '';
            if (!res.loud && snap.supported && (snap.muted || snap.level === 0)) {
                silentHint = ' 注意：系统当前' + (snap.muted ? '处于静音' : '音量为 0') + '，未勾选「提高音量播报」时现场可能听不到。';
            }
            box.textContent = text + ' 现场状态：' + ((res.restore && res.restore.skipped) ? '未调整音量' : ((res.restore && res.restore.ok) ? '音量已恢复' : '恢复异常，请检查')) + silentHint;
            toast(silentHint ? '已播报（当前系统静音/音量为 0）' : '已播报');
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            box.textContent = '失败：' + e.message;
            toast('播报失败：' + e.message);
        });
    });

    // -- 治理策略保存 / 健康检查 / 技能迁移 ----------------------------------
    function parseJsonInput(id, fallback, label) {
        var raw = String(document.getElementById(id).value || '').trim();
        if (!raw) return fallback;
        try {
            var value = JSON.parse(raw);
            if (fallback && Array.isArray(fallback) && !Array.isArray(value)) throw new Error('需要数组');
            return value;
        } catch (e) {
            throw new Error(label + ' 不是合法 JSON：' + e.message);
        }
    }

    document.getElementById('govSave').addEventListener('click', function () {
        var btn = this;
        var box = document.getElementById('govResult');
        var payload;
        try {
            payload = {
                goals: parseJsonInput('govGoals', [], '关注目标'),
                quiet_hours: {
                    enabled: document.getElementById('govQuietEnabled').checked,
                    start: Number(document.getElementById('govQuietStart').value || 22),
                    end: Number(document.getElementById('govQuietEnd').value || 7),
                    critical_bypass: document.getElementById('govCriticalBypass').checked
                },
                dual_control_actions: document.getElementById('govDualActions').value.split(/[,，\s]+/).filter(function (x) { return !!x; }),
                on_call_schedule: parseJsonInput('govOnCall', [], '值班表'),
                on_site_roster: parseJsonInput('govRoster', [], '现场名册'),
                daily_report_enabled: document.getElementById('govDailyReport').checked,
                daily_report_hour: Number(document.getElementById('govDailyHour').value || 9),
                health_interval_seconds: Number(document.getElementById('govHealthInterval').value || 300),
                log_error_threshold: Number(document.getElementById('govLogThreshold').value || 20),
                live_audio_retention_days: Number(document.getElementById('govAudioRetention').value || 0),
                llm_skill_induction: document.getElementById('govLlmSkill').checked,
                qt_events_enabled: document.getElementById('govQtEvents').checked,
                autonomy_enabled: document.getElementById('govAutonomyEnabled').checked,
                autonomy_interval_seconds: Number(document.getElementById('govAutonomyInterval').value || 1800),
                autonomy_llm: document.getElementById('govAutonomyLlm').checked,
                autonomy_max_goals: Number(document.getElementById('govAutonomyMaxGoals').value || 2),
                autonomy_max_hypotheses: Number(document.getElementById('govAutonomyMaxHyp').value || 4),
                autonomy_plan_horizon_days: Number(document.getElementById('govAutonomyHorizon').value || 7)
            };
        } catch (e) {
            box.textContent = '失败：' + e.message;
            toast(e.message);
            return;
        }
        btn.disabled = true;
        box.textContent = '正在保存治理策略…';
        fetch('/api/mind/governance', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '保存失败');
            var updated = (data.result && data.result.updated) || [];
            box.textContent = '已保存治理策略，更新字段：' + updated.join(', ') + '（已写入规则审计）。';
            toast('治理策略已保存');
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            box.textContent = '失败：' + e.message;
            toast('保存失败：' + e.message);
        });
    });

    document.getElementById('healthRun').addEventListener('click', function () {
        var btn = this;
        btn.disabled = true;
        fetch('/api/mind/health/run', { method: 'POST', credentials: 'same-origin' })
            .then(function (r) { return r.json(); }).then(function (data) {
                btn.disabled = false;
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '健康检查失败');
                var h = data.health || {};
                toast(h.ok ? '健康检查通过' : ('健康检查发现异常 ' + ((h.anomalies || []).length) + ' 项'));
                refresh();
            }).catch(function (e) {
                btn.disabled = false;
                toast('健康检查失败：' + e.message);
            });
    });

    document.getElementById('skillsExport').addEventListener('click', function () {
        var node = document.getElementById('skillExportNode').value.trim();
        var box = document.getElementById('skillsResult');
        fetch('/api/mind/skills/export' + (node ? ('?node=' + encodeURIComponent(node)) : ''), { credentials: 'same-origin' })
            .then(function (r) { return r.json(); }).then(function (data) {
                if (!data || data.status !== 'ok') throw new Error((data && data.error) || '导出失败');
                var pkg = data.package || {};
                document.getElementById('skillPackageBox').value = JSON.stringify(pkg, null, 2);
                box.textContent = '已导出技能包：规则 ' + ((pkg.rules || []).length) + ' 条，程序记忆 ' +
                    ((pkg.memories || []).length) + ' 条（节点 ' + (pkg.source_node || '全部') + '）。';
                toast('技能包已导出到文本框');
            }).catch(function (e) { box.textContent = '失败：' + e.message; toast('导出失败：' + e.message); });
    });

    document.getElementById('skillImportFile').addEventListener('change', function () {
        var file = this.files && this.files[0];
        if (!file) return;
        if (file.size > 2 * 1024 * 1024) {
            toast('技能包文件过大（上限 2 MB）');
            this.value = '';
            return;
        }
        var reader = new FileReader();
        reader.onload = function () {
            document.getElementById('skillPackageBox').value = String(reader.result || '');
            toast('已读取技能包文件，可修改后再导入');
        };
        reader.readAsText(file);
    });

    document.getElementById('skillsImport').addEventListener('click', function () {
        var box = document.getElementById('skillsResult');
        var pkg;
        try {
            pkg = JSON.parse(String(document.getElementById('skillPackageBox').value || '').trim());
        } catch (e) {
            toast('技能包不是合法 JSON');
            box.textContent = '失败：技能包不是合法 JSON';
            return;
        }
        if (!window.confirm('导入技能包只会生成影子提案（需管理员晋升才生效），并写入经验记忆。继续？')) return;
        var node = document.getElementById('skillImportNode').value.trim();
        fetch('/api/mind/skills/import', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ package: pkg, node: node })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '导入失败');
            var res = data.result || {};
            box.textContent = '导入完成：影子提案 ' + (res.proposal_count || 0) + ' 条，跳过 ' +
                (res.skipped || 0) + ' 条，经验记忆 ' + (res.memories_imported || 0) + ' 条。请在影子提案中审核晋升。';
            toast('技能包已导入（仅影子提案）');
            refresh();
        }).catch(function (e) { box.textContent = '失败：' + e.message; toast('导入失败：' + e.message); });
    });

    // -- 现场对话音频输入（文件上传 / 浏览器录音） ---------------------------
    var liveAudioB64 = '';
    var liveAudioFormat = '';
    var liveRecorder = null;
    var liveRecChunks = [];
    var liveRecStream = null;

    function setLiveAudio(b64, fmt, label) {
        liveAudioB64 = b64 || '';
        liveAudioFormat = fmt || '';
        document.getElementById('liveAudioStatus').textContent = liveAudioB64
            ? ('待提交音频：' + label + '（格 ' + liveAudioFormat + '，' + Math.round(liveAudioB64.length * 3 / 4 / 1024) + ' KB）')
            : '未选择音频：可直接输入文字；选择音频文件或点「浏览器录音」提交本轮到 turn 接口做 STT 转写（云端模型服务 → 本地 faster-whisper/vosk 降级；远端节点麦克风暂未接入）。';
    }

    document.getElementById('liveAudioFile').addEventListener('change', function () {
        var file = this.files && this.files[0];
        if (!file) { setLiveAudio('', '', ''); return; }
        if (file.size > 8 * 1024 * 1024) {
            toast('音频文件过大（上限 8 MB）');
            this.value = '';
            setLiveAudio('', '', '');
            return;
        }
        var ext = (file.name.split('.').pop() || 'wav').toLowerCase().replace(/[^a-z0-9]/g, '') || 'wav';
        var reader = new FileReader();
        reader.onload = function () {
            var result = String(reader.result || '');
            var comma = result.indexOf(',');
            setLiveAudio(comma >= 0 ? result.slice(comma + 1) : '', ext, file.name);
        };
        reader.readAsDataURL(file);
    });

    document.getElementById('liveRecBtn').addEventListener('click', function () {
        var btn = this;
        if (liveRecorder && liveRecorder.state === 'recording') {
            liveRecorder.stop();
            return;
        }
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof window.MediaRecorder === 'undefined') {
            toast('当前浏览器或非安全上下文（需 HTTPS 或 localhost）不支持录音');
            return;
        }
        navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
            liveRecStream = stream;
            liveRecChunks = [];
            liveRecorder = new window.MediaRecorder(stream);
            liveRecorder.ondataavailable = function (ev) { if (ev.data && ev.data.size) liveRecChunks.push(ev.data); };
            liveRecorder.onstop = function () {
                try { stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { /* ignore */ }
                liveRecorder = null;
                liveRecStream = null;
                btn.innerHTML = '<i class="fas fa-microphone"></i> 浏览器录音';
                var mime = (liveRecChunks[0] && liveRecChunks[0].type) || 'audio/webm';
                var fmt = mime.indexOf('ogg') >= 0 ? 'ogg' : (mime.indexOf('mp4') >= 0 ? 'mp4' : 'webm');
                var blob = new Blob(liveRecChunks, { type: mime });
                if (!blob.size) { toast('没有录到声音'); return; }
                var reader = new FileReader();
                reader.onload = function () {
                    var result = String(reader.result || '');
                    var comma = result.indexOf(',');
                    setLiveAudio(comma >= 0 ? result.slice(comma + 1) : '', fmt, '浏览器录音 ' + Math.round(blob.size / 1024) + ' KB');
                    toast('录音完成，点击「生成回应并播报」提交转写');
                };
                reader.readAsDataURL(blob);
            };
            liveRecorder.start();
            btn.innerHTML = '<i class="fas fa-stop"></i> 停止录音';
            toast('正在录音，再次点击停止');
        }).catch(function (e) {
            toast('无法使用麦克风：' + (e && e.message ? e.message : e));
        });
    });

    // -- 远端边缘节点麦克风听写（异步命令 + 轮询） ---------------------------
    document.getElementById('liveListenBtn').addEventListener('click', function () {
        var btn = this;
        var box = document.getElementById('liveResult');
        var sid = state && state.live && state.live.session ? state.live.session.id : '';
        if (!sid) { toast('当前没有进行中的现场对话'); return; }
        var seconds = Number(document.getElementById('liveListenSec').value || 4);
        btn.disabled = true;
        box.textContent = '正在下发远端听写命令，等待边缘节点麦克风采集…';
        fetch('/api/mind/live/' + encodeURIComponent(sid) + '/listen', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ seconds: seconds })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '下发失败');
            var cid = data.result && data.result.command_id;
            if (!cid) throw new Error('缺少远端命令编号');
            var startedAt = Date.now();
            var poll = function () {
                fetch('/api/mind/live/' + encodeURIComponent(sid) + '/listen/' + encodeURIComponent(cid), {
                    credentials: 'same-origin'
                }).then(function (r) { return r.json(); }).then(function (res) {
                    if (!res || res.status !== 'ok') throw new Error((res && res.error) || '远端听写失败');
                    if (res.pending) {
                        if (Date.now() - startedAt > 45000) throw new Error('等待边缘节点超时');
                        box.textContent = '边缘节点正在采集/回传音频（命令 ' + cid + '）…';
                        setTimeout(poll, 1500);
                        return;
                    }
                    btn.disabled = false;
                    var out = res.result || {};
                    box.textContent = '远端听写完成：' + (out.reply || out.message || (out.ok ? '已采集并转写' : '失败'));
                    toast(out.handback ? '远端对话已结束并交回管理员' : '远端现场回应已下发播报');
                    refresh();
                }).catch(function (e) {
                    btn.disabled = false;
                    box.textContent = '远端听写失败：' + e.message;
                    toast('远端听写失败：' + e.message);
                });
            };
            poll();
        }).catch(function (e) {
            btn.disabled = false;
            box.textContent = '失败：' + e.message;
            toast('远端听写失败：' + e.message);
        });
    });

    // -- 自主审议与内驱目标（P7） ---------------------------------------------
    document.getElementById('autonomyRun').addEventListener('click', function () {
        var btn = this;
        var box = document.getElementById('autonomyResult');
        btn.disabled = true;
        if (box) box.textContent = '正在执行一轮自主审议（只读汇总 + 可选模型思考/提案）…';
        fetch('/api/mind/autonomy/cycle', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' }, body: '{}'
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '自主审议失败');
            var res = data.result || {};
            var msg = '已自主审议：思考「' + String(res.thought || '').slice(0, 80) + '」；新候选目标 ' +
                ((res.goals_proposed || []).length) + ' 个，新增假设 ' + ((res.hypotheses_added || []).length) +
                ' 条，新建计划 ' + ((res.plans_created || []).length) + ' 个，验证 ' + ((res.verifications || []).length) + ' 次。';
            if (box) box.textContent = msg;
            toast('自主审议完成');
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            if (box) box.textContent = '失败：' + e.message;
            toast('自主审议失败：' + e.message);
        });
    });

    document.getElementById('autonomyGoals').addEventListener('click', function (e) {
        var btn = e.target && e.target.closest ? e.target.closest('button[data-goal-action]') : null;
        if (!btn) return;
        var gid = btn.getAttribute('data-goal-id') || '';
        var action = btn.getAttribute('data-goal-action') || '';
        if (!gid || !action) return;
        if ((action === 'reject' || action === 'complete') &&
            !window.confirm('确认对目标「' + gid + '」执行 ' + action + '？')) return;
        btn.disabled = true;
        fetch('/api/mind/autonomy/goals/' + encodeURIComponent(gid) + '/' + encodeURIComponent(action), {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ note: '' })
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '操作失败');
            if (action === 'approve') {
                toast((data.result && data.plan) ? '目标已批准，已自动生成跨天计划' : '目标已批准/恢复');
            } else {
                toast('目标状态已更新');
            }
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            toast('操作失败：' + e.message);
        });
    });

    document.getElementById('autonomyPlans').addEventListener('click', function (e) {
        var btn = e.target && e.target.closest ? e.target.closest('button[data-step-status]') : null;
        if (!btn) return;
        var pid = btn.getAttribute('data-plan-id') || '';
        var sid = btn.getAttribute('data-step-id') || '';
        var status = btn.getAttribute('data-step-status') || '';
        if (!pid || !sid || !status) return;
        btn.disabled = true;
        fetch('/api/mind/autonomy/plans/' + encodeURIComponent(pid) + '/steps/' + encodeURIComponent(sid), {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: status, note: '' })
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '更新失败');
            toast('计划步骤已更新为「' + (STEP_STATUS_LABELS[status] || status) + '」');
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            toast('更新失败：' + e.message);
        });
    });

    document.getElementById('autonomyHypotheses').addEventListener('click', function (e) {
        var btn = e.target && e.target.closest ? e.target.closest('button[data-verify-id]') : null;
        if (!btn) return;
        var hid = btn.getAttribute('data-verify-id') || '';
        if (!hid) return;
        btn.disabled = true;
        fetch('/api/mind/autonomy/hypotheses/' + encodeURIComponent(hid) + '/verify', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' }, body: '{}'
        }).then(function (r) { return r.json(); }).then(function (data) {
            btn.disabled = false;
            if (!data || data.status !== 'ok') throw new Error((data && data.error) || '验证失败');
            var res = data.result || {};
            toast('假设验证完成：' + (HYP_STATUS_LABELS[res.verdict] || res.verdict || '已更新'));
            refresh();
        }).catch(function (e) {
            btn.disabled = false;
            toast('验证失败：' + e.message);
        });
    });

    renderAll();
})();
