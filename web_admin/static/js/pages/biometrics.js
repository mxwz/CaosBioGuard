/* Externalized page script (strict script-src CSP compliant). */
(function () {
    const API = '/api/biometrics';
    let specs = [];
    let enrollWizard = null;
    let verifyPad = null;
    let stylePad = null;
    let styleSeq = 0;
    const CHANNEL_LABELS = {mouse: '鼠标', touchpad: '触控板', touch: '触摸屏', pen: '触控笔/手写笔', default: '通用静态'};

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    async function call(path, opts) {
        const res = await fetch(API + path, Object.assign({credentials: 'same-origin'}, opts || {}));
        const data = await res.json().catch(() => ({status: 'error', error: '返回格式错误'}));
        if (!res.ok || data.status === 'error') throw new Error(data.error || ('HTTP ' + res.status));
        return data;
    }

    function fillModalities() {
        const enroll = document.getElementById('enrollModality');
        const verify = document.getElementById('verifyModality');
        const opts = specs.filter(s => s.name !== 'face').map(s =>
            '<option value="' + s.name + '"' + (s.name === 'signature' ? ' selected' : '') + '>' +
            s.label + (s.available ? '' : '（不可用）') + '</option>'
        ).join('');
        enroll.innerHTML = opts;
        verify.innerHTML = opts;
        syncHint();
        syncVerifyHint();
    }

    function ensureEnrollWizard() {
        if (enrollWizard || !window.CaosSignatureWizard) return;
        enrollWizard = new window.CaosSignatureWizard(document.getElementById('enrollSignatureWizardHost'), {
            default_policy: 'smart'
        });
    }

    function destroyEnrollWizard() {
        if (enrollWizard) {
            try { enrollWizard.destroy(); } catch (e) { /* ignore */ }
            enrollWizard = null;
        }
    }

    function syncHint() {
        const m = document.getElementById('enrollModality').value;
        const file = document.getElementById('enrollFile');
        const hint = document.getElementById('hint');
        const wrap = document.getElementById('strokeWrap');
        const sigPanel = document.getElementById('enrollSignaturePanel');
        const isSig = m === 'signature';
        wrap.classList.toggle('d-none', !isSig);
        sigPanel.classList.toggle('d-none', !isSig);
        file.required = false;
        if (isSig) {
            ensureEnrollWizard();
            file.accept = 'image/*,.json';
            document.getElementById('enrollFileLabel').textContent = '备选样本文件（若上方向导已采样本则优先用向导）';
            hint.textContent = '推荐直接用上方分通道向导手写校准；也可上传签名图片（PNG/JPG）或校准 JSON。';
        } else {
            destroyEnrollWizard();
            document.getElementById('enrollFileLabel').textContent = '样本文件';
            file.required = true;
            if (m === 'voiceprint') { file.accept = '.wav,audio/wav'; hint.textContent = '上传 16kHz 左右单声道 WAV。'; }
            else if (m === 'gait') { file.accept = 'video/*,.mp4,.avi,.mov'; hint.textContent = '上传 3~8 秒、全身入镜的步态视频。'; }
            else { file.accept = 'image/*'; hint.textContent = '上传清晰的单张图片。'; }
        }
    }

    function syncVerifyHint() {
        const m = document.getElementById('verifyModality').value;
        const panel = document.getElementById('verifySignaturePanel');
        const isSig = m === 'signature';
        panel.classList.toggle('d-none', !isSig);
        if (isSig && !verifyPad && window.CaosSignaturePad) {
            verifyPad = new window.CaosSignaturePad(document.getElementById('verifySigPadHost'), {
                allowed_channel: 'mouse', channel_selector: true, toolbar: true
            });
        }
    }

    function comparisonHtml(m) {
        const details = (m && m.details) || {};
        const comp = details.comparison;
        let html = '';
        if (comp) {
            const chText = CHANNEL_LABELS[comp.matched_channel] || '通用';
            const cross = comp.cross_channel
                ? '<div class="small text-warning mt-1"><i class="fas fa-triangle-exclamation me-1"></i>跨输入方式比对（基准通道与当前书写方式不同），建议分别录入对应通道的签名</div>' : '';
            html += '<div class="small mt-2">比对方式：' + esc(comp.mode || '—') +
                ' · 匹配通道：' + esc(chText) + '</div>' + cross;
            const parts = [
                ['字形静态', comp.static_score],
                ['笔序轨迹', comp.traj_score],
                ['书写节奏', comp.rhythm_score]
            ].filter(x => x[1] != null);
            if (parts.length) {
                html += '<div class="small mt-1">' + parts.map(x => esc(x[0]) + ' ' + Number(x[1]).toFixed(3)).join(' · ') + '</div>';
            }
        }
        const fb = details.style_feedback || [];
        if (fb.length) {
            html += '<ul class="small mb-0 mt-2 ps-3">' + fb.map(t => '<li>' + esc(t) + '</li>').join('') + '</ul>';
        }
        return html;
    }

    function renderVerifyOut(out) {
        const m = (out && out.match) || {};
        const ok = !!(out && out.passed);
        const reason = (m.details && m.details.reason) || '';
        document.getElementById('verifyResult').innerHTML =
            '<div class="alert ' + (ok ? 'alert-success' : 'alert-warning') + ' mb-0">' +
            (ok ? '<i class="fas fa-circle-check me-2"></i>匹配：<b>' + esc(m.subject) + '</b>'
                : '<i class="fas fa-circle-xmark me-2"></i>未匹配') +
            '<div class="small mt-1">score=' + (m.score != null ? Number(m.score).toFixed(3) : '—') +
            (reason ? ' · ' + esc(reason) : '') + '</div>' + comparisonHtml(m) + '</div>';
    }

    function refreshStyleSubjects(subjects) {
        const sel = document.getElementById('styleSubject');
        const prev = sel.value;
        const sigUsers = (subjects || []).filter(s => (s.modalities || []).indexOf('signature') !== -1);
        sel.innerHTML = sigUsers.length
            ? sigUsers.map(s => '<option value="' + esc(s.subject) + '">' + esc(s.subject) + '</option>').join('')
            : '<option value="">（尚无签名模板）</option>';
        if (prev && sigUsers.some(s => s.subject === prev)) sel.value = prev;
    }

    async function loadAll() {
        try {
            const healthBody = await call('/health');
            const health = healthBody.data;
            document.getElementById('statEngines').textContent = health.available + ' / ' + health.engines;
            document.getElementById('statStore').textContent = health.store.encrypted ? 'SQLite · 加密' : 'SQLite';
            specs = (await call('/modalities')).data;
            fillModalities();
            document.getElementById('modalityGrid').innerHTML = specs.map(s =>
                '<div class="modality-chip"><div class="name"><span class="dot ' + (s.available ? '' : 'off') + '"></span>' + esc(s.label) + '</div>' +
                '<div class="tag mt-1">' + esc(s.name) + ' · 阈值 ' + (s.default_threshold != null ? Number(s.default_threshold).toFixed(2) : '—') + '</div>' +
                '<div class="tag">' + (s.available ? '引擎就绪' : '依赖缺失') + '</div></div>'
            ).join('');
            const stats = (await call('/stats')).data;
            document.getElementById('statTemplates').textContent = stats.total || 0;
            const subjects = (await call('/subjects')).data;
            document.getElementById('statSubjects').textContent = subjects.length;
            document.getElementById('subjectCount').textContent = subjects.length + ' 人';
            document.getElementById('subjectRows').innerHTML = subjects.length ? subjects.map(s =>
                '<tr><td class="fw-semibold">' + esc(s.subject) + '</td><td>' + (s.modalities || []).map(m => '<span class="badge text-bg-secondary me-1">' + esc(m) + '</span>').join('') +
                '</td><td class="text-end"><button class="btn btn-sm btn-outline-danger" data-del="' + esc(s.subject) + '"><i class="fas fa-trash"></i></button></td></tr>'
            ).join('') : '<tr><td colspan="3" class="text-center text-muted py-4">尚无模板</td></tr>';
            refreshStyleSubjects(subjects);
        } catch (e) {
            document.getElementById('modalityGrid').innerHTML = '<span class="text-danger">' + esc(e.message) + '</span>';
        }
    }

    document.getElementById('refreshBtn').addEventListener('click', loadAll);
    document.getElementById('enrollModality').addEventListener('change', syncHint);
    document.getElementById('verifyModality').addEventListener('change', syncVerifyHint);

    document.getElementById('enrollForm').addEventListener('submit', async function (ev) {
        ev.preventDefault();
        const outEl = document.getElementById('enrollResult');
        const fd = new FormData(ev.target);
        const modality = String(fd.get('modality') || '');
        const subject = String(fd.get('subject') || '').trim();
        try {
            if (modality === 'signature' && enrollWizard) {
                const bundle = enrollWizard.build_bundle();
                if (Object.keys(bundle.channels).length) {
                    const chk = enrollWizard.canSubmit();
                    if (!chk.ok) { outEl.textContent = '分通道校准未完成：' + chk.message; return; }
                    const body = await call('/enroll', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({modality: 'signature', subject: subject, payload: bundle})
                    });
                    const d = body.data || {};
                    outEl.textContent = '分通道校准注册成功！\n质量分：' + Number(d.quality || 0).toFixed(3) +
                        '\n各通道基准数：' + Object.entries((d.detail && d.detail.channels) || {})
                            .map(([k, v]) => (CHANNEL_LABELS[k] || k) + ' ' + v.count + ' 份').join('、');
                    loadAll();
                    return;
                }
            }
            if (fd.get('strokes')) {
                try { fd.set('strokes', JSON.stringify(JSON.parse(fd.get('strokes')))); } catch (e) {
                    outEl.textContent = '签名轨迹不是合法 JSON';
                    return;
                }
            }
            const res = await fetch(API + '/enroll', {method: 'POST', body: fd, credentials: 'same-origin'});
            const body = await res.json();
            if (!res.ok || body.status === 'error') throw new Error(body.error || ('HTTP ' + res.status));
            outEl.textContent = JSON.stringify(body.data, null, 2);
            loadAll();
        } catch (e) {
            outEl.textContent = '注册失败：' + e.message;
        }
    });

    document.getElementById('verifyForm').addEventListener('submit', async function (ev) {
        ev.preventDefault();
        const fd = new FormData(ev.target);
        try {
            const res = await fetch(API + '/verify', {method: 'POST', body: fd, credentials: 'same-origin'});
            const body = await res.json();
            if (!res.ok || body.status === 'error') throw new Error(body.error || ('HTTP ' + res.status));
            renderVerifyOut(body.data);
        } catch (e) {
            document.getElementById('verifyResult').innerHTML = '<div class="alert alert-danger mb-0">' + esc(e.message) + '</div>';
        }
    });

    document.getElementById('verifySigBtn').addEventListener('click', async function () {
        if (!verifyPad) return;
        const chk = verifyPad.local_check();
        if (!chk.ok) {
            document.getElementById('verifyResult').innerHTML = '<div class="alert alert-warning mb-0">' + esc(chk.message) + '</div>';
            return;
        }
        try {
            const res = await fetch(API + '/verify', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({modality: 'signature', payload: verifyPad.get_payload()})
            });
            const body = await res.json();
            if (!res.ok || body.status === 'error') throw new Error(body.error || ('HTTP ' + res.status));
            renderVerifyOut(body.data);
        } catch (e) {
            document.getElementById('verifyResult').innerHTML = '<div class="alert alert-danger mb-0">' + esc(e.message) + '</div>';
        }
    });

    /* ---------------- 签名风格校对（叠影） ---------------- */
    stylePad = new window.CaosSignaturePad(document.getElementById('stylePadHost'), {
        allowed_channel: 'mouse', channel_selector: true, toolbar: true
    });

    function scoreBar(label, val) {
        if (val == null) return '';
        const pct = Math.max(0, Math.min(100, Math.round(Number(val) * 100)));
        return '<div class="caos-sig-score-bar"><div>' + esc(label) + ' <strong>' + pct + '%</strong></div>' +
            '<div class="bar-track"><div class="bar-fill" style="width:' + pct + '%"></div></div></div>';
    }

    async function runStyleCheck(keepInk) {
        const subject = document.getElementById('styleSubject').value;
        const box = document.getElementById('styleResult');
        if (!subject) { box.innerHTML = '<div class="alert alert-warning mb-0">请先选择已录入签名的主体。</div>'; return; }
        const chk = stylePad.local_check();
        if (!chk.ok) { box.innerHTML = '<div class="alert alert-warning mb-0">' + esc(chk.message) + '</div>'; return; }
        const seq = ++styleSeq;
        const payload = stylePad.get_payload();
        box.innerHTML = '<div class="text-muted">正在比对签名风格与重建参考叠影…</div>';
        try {
            const res = await fetch(API + '/signature/style-check', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({subject: subject, sample: payload})
            });
            const data = await res.json().catch(() => ({}));
            if (seq !== styleSeq || subject !== document.getElementById('styleSubject').value) return;
            if (!res.ok || data.status === 'error') throw new Error(data.error || ('HTTP ' + res.status));
            const comp = data.comparison || {};
            if (data.reference && Array.isArray(data.reference.traces)) {
                stylePad.set_reference_traces(data.reference.traces);
            }
            const fb = data.feedback || [];
            const qIssues = (data.quality && data.quality.issues) || [];
            box.innerHTML =
                '<div class="d-flex align-items-center justify-content-between flex-wrap gap-2 mb-2">' +
                    '<div><span class="fs-4 fw-bold">' + Number(data.score || 0).toFixed(3) + '</span>' +
                    '<span class="text-muted small ms-1">/ 阈值 ' + Number(data.threshold || 0).toFixed(2) + '</span></div>' +
                    '<span class="badge ' + (data.passed ? 'text-bg-success' : 'text-bg-warning') + '">' +
                        (data.passed ? '与基准风格一致' : '低于一致性阈值') + '</span>' +
                '</div>' +
                '<div class="small text-muted">匹配基准通道：' + esc(CHANNEL_LABELS[comp.matched_channel] || '通用') +
                    (comp.cross_channel ? '（跨输入方式比对）' : '（同通道基准）') + '</div>' +
                '<div class="caos-sig-score-bars">' +
                    scoreBar('字形静态', comp.static_score) +
                    scoreBar('笔序轨迹', comp.traj_score) +
                    scoreBar('书写节奏', comp.rhythm_score) +
                    (comp.pressure_score != null ? scoreBar('压感节奏', comp.pressure_score) : '') +
                '</div>' +
                (qIssues.length ? '<div class="alert alert-warning py-1 px-2 small">' + qIssues.map(esc).join('；') + '</div>' : '') +
                '<ul class="small ps-3 mb-2">' + (fb.length ? fb.map(t => '<li>' + esc(t) + '</li>').join('') : '<li>无额外建议</li>') + '</ul>' +
                '<div class="small text-muted">' + esc(data.disclaimer || '') + '</div>' +
                '<div class="small text-muted mt-1"><i class="fas fa-circle-info me-1"></i>画布中的淡灰虚线是参考基准叠影；点「保留叠影重写」可只清空笔迹、保留参考线再写一次。</div>';
        } catch (e) {
            if (seq !== styleSeq) return;
            box.innerHTML = '<div class="alert alert-danger mb-0">风格校对失败：' + esc(e.message) + '</div>';
        }
    }

    document.getElementById('styleRunBtn').addEventListener('click', () => runStyleCheck(false));
    document.getElementById('styleTraceBtn').addEventListener('click', () => {
        if (stylePad) stylePad.clear_ink(true);
    });
    document.getElementById('styleClearAllBtn').addEventListener('click', () => {
        if (stylePad) stylePad.clear();
    });
    document.getElementById('styleSubject').addEventListener('change', () => {
        styleSeq += 1;  // 使旧主体的迟到结果失效，并清掉旧主体叠影
        if (stylePad) stylePad.clear();
        document.getElementById('styleResult').innerHTML = '<div class="text-muted small">已切换主体，请试签后重新点击「开始风格校对」。</div>';
    });

    document.getElementById('subjectRows').addEventListener('click', async function (ev) {
        const btn = ev.target.closest('[data-del]');
        if (!btn) return;
        if (!confirm('删除 ' + btn.dataset.del + ' 的全部多模态模板？')) return;
        try {
            await call('/subjects/' + encodeURIComponent(btn.dataset.del), {method: 'DELETE'});
            loadAll();
        } catch (e) { alert('删除失败：' + e.message); }
    });

    loadAll();
})();
