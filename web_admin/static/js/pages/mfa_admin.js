/* 多因子认证策略与非人脸特征录入 / 校准页面脚本（严格 script-src 'self' 合规，零内联事件）。 */
(function () {
    'use strict';

    function $(id) { return document.getElementById(id); }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function setMsg(node, text, kind) {
        if (!node) return;
        node.className = 'small mt-1 ' + (kind === 'error' ? 'text-danger' : (kind === 'ok' ? 'text-success' : (kind === 'warn' ? 'text-warning' : 'text-muted')));
        node.textContent = text || '';
    }

    function post(path, body) {
        return fetch(path, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
            body: JSON.stringify(body || {})
        }).then(function (resp) {
            return resp.json().catch(function () { return {error: '响应解析失败 (HTTP ' + resp.status + ')'}; })
                .then(function (j) {
                    if (!resp.ok || j.status === 'error') {
                        var err = new Error(j.error || j.message || ('请求失败 (HTTP ' + resp.status + ')'));
                        err.status = resp.status;
                        err.data = j;
                        throw err;
                    }
                    return j.data !== undefined ? j.data : j;
                });
        });
    }

    function get(path) {
        return fetch(path, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
            .then(function (resp) {
                return resp.json().catch(function () { return {error: '响应解析失败'}; })
                    .then(function (j) {
                        if (!resp.ok || j.status === 'error') {
                            throw new Error(j.error || j.message || ('HTTP ' + resp.status));
                        }
                        return j.data !== undefined ? j.data : j;
                    });
            });
    }

    function errText(e) {
        return (e && e.message) ? e.message : String(e);
    }

    /* ---------- WAV 编码与录音 ---------- */
    function encodeWav16k(input, sampleRate) {
        var targetSr = 16000;
        var data;
        if (Math.abs(sampleRate - targetSr) < 1) {
            data = input;
        } else {
            // 先做一次简单抗混叠平滑再线性重采样到 16kHz
            var sm = new Float32Array(input.length);
            for (var i = 0; i < input.length; i++) {
                var a = input[Math.max(0, i - 1)];
                var b = input[i];
                var c = input[Math.min(input.length - 1, i + 1)];
                sm[i] = 0.25 * a + 0.5 * b + 0.25 * c;
            }
            var outLen = Math.max(1, Math.floor(input.length * targetSr / sampleRate));
            data = new Float32Array(outLen);
            var ratio = sampleRate / targetSr;
            for (var j = 0; j < outLen; j++) {
                var pos = j * ratio;
                var i0 = Math.floor(pos);
                var frac = pos - i0;
                var v0 = sm[Math.min(i0, sm.length - 1)];
                var v1 = sm[Math.min(i0 + 1, sm.length - 1)];
                data[j] = v0 + (v1 - v0) * frac;
            }
        }
        var n = data.length;
        var buf = new ArrayBuffer(44 + n * 2);
        var view = new DataView(buf);
        function wstr(off, s) { for (var k = 0; k < s.length; k++) view.setUint8(off + k, s.charCodeAt(k)); }
        wstr(0, 'RIFF');
        view.setUint32(4, 36 + n * 2, true);
        wstr(8, 'WAVE');
        wstr(12, 'fmt ');
        view.setUint32(16, 16, true);
        view.setUint16(20, 1, true);
        view.setUint16(22, 1, true);
        view.setUint32(24, targetSr, true);
        view.setUint32(28, targetSr * 2, true);
        view.setUint16(32, 2, true);
        view.setUint16(34, 16, true);
        wstr(36, 'data');
        view.setUint32(40, n * 2, true);
        var off = 44;
        for (var m = 0; m < n; m++) {
            var v = Math.max(-1, Math.min(1, data[m]));
            view.setInt16(off, v < 0 ? v * 0x8000 : v * 0x7FFF, true);
            off += 2;
        }
        return new Uint8Array(buf);
    }

    function bytesToDataUrl(bytes, mime) {
        var binary = '';
        var chunk = 0x8000;
        for (var i = 0; i < bytes.length; i += chunk) {
            binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
        }
        return 'data:' + (mime || 'audio/wav') + ';base64,' + btoa(binary);
    }

    function blobToDataUrl(blob) {
        return new Promise(function (resolve, reject) {
            var fr = new FileReader();
            fr.onload = function () { resolve(String(fr.result || '')); };
            fr.onerror = function () { reject(new Error('文件读取失败')); };
            fr.readAsDataURL(blob);
        });
    }

    function makeMicRecorder(stateLabelEl, btnEl, idleHtmlText, onDone) {
        var rt = {recording: false, ctx: null, stream: null, source: null, proc: null, sink: null, chunks: [], startedAt: 0, timer: null};

        function cleanup() {
            if (rt.timer) { clearInterval(rt.timer); rt.timer = null; }
            try { if (rt.proc) { rt.proc.disconnect(); rt.proc.onaudioprocess = null; } } catch (e) { /* ignore */ }
            try { if (rt.source) rt.source.disconnect(); } catch (e) { /* ignore */ }
            try { if (rt.sink) rt.sink.disconnect(); } catch (e) { /* ignore */ }
            try { if (rt.stream) rt.stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { /* ignore */ }
            try { if (rt.ctx) rt.ctx.close(); } catch (e) { /* ignore */ }
            rt.proc = null; rt.source = null; rt.sink = null; rt.stream = null; rt.ctx = null;
            rt.recording = false;
            if (btnEl) btnEl.textContent = idleHtmlText || '开始麦克风录音';
            if (stateLabelEl) stateLabelEl.textContent = '未在录音';
        }

        function toggle() {
            if (rt.recording) {
                var elapsed = (Date.now() - rt.startedAt) / 1000;
                var ctx = rt.ctx;
                var sr = (ctx && ctx.sampleRate) || 48000;
                var total = rt.chunks.reduce(function (s, c) { return s + c.length; }, 0);
                var merged = new Float32Array(total);
                var off = 0;
                rt.chunks.forEach(function (c) { merged.set(c, off); off += c.length; });
                cleanup();
                if (total < sr * 0.5) {
                    onDone({error: '录音太短（仅 ' + elapsed.toFixed(1) + ' 秒），请至少朗读 1 秒以上'});
                    return;
                }
                var wavBytes = encodeWav16k(merged, sr);
                onDone({dataUrl: bytesToDataUrl(wavBytes, 'audio/wav'), seconds: (total / sr).toFixed(1)});
                return;
            }
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                onDone({error: '当前浏览器不支持麦克风录音（需 HTTPS 或 localhost 环境）'});
                return;
            }
            navigator.mediaDevices.getUserMedia({audio: true}).then(function (stream) {
                var AC = window.AudioContext || window.webkitAudioContext;
                var ctx = new AC();
                var source = ctx.createMediaStreamSource(stream);
                var proc = ctx.createScriptProcessor(4096, 1, 1);
                var sink = ctx.createGain();
                sink.gain.value = 0;
                rt.chunks = [];
                rt.stream = stream; rt.ctx = ctx; rt.source = source; rt.proc = proc; rt.sink = sink;
                rt.startedAt = Date.now();
                proc.onaudioprocess = function (ev) {
                    if (!rt.recording) return;
                    var ch = ev.inputBuffer.getChannelData(0);
                    rt.chunks.push(new Float32Array(ch));
                };
                source.connect(proc);
                proc.connect(sink);
                sink.connect(ctx.destination);
                rt.recording = true;
                if (btnEl) btnEl.textContent = '停止录音（已录 0.0s）';
                if (stateLabelEl) stateLabelEl.textContent = '正在录音…请清晰朗读';
                rt.timer = setInterval(function () {
                    var s = ((Date.now() - rt.startedAt) / 1000).toFixed(1);
                    if (btnEl) btnEl.textContent = '停止录音（已录 ' + s + 's）';
                    if (s > 20) toggle();
                }, 200);
            }).catch(function (e) {
                cleanup();
                onDone({error: '无法打开麦克风：' + ((e && e.message) || e)});
            });
        }
        return {toggle: toggle, isRecording: function () { return rt.recording; }, cancel: cleanup};
    }

    /* ---------- 页面状态 ---------- */
    var state = {
        subject: '',
        catalog: [],
        policy: null,
        exprDraft: {op: 'and', children: []},
        voiceSettings: {},
        sigPad: null,
        sigSamples: [],
        sigThumbs: [],
        verifySigPad: null,
        voiceClips: [],          // [{name, dataUrl}]
        verifyAudioDataUrl: '',
        verifyChallengeId: '',
        calibBusy: false,
        nfcUid: '',
        verifyNfcUid: '',
        edgeHardware: {},
        fpCapture: null,
        fpBusy: false,
        fpHand: 'right',
        fpEnrolledSlots: [],
        fpLastSlot: '',
        totpPending: false,
        totpStatus: null
    };

    function activeSubject() {
        var typed = ($('mfaPersonInput').value || '').trim();
        var sel = ($('mfaPersonSelect').value || '').trim();
        return typed || sel || state.subject || '';
    }

    function ensureSubject(actionName) {
        var s = activeSubject();
        if (!s) {
            alert('请先选择或在输入框中填写人员姓名，再执行「' + actionName + '」。');
            if ($('mfaPersonInput')) $('mfaPersonInput').focus();
            return '';
        }
        state.subject = s;
        return s;
    }

    function badge(text, cls) {
        var b = el('span', 'badge ' + cls + ' ms-1', text);
        return b;
    }

    function edgeHwBadgeFor(key) {
        var eh = state.edgeHardware || {};
        var es = eh.edge_selectable || {};
        if (key === 'fingerprint') {
            return eh.fingerprint
                ? { text: '边缘指纹采集器：已就绪', cls: 'text-bg-success', ok: true }
                : { text: '边缘未检测到指纹采集器', cls: 'text-bg-warning', ok: false, hardNo: true };
        }
        if (key === 'palmprint' || key === 'vein' ||
            key === 'iris' || key === 'retina' || key === 'gait') {
            return { text: '边缘现场：未接实时采集控件', cls: 'text-bg-secondary', ok: false, hardNo: true };
        }
        if (key === 'voice_challenge' || key === 'voiceprint') {
            return eh.microphone
                ? { text: '边缘麦克风：已就绪', cls: 'text-bg-success', ok: true }
                : { text: '边缘未检测到麦克风', cls: 'text-bg-warning', ok: false, hardNo: true };
        }
        if (key === 'face') {
            return eh.camera
                ? { text: '边缘摄像头：已就绪', cls: 'text-bg-success', ok: true }
                : { text: '边缘摄像头：未检测到', cls: 'text-bg-secondary', ok: false };
        }
        if (key === 'signature') {
            return { text: '边缘现场书写：可用', cls: 'text-bg-success', ok: true };
        }
        if (key === 'nfc') {
            return eh.nfc_auto_reader
                ? { text: '边缘自动读卡器：已就绪', cls: 'text-bg-success', ok: true }
                : { text: '未接自动读卡器（可键盘刷卡）', cls: 'text-bg-warning', ok: true };
        }
        if (key === 'totp') {
            return { text: '边缘动态码输入：可用', cls: 'text-bg-success', ok: true };
        }
        return es[key] === false
            ? { text: '边缘当前不可用', cls: 'text-bg-warning', ok: false }
            : { text: '边缘可用', cls: 'text-bg-success', ok: true };
    }

    /* ---------- 组合策略表达式（支持嵌套 且/或） ---------- */
    var MAX_EXPR_UI_DEPTH = 4;
    var PASSIVE_FACTORS = ['face', 'nfc', 'fingerprint'];

    function factorDefByKey(key) {
        var found = null;
        (state.catalog || []).forEach(function (f) { if (f.key === key) found = f; });
        return found;
    }

    function factorLabelClient(key) {
        var f = factorDefByKey(key);
        return (f && f.label) ? f.label : key;
    }

    function selectableFactorKeys() {
        var out = [];
        (state.catalog || []).forEach(function (f) {
            if (f && f.selectable !== false && f.policy_selectable !== false && f.key !== 'voiceprint') out.push(f.key);
        });
        return out;
    }

    function cloneExpr(node) {
        if (!node) return null;
        try { return JSON.parse(JSON.stringify(node)); } catch (e) { return null; }
    }

    // 与后端 normalize_expr 同语义：拍平同操作嵌套、去重、折叠单项、过滤未知/不可选因子
    function cleanExpression(node) {
        if (!node || typeof node !== 'object') return null;
        if (node.factor) {
            var f = String(node.factor);
            return factorDefByKey(f) ? {factor: f} : null;
        }
        var op = (node.op === 'or') ? 'or' : ((node.op === 'and' || node.op === 'all') ? 'and' : '');
        if (!op || !Array.isArray(node.children)) return null;
        var kids = [];
        node.children.forEach(function (c) {
            var n = cleanExpression(c);
            if (!n) return;
            if (n.op === op) kids = kids.concat(n.children); else kids.push(n);
        });
        var uniq = [], seen = {};
        kids.forEach(function (k) {
            var sig = JSON.stringify(k);
            if (!seen[sig]) { seen[sig] = true; uniq.push(k); }
        });
        if (!uniq.length) return null;
        if (uniq.length === 1) return uniq[0];
        return {op: op, children: uniq};
    }

    function expressionLeaves(node, out) {
        out = out || [];
        if (!node || typeof node !== 'object') return out;
        if (node.factor) {
            if (out.indexOf(node.factor) < 0) out.push(node.factor);
            return out;
        }
        (node.children || []).forEach(function (c) { expressionLeaves(c, out); });
        return out;
    }

    function expressionHas(node, key) {
        return expressionLeaves(node).indexOf(key) >= 0;
    }

    function expressionText(node) {
        if (!node) return '';
        if (node.factor) return factorLabelClient(node.factor);
        var op = node.op === 'or' ? 'or' : 'and';
        var word = op === 'or' ? ' 或 ' : ' 且 ';
        return (node.children || []).map(function (c) {
            var t = expressionText(c);
            if (c && c.op && c.op !== op) t = '（' + t + '）';
            return t;
        }).filter(function (x) { return !!x; }).join(word);
    }

    function expressionEval(node, passFn) {
        if (!node) return false;
        if (node.factor) return !!passFn(node.factor);
        var kids = node.children || [];
        if (!kids.length) return false;
        if (node.op === 'or') return kids.some(function (c) { return expressionEval(c, passFn); });
        return kids.every(function (c) { return expressionEval(c, passFn); });
    }

    function expressionNfcUnsafe(node) {
        return expressionEval(node, function (f) { return f === 'nfc'; });
    }

    function exprNodeAt(root, path) {
        if (!path || path === 'r') return root;
        var node = root;
        String(path).split('.').forEach(function (ix) {
            if (!node) return;
            node = (node.children || [])[parseInt(ix, 10)];
        });
        return node;
    }

    function exprParentAndIndex(root, path) {
        var parts = String(path).split('.');
        var idx = parseInt(parts.pop(), 10);
        var parent = exprNodeAt(root, parts.length ? parts.join('.') : 'r');
        return {parent: parent, index: idx};
    }

    function exprDefaultDraft() {
        return {op: 'and', children: []};
    }

    function renderExprGroup(group, path, depth) {
        var box = el('div', 'border rounded p-2 mfa-expr-group' + (depth > 1 ? ' ms-3' : ''));
        box.style.background = 'rgba(13,110,253,0.035)';
        var head = el('div', 'd-flex flex-wrap align-items-center gap-2 mb-2');
        head.appendChild(el('span', 'small fw-semibold', depth === 1 ? '总规则' : '子分组'));
        var sel = document.createElement('select');
        sel.className = 'form-select form-select-sm mfa-group-op';
        sel.style.width = 'auto';
        sel.setAttribute('data-expr-path', path);
        [['and', '满足全部（且 AND）'], ['or', '满足任一（或 OR）']].forEach(function (pair) {
            var o = document.createElement('option');
            o.value = pair[0]; o.textContent = pair[1];
            sel.appendChild(o);
        });
        sel.value = group.op === 'or' ? 'or' : 'and';
        head.appendChild(sel);
        if (depth > 1) {
            var rm = el('button', 'btn btn-outline-danger btn-sm py-0 ms-auto', '移除此分组');
            rm.type = 'button';
            rm.setAttribute('data-expr-action', 'remove-node');
            rm.setAttribute('data-expr-path', path);
            head.appendChild(rm);
        }
        box.appendChild(head);
        if (!group.children.length) {
            box.appendChild(el('div', 'small text-muted mb-2', '（空分组：请添加因子或子分组）'));
        }
        group.children.forEach(function (child, idx) {
            var cp = path === 'r' ? String(idx) : (path + '.' + idx);
            if (child.factor) {
                var row = el('div', 'd-flex flex-wrap align-items-center gap-2 bg-body rounded border px-2 py-1 mb-1');
                row.appendChild(el('span', 'small fw-semibold', factorLabelClient(child.factor)));
                var fd = factorDefByKey(child.factor);
                if (fd) {
                    if (child.factor === 'nfc') {
                        row.appendChild(fd.enrolled ? badge('已绑有效卡', 'text-bg-success') : badge('未绑卡', 'text-bg-secondary'));
                    } else {
                        row.appendChild(fd.enrolled ? badge('已录入', 'text-bg-success') : badge('未录入', 'text-bg-secondary'));
                    }
                }
                var rm2 = el('button', 'btn btn-outline-danger btn-sm py-0 ms-auto', '移除');
                rm2.type = 'button';
                rm2.setAttribute('data-expr-action', 'remove-node');
                rm2.setAttribute('data-expr-path', cp);
                row.appendChild(rm2);
                box.appendChild(row);
            } else {
                box.appendChild(renderExprGroup(child, cp, depth + 1));
            }
        });
        var foot = el('div', 'd-flex flex-wrap align-items-center gap-2 mt-2');
        var addSel = document.createElement('select');
        addSel.className = 'form-select form-select-sm mfa-add-leaf-select';
        addSel.style.maxWidth = '230px';
        var inExpr = expressionLeaves(state.exprDraft);
        var opts = selectableFactorKeys().filter(function (k) { return inExpr.indexOf(k) < 0; });
        if (!opts.length) {
            var o0 = document.createElement('option');
            o0.value = ''; o0.textContent = '（没有可添加的因子）';
            addSel.appendChild(o0);
        } else {
            opts.forEach(function (k) {
                var o = document.createElement('option');
                o.value = k; o.textContent = factorLabelClient(k);
                addSel.appendChild(o);
            });
        }
        foot.appendChild(addSel);
        var addBtn = el('button', 'btn btn-outline-primary btn-sm py-0', '添加因子');
        addBtn.type = 'button';
        addBtn.setAttribute('data-expr-action', 'add-leaf');
        addBtn.setAttribute('data-expr-path', path);
        addBtn.disabled = !opts.length;
        foot.appendChild(addBtn);
        if (depth < MAX_EXPR_UI_DEPTH) {
            var gb = el('button', 'btn btn-outline-secondary btn-sm py-0', '添加子分组');
            gb.type = 'button';
            gb.setAttribute('data-expr-action', 'add-group');
            gb.setAttribute('data-expr-path', path);
            foot.appendChild(gb);
        }
        box.appendChild(foot);
        return box;
    }

    function renderExprBuilder() {
        var host = $('mfaExprBuilder');
        if (!host) return;
        if (!state.exprDraft) state.exprDraft = exprDefaultDraft();
        host.textContent = '';
        if (!state.subject) {
            host.appendChild(el('div', 'text-muted small', '请先选择或输入人员，然后点上方因子卡片上的「加入策略」，或在规则分组里直接添加因子。'));
        } else {
            host.appendChild(renderExprGroup(state.exprDraft, 'r', 1));
        }
        var clean = cleanExpression(state.exprDraft);
        var pv = $('mfaExprPreview');
        var warn = $('mfaExprWarn');
        if (pv) pv.textContent = clean ? expressionText(clean) : '尚未添加因子';
        if (!warn) return;
        if (!clean) {
            warn.className = 'small mt-1 text-muted';
            warn.textContent = '';
            return;
        }
        var leaves = expressionLeaves(clean);
        if (leaves.indexOf('voiceprint') >= 0) {
            warn.className = 'small mt-1 text-danger';
            warn.textContent = '安全策略禁止「声纹·自由朗读」用于认证，请改用「声纹·数字口令挑战」。';
        } else if (expressionNfcUnsafe(clean)) {
            warn.className = 'small mt-1 text-danger';
            warn.textContent = '当前组合允许仅凭 NFC 就通过：NFC 只能作辅助因子，请用「且」把它与生物特征组合，例如 NFC 且（人脸 或 指纹）。';
        } else {
            var active = leaves.filter(function (k) { return PASSIVE_FACTORS.indexOf(k) < 0; });
            if (active.length) {
                warn.className = 'small mt-1 text-warning';
                warn.textContent = '含手写签名或声纹口令：这些因子需要签字/朗读，终端会弹出对应核验面板（无法完全无感）。';
            } else {
                warn.className = 'small mt-1 text-success';
                warn.textContent = '边缘主屏无感核验：按此规则任意顺序刷脸 / 贴 NFC / 按指纹，全部条件满足即自动放行。';
            }
        }
    }

    function addFactorToExpr(key) {
        if (!key) return;
        var fd = factorDefByKey(key);
        if (!fd || fd.selectable === false || fd.policy_selectable === false || key === 'voiceprint') {
            setMsg($('mfaPolicyMsg'), '该因子当前不可加入认证策略（请查看卡片说明）。', 'warn');
            return;
        }
        if (!state.exprDraft) state.exprDraft = exprDefaultDraft();
        var clean = cleanExpression(state.exprDraft);
        if (clean && expressionHas(clean, key)) {
            setMsg($('mfaPolicyMsg'), '「' + factorLabelClient(key) + '」已在当前组合策略中。', 'warn');
            return;
        }
        if (!Array.isArray(state.exprDraft.children)) state.exprDraft = exprDefaultDraft();
        state.exprDraft.children.push({factor: key});
        renderExprBuilder();
        renderCatalog();
    }

    function renderCatalog() {
        var box = $('mfaFactorList');
        box.textContent = '';
        if (!state.catalog.length) {
            box.appendChild(el('div', 'col-12 text-muted small', '未获取到因子列表。'));
            return;
        }
        var banner = $('mfaEdgeHwBanner');
        if (banner) {
            var eh0 = state.edgeHardware || {};
            banner.textContent = '';
            if (eh0 && typeof eh0.microphone !== 'undefined') {
                var model = eh0.platform_model ? (' · ' + eh0.platform_model) : '';
                var host = eh0.hostname ? ('主机 ' + eh0.hostname) : '本机服务器';
                banner.appendChild(el('div', 'small fw-semibold mb-1',
                    '边缘端（' + host + model + '）现场实采硬件状态——策略保存后作用于这台机器的现场门禁核验：'));
                var row = el('div', 'd-flex flex-wrap gap-2');
                row.appendChild(badge('摄像头 ' + (eh0.camera ? '在' : '未检测到'), eh0.camera ? 'text-bg-success' : 'text-bg-secondary'));
                row.appendChild(badge('麦克风 ' + (eh0.microphone ? '已接' : '未接'), eh0.microphone ? 'text-bg-success' : 'text-bg-warning'));
                row.appendChild(badge('扬声器/音频输出 ' + (eh0.speaker ? '有接口' : '未检测到'), eh0.speaker ? 'text-bg-info' : 'text-bg-secondary'));
                row.appendChild(badge('触摸屏 ' + (eh0.touch_panel ? '有' : '无（可用鼠标/触控板签字）'), eh0.touch_panel ? 'text-bg-info' : 'text-bg-secondary'));
                row.appendChild(badge('NFC 自动读卡器 ' + (eh0.nfc_auto_reader ? '已接' : '未接'), eh0.nfc_auto_reader ? 'text-bg-info' : 'text-bg-secondary'));
                row.appendChild(badge('指纹采集器 ' + (eh0.fingerprint ? '已就绪' : '未检测到'), eh0.fingerprint ? 'text-bg-success' : 'text-bg-secondary'));
                banner.appendChild(row);
                if (!eh0.microphone) {
                    banner.appendChild(el('div', 'small mt-1',
                        '提示：当前边缘终端还没接麦克风。下方声纹因子可先加入组合预配，但保存前会再次提醒确认；若要立即现场用声纹开门，请先在树莓派接好麦克风。'));
                }
            }
        }
        state.policy = state.policy || null;
        var inExpr = expressionLeaves(cleanExpression(state.exprDraft) || null);
        state.catalog.forEach(function (f) {
            var col = el('div', 'col-md-6 col-xl-4');
            var card = el('div', 'border rounded p-2 h-100');
            var canAdd = !!(f.selectable !== false && f.policy_selectable !== false && f.key !== 'voiceprint');
            if (canAdd) card.classList.add('border-primary-subtle');
            var top = el('div', 'd-flex flex-wrap align-items-center gap-1 mb-1');
            top.appendChild(el('span', 'fw-semibold small', f.label || f.key));
            if (f.key === 'nfc') {
                top.appendChild(f.enrolled ? badge('已绑 1 张有效卡', 'text-bg-success') : badge('未绑卡', 'text-bg-secondary'));
            } else if (f.key === 'totp') {
                top.appendChild(f.enrolled ? badge('已绑定动态码', 'text-bg-success') : badge('未绑定动态码', 'text-bg-secondary'));
            } else {
                top.appendChild(f.enrolled ? badge('已录入', 'text-bg-success') : badge('未录入', 'text-bg-secondary'));
            }
            if (!canAdd && f.policy_selectable === false) top.appendChild(badge('禁止作为认证因子', 'text-bg-danger'));
            else if (!canAdd) top.appendChild(badge('当前不可加入', 'text-bg-secondary'));
            var hwb = edgeHwBadgeFor(f.key);
            top.appendChild(badge(hwb.text, hwb.cls));
            card.appendChild(top);
            var noteText = f.note || '';
            if (f.key === 'face') noteText = '人脸模板请在上方特征列表/人脸管理或边缘端录入；把「人脸」加入组合后即表示该人员需要刷脸。';
            if (f.key === 'nfc') noteText = '一人一卡：绑定新卡成功会同步注销本人其余旧卡。NFC 仅作辅助因子：只能放在必须与其他生物特征同时满足的位置（如 NFC 且（人脸 或 指纹）），不能单独通过或放进可绕过的「或」分支。绑定/解卡请切到「NFC 卡管理」页签。';
            if (f.key === 'totp') noteText = '标准 TOTP 动态码（Microsoft Authenticator 等，6 位 / 30 秒刷新）。请先切到「动态码 2FA」页签扫码绑定身份验证器并输入 6 位码确认；可与其它因子组成「且 / 或」规则，如「人脸 且 动态码（2FA）」。含动态码的策略在边缘端会弹出核验面板输入动态码，不走纯无感放行。';
            if (f.key === 'voiceprint') noteText = '自由朗读声纹无随机口令内容校验，禁止用于任何认证策略与后台登录；声纹核验请使用「声纹·数字口令」。下方声纹模板仍可用于数字口令比对。';
            if (f.legacy_voice_only) noteText = '存在旧版声纹模板（区分度不足），请在本页重新录入新版声纹后再用于数字口令核验。';
            card.appendChild(el('div', 'small text-muted', noteText));
            if (f.hardware_detail) {
                card.appendChild(el('div', 'small text-muted mt-1', '检测详情：' + f.hardware_detail));
            }
            var inNow = inExpr.indexOf(f.key) >= 0;
            var addBtn = el('button', 'btn btn-outline-primary btn-sm py-0 mt-2', inNow ? '已加入策略' : '加入策略');
            addBtn.type = 'button';
            addBtn.disabled = !canAdd || inNow;
            addBtn.setAttribute('data-add-factor', f.key);
            card.appendChild(addBtn);
            col.appendChild(card);
            box.appendChild(col);
        });
        if ($('mfaNfcBoundList')) {
            var nfcItem = null;
            state.catalog.forEach(function (f) { if (f.key === 'nfc') nfcItem = f; });
            renderNfcCards(nfcItem ? (nfcItem.nfc_cards || []) : []);
        }
    }

    /* ---------- NFC 卡管理与核验 ---------- */
    function normalizeUidClient(raw) {
        var s = String(raw || '').trim();
        if (/^0x/i.test(s)) s = s.slice(2);
        s = s.replace(/[\s:-]/g, '').toUpperCase();
        if (!s || s.length % 2 !== 0 || !/^[0-9A-F]+$/.test(s)) {
            throw new Error('卡号无效：需为偶数位十六进制字符（4~10 字节，支持冒号/横线分隔）');
        }
        if ([8, 10, 12, 14, 16, 20].indexOf(s.length) < 0) {
            throw new Error('卡号长度异常：常见为 4、7、10 字节（当前 ' + (s.length / 2) + ' 字节），请确认完整读入');
        }
        if (/^0+$/.test(s)) throw new Error('卡号全为 0，疑似无效占位卡号，请重刷');
        return s;
    }

    function unbindNfcCard(slot, label) {
        var s = ensureSubject('解绑 NFC 卡');
        if (!s || !slot) return;
        post('/api/biometrics/nfc/cards/delete', {subject: s, device_id: slot}).then(function () {
            setMsg($('mfaNfcMsg'), '已解绑（注销）「' + s + '」的卡片「' + (label || slot) + '」，该人员名下当前已无有效 NFC 卡。', 'ok');
            return loadSubject(s);
        }).catch(function (e) {
            setMsg($('mfaNfcMsg'), '解绑失败：' + errText(e), 'error');
        });
    }

    function renderNfcCards(cards) {
        var list = $('mfaNfcBoundList');
        if (!list) return;
        list.textContent = '';
        if (!cards.length) {
            var li0 = el('li', 'list-group-item px-0 small text-muted', '当前人员尚未绑定 NFC 卡（或尚未选择人员）。');
            list.appendChild(li0);
            return;
        }
        cards.forEach(function (c) {
            var li = el('li', 'list-group-item px-0 d-flex justify-content-between align-items-center gap-2 flex-wrap');
            var info = el('div');
            var titleLine = el('div', 'small fw-semibold', c.label || 'NFC 卡');
            var isEnc = c.security_mode === 'sector_hmac';
            titleLine.appendChild(badge(isEnc ? '加密卡' : '普通卡号', isEnc ? 'text-bg-success' : 'text-bg-secondary'));
            info.appendChild(titleLine);
            info.appendChild(el('div', 'small text-muted',
                '掩码 ' + (c.masked_uid || '') + ' · ' + (c.uid_len || '-') + ' 字节' + (isEnc && c.sector ? ' · 扇区 ' + c.sector : '') + (c.updated_at ? ' · 更新于 ' + c.updated_at : '')));
            var btn = el('button', 'btn btn-outline-danger btn-sm py-0', '解绑');
            btn.type = 'button';
            btn.addEventListener('click', function () { unbindNfcCard(c.device_id, c.label); });
            li.appendChild(info);
            li.appendChild(btn);
            list.appendChild(li);
        });
    }

    /* ---------- 加密 NFC 扇区密钥配置与现场读写绑定 ---------- */
    var nfcSectorCfgBusy = false;
    var nfcSectorBindBusy = false;
    var nfcSectorBindSeq = 0;

    function applySectorConfigView(d) {
        var statusEl = $('mfaNfcSectorKeyStatus');
        if (!d || !statusEl) return;
        if ($('mfaNfcSectorInput')) $('mfaNfcSectorInput').value = String(d.sector || 1);
        if ($('mfaNfcKeyTypeInput')) $('mfaNfcKeyTypeInput').value = d.auth_key_type || 'A';
        var keyTxt = d.sector_key_configured
            ? ('已配置私有扇区密钥（来源：' + (d.key_source === 'env' ? '环境变量 CAOS_NFC_SECTOR_KEY' : '服务端配置文件') + '）')
            : ('未配置私有扇区密钥' + (d.sector_key_error ? '（' + d.sector_key_error + '）' : ''));
        var readerTxt = (d.reader && d.reader.ok)
            ? ('检测到读卡器：' + (d.reader.detail || d.reader.mode || 'PC/SC / PN532'))
            : ('未检测到可用 PC/SC 或 PN532 读卡器' + (d.reader && d.reader.detail ? '（' + d.reader.detail + '）' : ''));
        statusEl.className = 'small mb-2 ' + (d.sector_key_configured ? 'text-success' : 'text-warning');
        statusEl.textContent = keyTxt + ' · 目标扇区 ' + (d.sector || 1) + ' / 数据块 ' + (d.block || 5) + ' · ' + readerTxt;
    }

    function loadSectorConfig() {
        get('/api/biometrics/nfc/sector/config').then(function (d) {
            applySectorConfigView(d);
        }).catch(function (e) {
            setMsg($('mfaNfcSectorKeyStatus'), '读取加密配置失败：' + errText(e), 'error');
        });
    }

    function saveSectorConfig(btn) {
        if (nfcSectorCfgBusy) return;
        nfcSectorCfgBusy = true;
        btn.disabled = true;
        var body = {
            sector: parseInt($('mfaNfcSectorInput').value || '1', 10),
            auth_key_type: $('mfaNfcKeyTypeInput').value || 'A'
        };
        var keyVal = ($('mfaNfcSectorKeyInput').value || '').trim();
        if (keyVal) body.sector_key_hex = keyVal;
        post('/api/biometrics/nfc/sector/config', body).then(function (d) {
            nfcSectorCfgBusy = false;
            btn.disabled = false;
            $('mfaNfcSectorKeyInput').value = '';
            applySectorConfigView(d);
            var msg = '扇区密钥参数已保存到服务器（密钥不回显）。';
            if (d && d.note) msg += ' ' + d.note;
            setMsg($('mfaNfcSectorKeyStatus'), msg, d && d.sector_key_configured ? 'ok' : 'warn');
        }).catch(function (e) {
            nfcSectorCfgBusy = false;
            btn.disabled = false;
            setMsg($('mfaNfcSectorKeyStatus'), '保存失败：' + errText(e), 'error');
        });
    }

    function bindSectorCardLive(btn) {
        if (nfcSectorBindBusy) return;
        var s = ensureSubject('绑定加密 NFC 卡');
        if (!s) return;
        nfcSectorBindBusy = true;
        nfcSectorBindSeq += 1;
        var seq = nfcSectorBindSeq;
        btn.disabled = true;
        setMsg($('mfaNfcMsg'), '正在本机读卡器写卡并绑定加密卡（最长约 10 秒，请勿移开卡片）…', 'warn');
        post('/api/biometrics/nfc/sector/bind', {
            subject: s,
            card_label: $('mfaNfcLabelInput').value.trim(),
            allow_overwrite: !!$('mfaNfcAllowOverwriteCheck').checked,
            init_blank_key: !!$('mfaNfcInitBlankCheck').checked,
            timeout_sec: 10
        }).then(function (d) {
            if (seq !== nfcSectorBindSeq) return;
            nfcSectorBindBusy = false;
            btn.disabled = false;
            var okMsg = (d && d.message ? d.message : '加密卡绑定完成') + '（' + ((d && d.masked_uid) || '') + '，扇区 ' + ((d && d.sector) || '-') + '）。';
            setMsg($('mfaNfcMsg'), okMsg + ' 当前为本人唯一有效卡（一人一卡）。提示：该卡以后不能只刷 UID 通过，需用「加密卡感应核验」。', 'ok');
            $('mfaNfcLabelInput').value = '';
            if (typeof activeSubject === 'function' ? activeSubject() === s : true) {
                loadSubject(s);
            }
            loadSectorConfig();
        }).catch(function (e) {
            if (seq !== nfcSectorBindSeq) return;
            nfcSectorBindBusy = false;
            btn.disabled = false;
            setMsg($('mfaNfcMsg'), '加密卡绑定失败：' + errText(e), 'error');
        });
    }

    function verifySectorCardLive(btn) {
        if (btn.disabled) return;
        var s = ensureSubject('加密卡核验');
        if (!s) return;
        btn.disabled = true;
        setMsg($('mfaVerifyNfcResult'), '正在读取本机读卡器上的加密卡密钥块并核验…', 'warn');
        post('/api/biometrics/nfc/sector/verify', {subject: s, timeout_sec: 8}).then(function (d) {
            btn.disabled = false;
            if (d && d.passed) {
                setMsg($('mfaVerifyNfcResult'), '✔ ' + (d.reason || '加密卡核验通过'), 'ok');
            } else {
                setMsg($('mfaVerifyNfcResult'), '✘ ' + ((d && d.reason) || '加密卡核验未通过'), d && d.error_code ? 'warn' : 'error');
            }
        }).catch(function (e) {
            btn.disabled = false;
            setMsg($('mfaVerifyNfcResult'), '加密卡核验请求失败：' + errText(e), 'error');
        });
    }

    function acceptNfcInput(inputNode, stateKey, statusNode) {
        try {
            var uid = normalizeUidClient(inputNode ? inputNode.value : '');
            state[stateKey] = uid;
            if (inputNode) {
                inputNode.value = '';
                inputNode.placeholder = '已确认 ' + ('****' + uid.slice(-4)) + '（继续刷下一张卡会直接替换，不会拼接）';
            }
            return uid;
        } catch (e) {
            state[stateKey] = '';
            if (statusNode) setMsg(statusNode, errText(e), 'error');
            return '';
        }
    }

    function readNfcHardware(btn, statusNode, onUid) {
        btn.disabled = true;
        setMsg(statusNode, '正在等待卡片贴近读卡器（最长 8 秒）…', 'warn');
        post('/api/biometrics/nfc/read', {timeout_sec: 8}).then(function (d) {
            btn.disabled = false;
            if (d && d.ok && d.uid) {
                setMsg(statusNode, '读卡器感应成功：' + (d.masked_uid || '') + (d.card_kind ? '（' + d.card_kind + '）' : ''), 'ok');
                onUid(d.uid);
            } else {
                setMsg(statusNode, (d && d.error) || '未读到卡片，请重试或使用免驱键盘读卡器/手动输入。', 'warn');
            }
        }).catch(function (e) {
            btn.disabled = false;
            setMsg(statusNode, '读卡失败：' + errText(e), 'error');
        });
    }

    function runNfcVerify(useSavedPolicy) {
        var s = ensureSubject('NFC 核验');
        if (!s) return;
        var input = $('mfaVerifyNfcInput');
        var uid = '';
        if (input.value.trim()) {
            try {
                uid = normalizeUidClient(input.value);
            } catch (e) {
                setMsg($('mfaVerifyNfcResult'), errText(e), 'error');
                return;
            }
            state.verifyNfcUid = uid;
            input.value = '';
        } else if (state.verifyNfcUid) {
            uid = state.verifyNfcUid;
        } else {
            setMsg($('mfaVerifyNfcResult'), '请先刷卡或在输入框输入有效卡号。', 'warn');
            return;
        }
        var body = {subject: s, samples: {nfc: {uid: uid}}};
        var label = '单因子核对：该卡是否属于本人已绑卡';
        if (useSavedPolicy) {
            label = '按已保存策略代入 NFC 样本核验';
        } else {
            body.override_policy = {rule: 'all', factors: ['nfc']};
        }
        setMsg($('mfaVerifyNfcResult'), '正在核验…', '');
        post('/api/biometrics/verify/mfa', body).then(function (d) {
            renderVerifyResult($('mfaVerifyNfcResult'), d, label);
        }).catch(function (e) {
            var msg = '核验失败：' + errText(e);
            if (!useSavedPolicy && e && e.status === 403) {
                msg += '（单因子临时策略核验仅管理员可用；您可改用「按已保存策略核验」）';
            }
            setMsg($('mfaVerifyNfcResult'), msg, 'error');
        });
    }

    function updatePolicyStatus(d) {
        var st = $('mfaPolicyStatus');
        var eff = (d && d.policy && d.policy.enabled && d.policy.factors && d.policy.factors.length) ? d.policy : null;
        if (!state.subject) {
            st.className = 'badge text-bg-secondary';
            st.textContent = '未选择人员';
        } else if (eff) {
            st.className = 'badge text-bg-primary';
            var etxt = eff.expr_text || expressionText(cleanExpression(eff.expr)) || (eff.factors || []).join(' + ');
            st.textContent = state.subject + '：' + etxt;
        } else {
            st.className = 'badge text-bg-success';
            st.textContent = state.subject + '：默认人脸单因子';
        }
        $('mfaSavePolicyBtn').disabled = !state.subject;
        $('mfaDeletePolicyBtn').disabled = !state.subject;
    }

    function refreshVoiceSettingsFields(vs) {
        if (!vs) return;
        state.voiceSettings = vs;
        $('mfaVoiceThreshold').value = vs.voice_threshold;
        $('mfaContentThreshold').value = (vs.content_threshold !== undefined ? vs.content_threshold : vs.voice_content_threshold);
        $('mfaChallengeLen').value = (vs.challenge_length !== undefined ? vs.challenge_length : vs.voice_challenge_length);
    }

    function loadSubject(subject) {
        subject = (subject || '').trim();
        if (!subject) {
            setMsg($('mfaPolicyMsg'), '请先输入或选择人员姓名。', 'warn');
            return;
        }
        if (state.subject !== subject) resetTotpPanel();
        state.subject = subject;
        $('mfaPersonInput').value = subject;
        return get('/api/biometrics/factors?subject=' + encodeURIComponent(subject) + '&context=web')
            .then(function (d) {
                state.catalog = d.factors || [];
                state.policy = d.policy || null;
                state.edgeHardware = d.edge_hardware || {};
                refreshVoiceSettingsFields(d.voice_settings);
                var pe = (state.policy && state.policy.enabled) ? cleanExpression(state.policy.expr) : null;
                if (!pe && state.policy && state.policy.enabled && state.policy.factors && state.policy.factors.length) {
                    var fb = state.policy.factors.map(function (k) { return {factor: k}; });
                    pe = cleanExpression({op: (state.policy.rule === 'any' ? 'or' : 'and'), children: fb});
                }
                state.exprDraft = pe ? cloneExpr(pe) : exprDefaultDraft();
                renderCatalog();
                renderExprBuilder();
                updatePolicyStatus(d);
                var ruleTxt = pe
                    ? ('当前策略：' + (state.policy.expr_text || expressionText(pe)) + '（已启用，边缘主屏按此自动核验）')
                    : '当前未配置专属策略，默认使用人脸单因子。';
                setMsg($('mfaPolicyMsg'), ruleTxt, 'ok');
                if ($('mfaFpSlots')) loadFpSlots(subject);
                loadTotpStatus(subject);
            })
            .catch(function (e) {
                setMsg($('mfaPolicyMsg'), '加载失败：' + errText(e), 'error');
            });
    }

    function loadPeople(keepSelection) {
        var prev = keepSelection ? activeSubject() : '';
        return get('/api/biometrics/mfa/people').then(function (list) {
            var sel = $('mfaPersonSelect');
            sel.textContent = '';
            var ph = document.createElement('option');
            ph.value = '';
            ph.textContent = '-- 请选择或下方输入姓名 --';
            sel.appendChild(ph);
            (list || []).forEach(function (item) {
                var o = document.createElement('option');
                o.value = item.subject;
                o.textContent = item.subject + ' · ' + (item.mode_label || '');
                sel.appendChild(o);
            });
            if (prev) sel.value = prev;
        }).catch(function () { /* 列表加载失败不阻断手动输入 */ });
    }

    function localDigitsPrompt(len) {
        var n = Math.max(4, Math.min(8, parseInt(len, 10) || 6));
        var out = [];
        for (var i = 0; i < n; i++) out.push(Math.floor(Math.random() * 10));
        return out.join('');
    }

    function refreshPromptDigits() {
        var len = parseInt($('mfaChallengeLen').value, 10) || 6;
        var arr = localDigitsPrompt(len).split('').join(' ');
        $('mfaDigitsText').textContent = arr;
    }

    /* ---------- 签名录入 ---------- */
    function ensureSigPad() {
        if (state.sigPad || !window.CaosSignaturePad) return;
        state.sigPad = new window.CaosSignaturePad($('mfaSigPadBox'), { allowed_channel: 'auto', channel_selector: true });
        if (state.sigPad && state.sigPad._resize) state.sigPad._resize();
    }

    function ensureVerifySigPad() {
        if (state.verifySigPad || !window.CaosSignaturePad) return;
        state.verifySigPad = new window.CaosSignaturePad($('mfaVerifySigBox'), { allowed_channel: 'auto', channel_selector: true });
        if (state.verifySigPad && state.verifySigPad._resize) state.verifySigPad._resize();
    }

    function renderSigList() {
        $('mfaSigCount').textContent = '待提交签名：' + state.sigSamples.length + ' 次';
        var box = $('mfaSigThumbs');
        box.textContent = '';
        state.sigThumbs.forEach(function (src, idx) {
            var wrap = el('div', 'border rounded p-1 text-center');
            var img = document.createElement('img');
            img.src = src;
            img.alt = '签名' + (idx + 1);
            img.className = 'd-block';
            img.style.maxWidth = '150px';
            img.style.maxHeight = '64px';
            var rm = el('button', 'btn btn-link btn-sm text-danger p-0', '移除 #' + (idx + 1));
            rm.type = 'button';
            rm.setAttribute('data-mfa-remove-sig', String(idx));
            wrap.appendChild(img);
            wrap.appendChild(rm);
            box.appendChild(wrap);
        });
    }

    /* ---------- 声纹片段列表 ---------- */
    function renderClips() {
        var ul = $('mfaClipList');
        ul.textContent = '';
        if (!state.voiceClips.length) {
            var li0 = el('li', 'list-group-item small text-muted px-0', '暂无待提交录音。可上方麦克风录音，或上传 WAV 文件。');
            ul.appendChild(li0);
        }
        state.voiceClips.forEach(function (c, idx) {
            var li = el('li', 'list-group-item d-flex align-items-center gap-2 px-0 flex-wrap');
            li.appendChild(el('span', 'small fw-semibold', '#' + (idx + 1) + ' ' + c.name));
            var audio = document.createElement('audio');
            audio.controls = true;
            audio.src = c.dataUrl;
            audio.style.height = '32px';
            audio.style.maxWidth = '230px';
            li.appendChild(audio);
            var rm = el('button', 'btn btn-outline-danger btn-sm ms-auto', '删除');
            rm.type = 'button';
            rm.setAttribute('data-mfa-remove-clip', String(idx));
            li.appendChild(rm);
            ul.appendChild(li);
        });
        $('mfaVoiceSubmitBtn').disabled = state.voiceClips.length === 0;
    }

    /* ---------- 核验结果渲染 ---------- */
    function renderVerifyResult(container, data, modeLabel) {
        container.textContent = '';
        var head = el('div', 'alert ' + (data.passed ? 'alert-success' : (data.missing && data.missing.length ? 'alert-warning' : 'alert-danger')) + ' py-2 mb-2',
            (data.passed ? '✔ 核验通过' : '✘ 核验未通过') + (modeLabel ? '（' + modeLabel + '）' : '') + (data.reason ? '：' + data.reason : ''));
        container.appendChild(head);
        var results = data.results || {};
        Object.keys(results).forEach(function (k) {
            var r = results[k] || {};
            var line = el('div', 'border rounded p-2 mb-1 bg-white');
            var tag = (r.state === 'pass') ? badge('通过', 'text-bg-success')
                : (r.state === 'missing' ? badge('未提交/缺少样本', 'text-bg-warning')
                    : (r.state === 'error' ? badge('异常', 'text-bg-danger') : badge('未通过', 'text-bg-danger')));
            line.appendChild(el('span', 'fw-semibold me-1', r.label || k));
            line.appendChild(tag);
            if (typeof r.score === 'number' && r.score > 0) {
                line.appendChild(el('span', 'ms-2 text-muted', '得分 ' + r.score.toFixed(3) + (r.threshold !== undefined ? ' / 阈值 ' + Number(r.threshold).toFixed(3) : '')));
            }
            if (r.reason) line.appendChild(el('div', 'text-muted mt-1', r.reason));
            if (r.content_score !== undefined && r.content_score !== null) {
                line.appendChild(el('div', 'text-muted', '口令内容得分 ' + Number(r.content_score).toFixed(3)));
            }
            container.appendChild(line);
        });
        if (data.missing && data.missing.length) {
            container.appendChild(el('div', 'small text-muted', '缺少因子的样本：' + data.missing.join(', ') + '（多因子 all 规则下缺少任何一项都不会放行；如需在本端验证部分因子可先用「临时勾选组合」测试）'));
        }
    }

    /* ---------- 校准行与执行 ---------- */
    function addCalibRow(nameVal) {
        var box = $('mfaCalibRows');
        var row = el('div', 'row g-2 align-items-end border rounded p-2 mb-2 mfa-calib-row');
        var c1 = el('div', 'col-md-3');
        c1.appendChild(el('label', 'form-label small mb-1', '人员姓名'));
        var nameIn = document.createElement('input');
        nameIn.type = 'text';
        nameIn.className = 'form-control form-control-sm mfa-calib-name';
        nameIn.placeholder = '姓名（各行者不能重复）';
        nameIn.value = nameVal || '';
        c1.appendChild(nameIn);
        var c2 = el('div', 'col-md-8');
        c2.appendChild(el('label', 'form-label small mb-1', '朗读 WAV 文件（选 2~4 段不同的朗读）'));
        var fileIn = document.createElement('input');
        fileIn.type = 'file';
        fileIn.accept = '.wav,audio/wav';
        fileIn.multiple = true;
        fileIn.className = 'form-control form-control-sm mfa-calib-files';
        c2.appendChild(fileIn);
        var c3 = el('div', 'col-md-1 d-flex align-items-end');
        var rm = el('button', 'btn btn-outline-danger btn-sm w-100', '×');
        rm.type = 'button';
        rm.setAttribute('data-mfa-remove-calib', '1');
        rm.title = '删除该行';
        c3.appendChild(rm);
        row.appendChild(c1); row.appendChild(c2); row.appendChild(c3);
        box.appendChild(row);
    }

    function renderCalibResult(ev) {
        var box = $('mfaCalibResult');
        box.textContent = '';
        var cal = (ev && ev.calibration) ? ev.calibration : (ev || {});
        var card = el('div', 'border rounded p-3 bg-light');
        var meta = el('div', 'small mb-2',
            '样本统计：同人得分对 ' + (ev.genuine_count !== undefined ? ev.genuine_count : '-') + ' 组，异人得分对 ' + (ev.impostor_count !== undefined ? ev.impostor_count : '-') + ' 组');
        card.appendChild(meta);
        var tbl = document.createElement('table');
        tbl.className = 'table table-sm table-bordered bg-white mb-3';
        var tb = document.createElement('tbody');
        var rows = [
            ['等错误率 EER', cal.eer !== undefined ? (Number(cal.eer) * 100).toFixed(2) + '%' : '-'],
            ['EER 对应阈值', cal.eer_threshold !== undefined ? Number(cal.eer_threshold).toFixed(4) : '-'],
            ['1% FAR 对应阈值', cal.threshold_at_far_1pct !== undefined && cal.threshold_at_far_1pct !== null ? Number(cal.threshold_at_far_1pct).toFixed(4) : '-'],
            ['推荐阈值（目标 FAR ≤ ' + (cal.target_far !== undefined ? cal.target_far : 0.01) + '）', cal.recommended_threshold !== undefined && cal.recommended_threshold !== null ? Number(cal.recommended_threshold).toFixed(4) : '-'],
            ['推荐点实测 FAR / FRR', (cal.recommended_far !== undefined && cal.recommended_frr !== undefined) ? ((Number(cal.recommended_far) * 100).toFixed(2) + '% / ' + (Number(cal.recommended_frr) * 100).toFixed(2) + '%') : '-']
        ];
        rows.forEach(function (kv) {
            var tr = document.createElement('tr');
            var th = document.createElement('th'); th.className = 'w-50'; th.textContent = kv[0];
            var td = document.createElement('td'); td.textContent = kv[1];
            tr.appendChild(th); tr.appendChild(td); tb.appendChild(tr);
        });
        tbl.appendChild(tb);
        card.appendChild(tbl);
        if (cal.recommended_threshold !== undefined && cal.recommended_threshold !== null) {
            var applyBtn = el('button', 'btn btn-success btn-sm', '一键应用推荐阈值 ' + Number(cal.recommended_threshold).toFixed(4));
            applyBtn.type = 'button';
            applyBtn.addEventListener('click', function () {
                applyBtn.disabled = true;
                post('/api/biometrics/settings/voice', {voice_threshold: Number(cal.recommended_threshold)})
                    .then(function () {
                        $('mfaVoiceThreshold').value = Number(cal.recommended_threshold).toFixed(4);
                        applyBtn.textContent = '已应用推荐阈值到 Biometrics.voiceprint_threshold';
                        refreshPromptDigits();
                    })
                    .catch(function (e) {
                        applyBtn.disabled = false;
                        applyBtn.textContent = '应用失败：' + errText(e);
                    });
            });
            card.appendChild(applyBtn);
        }
        box.appendChild(card);
    }

    /* ---------- 指纹现场录入（服务端采集器） ---------- */
    function fpSlotLabel() {
        var sel = $('mfaFpSlot');
        if (!sel) return '指纹';
        var opt = sel.options[sel.selectedIndex];
        return (opt && opt.textContent) || '指纹';
    }

    function fpHandOfSlot(slot) {
        return String(slot || '').indexOf('left_') === 0 ? 'left' : 'right';
    }

    function syncFpHandPicker() {
        var sel = $('mfaFpSlot');
        if (!sel) return;
        var slot = sel.value || 'right_thumb';
        var hand = fpHandOfSlot(slot);
        var finger = slot.split('_')[1] || 'thumb';
        state.fpHand = hand;
        state.fpLastSlot = slot;
        var stage = $('mfaFpHandStage');
        if (stage) stage.setAttribute('data-hand', hand);
        [['left', $('mfaFpHandLeft')], ['right', $('mfaFpHandRight')]].forEach(function (pair) {
            var h = pair[0], btn = pair[1];
            if (!btn) return;
            var on = h === hand;
            btn.classList.toggle('active', on);
            btn.classList.toggle('btn-primary', on);
            btn.classList.toggle('btn-outline-primary', !on);
            btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
        var groups = document.querySelectorAll('#mfaFpHandStage [data-fp-finger]');
        Array.prototype.forEach.call(groups, function (g) {
            var f = g.getAttribute('data-fp-finger');
            var s = hand + '_' + f;
            var selNow = f === finger;
            g.classList.toggle('selected', selNow);
            g.classList.toggle('enrolled', state.fpEnrolledSlots.indexOf(s) >= 0);
            g.setAttribute('aria-pressed', selNow ? 'true' : 'false');
            g.setAttribute('aria-label', (hand === 'left' ? '左手' : '右手') + (g.getAttribute('data-fp-zh') || f));
        });
        if ($('mfaFpSlotLabel')) $('mfaFpSlotLabel').textContent = '当前选中：' + fpSlotLabel();
    }

    function selectFpSlot(slot, opts) {
        var sel = $('mfaFpSlot');
        if (!sel) return;
        var exists = Array.prototype.some.call(sel.options, function (o) { return o.value === slot; });
        if (!exists) return;
        var prev = state.fpLastSlot;
        sel.value = slot;
        syncFpHandPicker();
        if ((!opts || opts.announce !== false) && prev && prev !== slot) {
            clearFpCapture('');
            if ($('mfaFpCaptureMsg')) {
                $('mfaFpCaptureMsg').className = 'small text-muted';
                $('mfaFpCaptureMsg').textContent = '已选择「' + fpSlotLabel() + '」。点击「按压采集指纹」后，请把该手指按在采集器上并保持不动。';
            }
        }
    }

    function setFpHand(hand) {
        var sel = $('mfaFpSlot');
        if (!sel) return;
        var finger = (sel.value || 'right_thumb').split('_')[1] || 'thumb';
        selectFpSlot((hand === 'left' ? 'left' : 'right') + '_' + finger);
    }

    function bindFpHandPicker() {
        [['left', $('mfaFpHandLeft')], ['right', $('mfaFpHandRight')]].forEach(function (pair) {
            var hand = pair[0], btn = pair[1];
            if (!btn || btn._fpBound) return;
            btn._fpBound = true;
            btn.addEventListener('click', function () { setFpHand(hand); });
        });
        var groups = document.querySelectorAll('#mfaFpHandStage [data-fp-finger]');
        Array.prototype.forEach.call(groups, function (g) {
            if (g._fpBound) return;
            g._fpBound = true;
            var pick = function () { selectFpSlot(state.fpHand + '_' + g.getAttribute('data-fp-finger')); };
            g.addEventListener('click', pick);
            g.addEventListener('keydown', function (ev) {
                if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(); }
            });
        });
        var sel = $('mfaFpSlot');
        if (sel && !sel._fpBound) {
            sel._fpBound = true;
            sel.addEventListener('change', function () { selectFpSlot(sel.value); });
        }
        syncFpHandPicker();
    }

    function loadFpSlots(subject) {
        var node = $('mfaFpSlots');
        if (!node) return Promise.resolve();
        var s = (subject !== undefined ? subject : (activeSubject() || '')).trim();
        if (!s) {
            state.fpEnrolledSlots = [];
            node.textContent = '该人员已录入手指：请先在上方选中人员。';
            syncFpHandPicker();
            return Promise.resolve();
        }
        return get('/api/biometrics/fingerprint/slots?subject=' + encodeURIComponent(s)).then(function (d) {
            var slots = (d && d.slots) || [];
            state.fpEnrolledSlots = slots.map(function (x) { return x.slot; });
            syncFpHandPicker();
            if (!slots.length) {
                node.textContent = '「' + s + '」尚未录入指纹。';
                return;
            }
            var labels = (d && d.slot_labels) || {};
            var parts = slots.map(function (x) {
                return (x.label || labels[x.slot] || x.slot) + '（质量 ' + Number(x.quality || 0).toFixed(2) + '）';
            });
            node.textContent = '「' + s + '」已录入手指：' + parts.join('、');
        }).catch(function (e) {
            state.fpEnrolledSlots = [];
            syncFpHandPicker();
            node.textContent = '读取已录入手指失败：' + errText(e);
        });
    }

    function clearFpCapture(msg) {
        state.fpCapture = null;
        var img = $('mfaFpPreview');
        if (img) {
            img.removeAttribute('src');
            img.style.display = 'none';
        }
        if ($('mfaFpMeta')) $('mfaFpMeta').textContent = '采集后在此预览 300×400 灰度图、质量与模板长度。';
        if ($('mfaFpSubmitBtn')) $('mfaFpSubmitBtn').disabled = true;
        if (msg !== undefined) setMsg($('mfaFpResult'), msg, '');
    }

    function captureFingerprintLive() {
        if (state.fpBusy) return;
        var s = ensureSubject('指纹采集');
        if (!s) return;
        var sec = parseInt(($('mfaFpTimeout') && $('mfaFpTimeout').value) || '15', 10);
        if (isNaN(sec)) sec = 15;
        sec = Math.max(5, Math.min(30, sec));
        state.fpBusy = true;
        state.fpCapture = null;
        var btn = $('mfaFpCaptureBtn');
        var submitBtn = $('mfaFpSubmitBtn');
        if (btn) btn.disabled = true;
        if (submitBtn) submitBtn.disabled = true;
        if ($('mfaFpPreview')) $('mfaFpPreview').style.display = 'none';
        if ($('mfaFpMeta')) $('mfaFpMeta').textContent = '等待手指按压采集器（最长 ' + sec + ' 秒）…';
        setMsg($('mfaFpResult'), '正在等待采集器上的手指按压，请把手指按在采集器上并保持不动…', '');
        // 提示放在采集卡片旁，避免提交结果区来回闪烁
        var capMsg = $('mfaFpCaptureMsg');
        if (capMsg) {
            capMsg.className = 'small text-primary';
            capMsg.textContent = '正在等待按压（最长 ' + sec + ' 秒）…请把手指按在指纹采集器上并保持不动。';
        }
        post('/api/biometrics/fingerprint/live-capture', {timeout_sec: sec}).then(function (d) {            state.fpBusy = false;
            if (btn) btn.disabled = false;
            state.fpCapture = {image_base64: d.image_base64};
            var img = $('mfaFpPreview');
            if (img) {
                img.src = d.image_base64;
                img.style.display = 'inline-block';
            }
            if ($('mfaFpMeta')) {
                $('mfaFpMeta').textContent = '采集成功：' + (d.width || '-') + '×' + (d.height || '-') +
                    ' · 质量 ' + (d.quality || 0) + ' · 模板长度 ' + (d.template_len || 0) + ' 字节（尚未入库，请点右侧「提交指纹录入」）';
            }
            if ($('mfaFpCaptureMsg')) {
                $('mfaFpCaptureMsg').className = 'small text-success';
                $('mfaFpCaptureMsg').textContent = '采集完成（' + fpSlotLabel() + '）。确认右侧预览无误后，点击「提交指纹录入」写入「' + s + '」的对应手指模板。';
            }
            if (submitBtn) submitBtn.disabled = false;
            setMsg($('mfaFpResult'), '', '');
        }).catch(function (e) {
            state.fpBusy = false;
            if (btn) btn.disabled = false;
            if ($('mfaFpCaptureMsg')) {
                $('mfaFpCaptureMsg').className = 'small text-danger';
                $('mfaFpCaptureMsg').textContent = '采集失败：' + errText(e);
            }
            setMsg($('mfaFpResult'), '采集失败：' + errText(e), 'error');
        });
    }

    function submitFingerprintLive() {
        if (state.fpBusy) return;
        var s = ensureSubject('指纹录入');
        if (!s) return;
        if (!state.fpCapture || !state.fpCapture.image_base64) {
            setMsg($('mfaFpResult'), '请先点击「按压采集指纹」完成现场采集，再提交。', 'warn');
            return;
        }
        state.fpBusy = true;
        var btn = $('mfaFpSubmitBtn');
        var capBtn = $('mfaFpCaptureBtn');
        if (btn) btn.disabled = true;
        if (capBtn) capBtn.disabled = true;
        var slotEl = $('mfaFpSlot');
        var slotKey = (slotEl && slotEl.value) || 'right_thumb';
        var slotLabel = fpSlotLabel();
        setMsg($('mfaFpResult'), '正在提取「' + s + ' · ' + slotLabel + '」的指纹细节点模板并原子写入模板库…', '');
        post('/api/biometrics/enroll', {
            subject: s,
            modality: 'fingerprint',
            finger_slot: slotKey,
            image_base64: state.fpCapture.image_base64,
            device_id: 'WEB',
            replace_lower_quality: true
        }).then(function (r) {
            state.fpBusy = false;
            if (capBtn) capBtn.disabled = false;
            clearFpCapture('');
            if ($('mfaFpCaptureMsg')) {
                $('mfaFpCaptureMsg').className = 'small text-success';
                $('mfaFpCaptureMsg').textContent = '已为「' + s + '」完成「' + slotLabel + '」指纹录入。可切换手指继续采集下一根。';
            }
            var extra = (r && r.issues && r.issues.length) ? ('（' + r.issues.join('；') + '）') : '';
            setMsg($('mfaFpResult'), '✔ 「' + s + '」' + slotLabel + '录入成功，模板与加密原始图像已原子写入。' + extra, 'ok');
            loadSubject(s);
            loadFpSlots(s);
        }).catch(function (e) {
            state.fpBusy = false;
            if (capBtn) capBtn.disabled = false;
            if (btn) btn.disabled = false;
            setMsg($('mfaFpResult'), '指纹录入失败（已回滚，不残留半份模板）：' + errText(e), 'error');
        });
    }

    /* ---------- 动态码 2FA（TOTP / Authenticator） ---------- */
    function resetTotpPanel() {
        state.totpPending = false;
        state.totpStatus = null;
        if ($('mfaTotpPendingBox')) $('mfaTotpPendingBox').hidden = true;
        if ($('mfaTotpCode')) $('mfaTotpCode').value = '';
        if ($('mfaTotpQr')) $('mfaTotpQr').textContent = '';
        if ($('mfaTotpManualKey')) $('mfaTotpManualKey').textContent = '';
        if ($('mfaTotpUri')) $('mfaTotpUri').value = '';
        if ($('mfaTotpBoundBox')) $('mfaTotpBoundBox').classList.add('d-none');
        if ($('mfaTotpStatus')) {
            $('mfaTotpStatus').className = 'badge text-bg-secondary';
            $('mfaTotpStatus').textContent = '未选择人员';
        }
    }

    function renderTotpStatus(s, st) {
        var badgeEl = $('mfaTotpStatus');
        if (!badgeEl) return;
        badgeEl.className = 'badge text-bg-secondary';
        if (!s || !st) {
            badgeEl.textContent = '未选择人员';
            $('mfaTotpBoundBox').classList.add('d-none');
            return;
        }
        if (st.bound) {
            badgeEl.className = 'badge text-bg-success';
            badgeEl.textContent = '已绑定动态码';
            $('mfaTotpBoundBox').classList.remove('d-none');
            var info = '';
            if (st.label) info += ' · 备注：' + st.label;
            if (st.confirmed_at) {
                try { info += ' · 绑定于 ' + new Date(st.confirmed_at * 1000).toLocaleString(); } catch (e) { /* ignore */ }
            }
            $('mfaTotpBoundInfo').textContent = info;
        } else {
            badgeEl.textContent = st.pending ? '待确认绑定' : '未绑定动态码';
            $('mfaTotpBoundBox').classList.add('d-none');
        }
    }

    function loadTotpStatus(subject) {
        var s = (subject || activeSubject() || '').trim();
        if (!s) {
            resetTotpPanel();
            return Promise.resolve(null);
        }
        if (!$('mfaTotpStatus')) return Promise.resolve(null);
        return get('/api/biometrics/totp/status?subject=' + encodeURIComponent(s)).then(function (st) {
            if (activeSubject() && activeSubject() !== s) return null;
            state.totpStatus = st;
            renderTotpStatus(s, st);
            return st;
        }).catch(function (e) {
            setMsg($('mfaTotpMsg'), '读取动态码状态失败：' + errText(e), 'error');
            return null;
        });
    }

    function beginTotpEnroll() {
        var s = ensureSubject('绑定动态码 2FA');
        if (!s) return;
        var btn = $('mfaTotpBeginBtn');
        var label = ($('mfaTotpLabelInput').value || '').trim();
        btn.disabled = true;
        setMsg($('mfaTotpMsg'), '正在生成动态码绑定二维码…', '');
        post('/api/biometrics/totp/begin', {subject: s, label: label}).then(function (d) {
            btn.disabled = false;
            state.totpPending = true;
            $('mfaTotpQr').innerHTML = d.qr_svg || '';
            $('mfaTotpManualKey').textContent = d.manual_key || '';
            $('mfaTotpUri').value = d.otpauth_uri || '';
            $('mfaTotpCode').value = '';
            $('mfaTotpPendingBox').hidden = false;
            setMsg($('mfaTotpMsg'), '二维码已生成（10 分钟内有效）：请用 Microsoft Authenticator 扫码或手动输入密钥，再把验证器当前 6 位动态码填入右侧下方并点击「确认绑定」。', 'ok');
            $('mfaTotpCode').focus();
            loadTotpStatus(s);
        }).catch(function (e) {
            btn.disabled = false;
            setMsg($('mfaTotpMsg'), '生成绑定二维码失败：' + errText(e), 'error');
        });
    }

    function confirmTotpEnroll() {
        var s = ensureSubject('确认绑定动态码 2FA');
        if (!s) return;
        if (!state.totpPending) {
            setMsg($('mfaTotpMsg'), '请先点击「生成绑定二维码」，再用身份验证器扫码后输入动态码。', 'warn');
            return;
        }
        var code = ($('mfaTotpCode').value || '').replace(/\D+/g, '');
        $('mfaTotpCode').value = code;
        if (code.length !== 6) {
            setMsg($('mfaTotpMsg'), '请输入验证器上显示的 6 位数字动态码。', 'warn');
            $('mfaTotpCode').focus();
            return;
        }
        var btn = $('mfaTotpConfirmBtn');
        btn.disabled = true;
        setMsg($('mfaTotpMsg'), '正在校验动态码并确认绑定…', '');
        post('/api/biometrics/totp/confirm', {subject: s, code: code}).then(function (st) {
            btn.disabled = false;
            state.totpPending = false;
            $('mfaTotpPendingBox').hidden = true;
            $('mfaTotpQr').textContent = '';
            $('mfaTotpManualKey').textContent = '';
            $('mfaTotpUri').value = '';
            $('mfaTotpCode').value = '';
            state.totpStatus = st;
            renderTotpStatus(s, st);
            setMsg($('mfaTotpMsg'), '✔ 动态码 2FA 绑定成功。现在可把「动态码（2FA）」加入该人员的认证策略，或直接打开核验测试页签验证动态码。', 'ok');
            loadSubject(s);
        }).catch(function (e) {
            btn.disabled = false;
            $('mfaTotpCode').value = '';
            setMsg($('mfaTotpMsg'), '绑定失败：' + errText(e), 'error');
            $('mfaTotpCode').focus();
        });
    }

    function deleteTotp() {
        var s = ensureSubject('解绑动态码 2FA');
        if (!s) return;
        if (!window.confirm('确定解绑「' + s + '」的动态码 2FA 身份验证器吗？\n解绑后该人员将无法用手机动态码通过认证，需重新扫码绑定。')) return;
        var btn = $('mfaTotpDeleteBtn');
        btn.disabled = true;
        post('/api/biometrics/totp/delete', {subject: s}).then(function (d) {
            btn.disabled = false;
            state.totpPending = false;
            $('mfaTotpPendingBox').hidden = true;
            $('mfaTotpQr').textContent = '';
            $('mfaTotpManualKey').textContent = '';
            $('mfaTotpUri').value = '';
            $('mfaTotpCode').value = '';
            var st = d.totp || {subject: s, bound: false, pending: false};
            state.totpStatus = st;
            renderTotpStatus(s, st);
            setMsg($('mfaTotpMsg'), d.deleted ? ('已解绑「' + s + '」的动态码身份验证器。') : '该人员当前未绑定动态码。', d.deleted ? 'ok' : '');
            loadSubject(s);
        }).catch(function (e) {
            btn.disabled = false;
            setMsg($('mfaTotpMsg'), '解绑失败：' + errText(e), 'error');
        });
    }

    /* ---------- Tab 切换 ---------- */
    function switchTab(name) {
        var tabs = {sig: 'mfaTabSig', voice: 'mfaTabVoice', nfc: 'mfaTabNfc', totp: 'mfaTabTotp', fingerprint: 'mfaTabFingerprint', verify: 'mfaTabVerify', calib: 'mfaTabCalib'};
        Object.keys(tabs).forEach(function (k) {
            $(tabs[k]).hidden = (k !== name);
        });
        var navBtns = document.querySelectorAll('#mfaTabsNav [data-mfa-tab]');
        navBtns.forEach(function (b) {
            b.classList.toggle('active', b.getAttribute('data-mfa-tab') === name);
        });
        if (name === 'sig') ensureSigPad();
        if (name === 'nfc') loadSectorConfig();
        if (name === 'totp') loadTotpStatus();
        if (name === 'fingerprint') loadFpSlots();
        if (name === 'verify') {
            ensureVerifySigPad();
            if (state.verifySigPad && state.verifySigPad._resize) state.verifySigPad._resize();
        }
    }

    /* ---------- 绑定事件 ---------- */
    function init() {
        var card = $('mfaAdminCard');
        if (!card) return;

        loadPeople(false);
        get('/api/biometrics/factors?context=web').then(function (d) {
            state.edgeHardware = d.edge_hardware || {};
            refreshVoiceSettingsFields(d.voice_settings);
            refreshPromptDigits();
        }).catch(function () { refreshPromptDigits(); });

        $('mfaRefreshAllBtn').addEventListener('click', function () {
            loadPeople(true);
            var s = activeSubject();
            if (s) loadSubject(s);
        });

        $('mfaPersonSelect').addEventListener('change', function () {
            var v = $('mfaPersonSelect').value;
            if (v) {
                $('mfaPersonInput').value = v;
                loadSubject(v);
            }
        });
        $('mfaPersonInput').addEventListener('keydown', function (ev) {
            if (ev.key === 'Enter') { ev.preventDefault(); loadSubject(activeSubject()); }
        });
        $('mfaLoadPersonBtn').addEventListener('click', function () { loadSubject(activeSubject()); });

        function closestByAttr(node, attr) {
            while (node && node.nodeType === 1) {
                if (node.getAttribute(attr) !== null) return node;
                node = node.parentNode;
            }
            return null;
        }

        // 因子卡片「加入策略」按钮
        $('mfaFactorList').addEventListener('click', function (ev) {
            var btn = closestByAttr(ev.target, 'data-add-factor');
            if (!btn || btn.disabled) return;
            addFactorToExpr(btn.getAttribute('data-add-factor'));
        });

        // 组合规则构建器事件委托（严格零内联事件）
        $('mfaExprBuilder').addEventListener('change', function (ev) {
            var t = ev.target;
            if (!t || !t.classList || !t.classList.contains('mfa-group-op')) return;
            var path = t.getAttribute('data-expr-path') || 'r';
            var g = exprNodeAt(state.exprDraft, path);
            if (g && !g.factor) {
                g.op = t.value === 'or' ? 'or' : 'and';
                renderExprBuilder();
            }
        });
        $('mfaExprBuilder').addEventListener('click', function (ev) {
            var btn = closestByAttr(ev.target, 'data-expr-action');
            if (!btn || btn.disabled) return;
            var action = btn.getAttribute('data-expr-action');
            var path = btn.getAttribute('data-expr-path') || 'r';
            if (!state.exprDraft) state.exprDraft = exprDefaultDraft();
            if (action === 'add-leaf') {
                var foot = btn.parentNode;
                var sel = foot ? foot.querySelector('.mfa-add-leaf-select') : null;
                var key = sel ? sel.value : '';
                if (!key) {
                    setMsg($('mfaPolicyMsg'), '请先在左侧下拉框选择要添加的认证因子。', 'warn');
                    return;
                }
                var gAdd = exprNodeAt(state.exprDraft, path);
                if (!gAdd || gAdd.factor) return;
                if (!Array.isArray(gAdd.children)) gAdd.children = [];
                gAdd.children.push({factor: key});
                renderExprBuilder();
                renderCatalog();
            } else if (action === 'add-group') {
                var gSub = exprNodeAt(state.exprDraft, path);
                if (!gSub || gSub.factor) return;
                if (!Array.isArray(gSub.children)) gSub.children = [];
                gSub.children.push({op: 'or', children: []});
                renderExprBuilder();
                setMsg($('mfaPolicyMsg'), '已添加子分组：请选择「且 / 或」并在子分组内添加因子；空分组不会保存。', 'info');
            } else if (action === 'remove-node') {
                if (path === 'r') return;
                var hit = exprParentAndIndex(state.exprDraft, path);
                if (hit.parent && Array.isArray(hit.parent.children) && hit.index >= 0) {
                    hit.parent.children.splice(hit.index, 1);
                    renderExprBuilder();
                    renderCatalog();
                }
            }
        });

        $('mfaSavePolicyBtn').addEventListener('click', function () {
            var s = ensureSubject('保存策略');
            if (!s) return;
            var clean = cleanExpression(state.exprDraft);
            if (!clean) {
                setMsg($('mfaPolicyMsg'), '请至少添加 1 个认证因子（若想恢复默认人脸单因子，请点右侧「删除策略」）。', 'warn');
                return;
            }
            var factors = expressionLeaves(clean);
            if (factors.indexOf('voiceprint') !== -1) {
                setMsg($('mfaPolicyMsg'), '保存被拦截：安全策略禁止「声纹·自由朗读」作为认证因子，请使用「声纹·数字口令挑战」。', 'error');
                return;
            }
            if (expressionNfcUnsafe(clean)) {
                setMsg($('mfaPolicyMsg'), '保存被拦截：NFC 卡号可被复制/模拟，只能作辅助因子；当前组合允许仅凭 NFC 就通过。请改用「且」与生物特征组合，例如 NFC 且（人脸 或 指纹）。', 'error');
                return;
            }
            // 门禁策略作用于边缘现场：组合中的因子若边缘本机缺实采硬件，明确列出并二次确认，防误配锁门
            var eh = state.edgeHardware || {};
            var es = eh.edge_selectable || {};
            var lacking = factors.filter(function (k) { return es[k] === false && k !== 'face'; });
            if (lacking.length) {
                var names = lacking.map(function (k) { return factorLabelClient(k); }).join('、');
                if (!window.confirm('边缘端（树莓派本机）当前缺少以下因子的现场实采硬件：\n  ' + names +
                    '\n\n当前组合：' + expressionText(clean) + '\n缺少硬件的因子在现场无法完成，可能导致「且」条件无法满足而开不了门。' +
                    '\n如果你是想提前预配策略（例如设备即将到货），可点「确定」继续保存；否则建议先取消并调整组合。\n\n确定继续保存吗？')) {
                    return;
                }
            }
            var body = {
                subject: s,
                expr: clean,
                enabled: true,
                enforce_enrolled: $('mfaEnforceEnrolled').checked
            };
            post('/api/biometrics/policy', body).then(function () {
                return loadSubject(s).then(function () { return loadPeople(true); }).then(function () {
                    setMsg($('mfaPolicyMsg'), '保存成功：已为「' + s + '」应用组合策略：' + expressionText(clean) +
                        '（无感/自动核验按此规则执行）', 'ok');
                });
            }).catch(function (e) {
                setMsg($('mfaPolicyMsg'), '保存失败：' + errText(e) + (e.status === 403 ? '（该操作仅管理员可用）' : ''), 'error');
            });
        });

        $('mfaDeletePolicyBtn').addEventListener('click', function () {
            var s = ensureSubject('删除策略');
            if (!s) return;
            if (!window.confirm('确定删除「' + s + '」的多因子策略吗？\n删除后该人员将恢复默认人脸核验流程。')) return;
            post('/api/biometrics/policy/delete', {subject: s}).then(function () {
                state.policy = null;
                loadSubject(s).then(function () { loadPeople(true); });
            }).catch(function (e) {
                setMsg($('mfaPolicyMsg'), '删除失败：' + errText(e), 'error');
            });
        });

        document.querySelectorAll('#mfaTabsNav [data-mfa-tab]').forEach(function (b) {
            b.addEventListener('click', function () { switchTab(b.getAttribute('data-mfa-tab')); });
        });

        // 签名录入
        $('mfaSigAddSampleBtn').addEventListener('click', function () {
            ensureSigPad();
            if (!state.sigPad || state.sigPad.point_count() < 8) {
                setMsg($('mfaSigMsg'), '签名笔迹过少，请先完整签一个名字再收录。', 'warn');
                return;
            }
            var p = state.sigPad.get_payload();
            var img = state.sigPad.toCleanImageDataURL();
            p.image_base64 = img;
            state.sigSamples.push(p);
            state.sigThumbs.push(img);
            state.sigPad.clear();
            renderSigList();
            setMsg($('mfaSigMsg'), '已收录第 ' + state.sigSamples.length + ' 次签名，可继续签下一次或点击「提交签名录入」。', 'ok');
        });
        $('mfaSigClearListBtn').addEventListener('click', function () {
            state.sigSamples = [];
            state.sigThumbs = [];
            renderSigList();
            setMsg($('mfaSigMsg'), '已清空待提交签名列表（已写入库中的模板不受影响）。', '');
        });
        $('mfaSigSubmitBtn').addEventListener('click', function () {
            var s = ensureSubject('签名录入');
            if (!s) return;
            ensureSigPad();
            var list = state.sigSamples.slice();
            var firstThumb = state.sigThumbs.slice();
            if (!list.length && state.sigPad && state.sigPad.point_count() >= 8) {
                var p = state.sigPad.get_payload();
                p.image_base64 = state.sigPad.toCleanImageDataURL();
                list.push(p);
            }
            if (!list.length) {
                setMsg($('mfaSigMsg'), '请先在画板签名，或先点击「收录本次签名」。', 'warn');
                return;
            }
            setMsg($('mfaSigMsg'), '正在校验并原子写入 ' + list.length + ' 次签名样本…', '');
            var body = {subject: s, modality: 'signature', signature_list: list, image_base64: firstThumb[0] || list[0].image_base64};
            post('/api/biometrics/enroll', body).then(function (r) {
                setMsg($('mfaSigMsg'), '签名录入成功！' + ((r && r.issues && r.issues.length) ? r.issues.join('；') : ''), 'ok');
                state.sigSamples = []; state.sigThumbs = [];
                if (state.sigPad) state.sigPad.clear();
                renderSigList();
                loadSubject(s);
            }).catch(function (e) {
                setMsg($('mfaSigMsg'), '录入失败（已回滚，不残留半份模板）：' + errText(e), 'error');
            });
        });

        card.addEventListener('click', function (ev) {
            var t = ev.target;
            if (!t || !t.getAttribute) return;
            if (t.hasAttribute('data-mfa-remove-sig')) {
                var i = parseInt(t.getAttribute('data-mfa-remove-sig'), 10);
                state.sigSamples.splice(i, 1);
                state.sigThumbs.splice(i, 1);
                renderSigList();
            } else if (t.hasAttribute('data-mfa-remove-clip')) {
                var j = parseInt(t.getAttribute('data-mfa-remove-clip'), 10);
                state.voiceClips.splice(j, 1);
                renderClips();
            } else if (t.hasAttribute('data-mfa-remove-calib')) {
                var row = t.closest('.mfa-calib-row');
                if (row && row.parentNode) row.parentNode.removeChild(row);
            }
        });

        // 声纹录入与参数
        $('mfaGenChallengeBtn').addEventListener('click', refreshPromptDigits);
        var voiceRec = makeMicRecorder($('mfaRecState'), $('mfaMicRecordBtn'), '开始麦克风录音', function (res) {
            if (res.error) { setMsg($('mfaVoiceMsg'), res.error, 'error'); return; }
            state.voiceClips.push({name: '麦克风录音 ' + res.seconds + 's', dataUrl: res.dataUrl});
            renderClips();
            setMsg($('mfaVoiceMsg'), '已加入录音片段，可继续添加或点击「提交声纹录入」。', 'ok');
            refreshPromptDigits();
        });
        $('mfaMicRecordBtn').addEventListener('click', voiceRec.toggle);

        $('mfaVoiceFileInput').addEventListener('change', function () {
            var files = Array.prototype.slice.call($('mfaVoiceFileInput').files || []).slice(0, 6);
            var jobs = files.map(function (f) {
                return blobToDataUrl(f).then(function (u) { state.voiceClips.push({name: f.name, dataUrl: u}); });
            });
            Promise.all(jobs).then(function () {
                $('mfaVoiceFileInput').value = '';
                renderClips();
                setMsg($('mfaVoiceMsg'), '已导入 WAV 文件，点击「提交声纹录入」生效。', 'ok');
            }).catch(function (e) { setMsg($('mfaVoiceMsg'), errText(e), 'error'); });
        });

        $('mfaVoiceClearBtn').addEventListener('click', function () {
            state.voiceClips = [];
            renderClips();
            setMsg($('mfaVoiceMsg'), '已清空待提交音频列表。', '');
        });

        $('mfaVoiceSubmitBtn').addEventListener('click', function () {
            var s = ensureSubject('声纹录入');
            if (!s || !state.voiceClips.length) return;
            var urls = state.voiceClips.map(function (c) { return c.dataUrl; });
            setMsg($('mfaVoiceMsg'), '正在提取声纹特征并原子录入…', '');
            post('/api/biometrics/enroll', {
                subject: s, modality: 'voiceprint', device_id: 'WEB',
                audio_base64: urls[0], audio_list: urls
            }).then(function (r) {
                var issues = (r && r.issues) ? r.issues.join('；') : '';
                setMsg($('mfaVoiceMsg'), '声纹模板录入成功！' + issues + '（可在上方勾选「声纹·数字口令挑战」因子使用；自由朗读声纹不可作为认证因子）', 'ok');
                state.voiceClips = [];
                renderClips();
                loadSubject(s);
            }).catch(function (e) {
                setMsg($('mfaVoiceMsg'), '声纹录入失败（已回滚）：' + errText(e), 'error');
            });
        });

        $('mfaSaveVoiceSettingsBtn').addEventListener('click', function () {
            var body = {
                voice_threshold: parseFloat($('mfaVoiceThreshold').value),
                content_threshold: parseFloat($('mfaContentThreshold').value),
                challenge_length: parseInt($('mfaChallengeLen').value, 10)
            };
            post('/api/biometrics/settings/voice', body).then(function (d) {
                refreshVoiceSettingsFields(d);
                setMsg($('mfaVoiceMsg'), '声纹参数已保存并即时生效。', 'ok');
            }).catch(function (e) {
                setMsg($('mfaVoiceMsg'), '保存参数失败：' + errText(e) + (e.status === 403 ? '（需管理员登录）' : ''), 'error');
            });
        });

        // 核验测试
        $('mfaVerifyGenBtn').addEventListener('click', function () {
            var s = activeSubject();
            if (!s) {
                setMsg($('mfaVerifyResult'), '请先在页面上方选择目标人员后再签发口令（口令与人员绑定，不支持匿名口令）', 'warn');
                return;
            }
            post('/api/biometrics/voice/challenge', {subject: s, length: parseInt($('mfaChallengeLen').value, 10) || 6})
                .then(function (d) {
                    state.verifyChallengeId = d.challenge_id;
                    $('mfaVerifyChallengeText').textContent = String(d.digits || '').split('').join(' ');
                })
                .catch(function (e) { setMsg($('mfaVerifyResult'), '口令签发失败：' + errText(e), 'error'); });
        });

        var verifyRec = makeMicRecorder($('mfaVerifyRecState'), $('mfaVerifyRecBtn'), '开始录音', function (res) {
            if (res.error) { setMsg($('mfaVerifyAudioInfo'), res.error, 'error'); return; }
            state.verifyAudioDataUrl = res.dataUrl;
            $('mfaVerifyAudioInfo').textContent = '已录制测试音频（' + res.seconds + ' 秒）';
        });
        $('mfaVerifyRecBtn').addEventListener('click', verifyRec.toggle);

        $('mfaVerifyVoiceFile').addEventListener('change', function () {
            var f = ($('mfaVerifyVoiceFile').files || [])[0];
            if (!f) return;
            blobToDataUrl(f).then(function (u) {
                state.verifyAudioDataUrl = u;
                $('mfaVerifyAudioInfo').textContent = '已选择文件：' + f.name;
            });
        });

        $('mfaVerifyRunBtn').addEventListener('click', function () {
            var s = ensureSubject('声纹核验');
            if (!s) return;
            if (!state.verifyAudioDataUrl) {
                renderVerifyResult($('mfaVerifyResult'), {passed: false, results: {}, reason: '请先录音或选择 WAV 测试音频'}, '');
                return;
            }
            if (!state.verifyChallengeId) {
                renderVerifyResult($('mfaVerifyResult'), {passed: false, results: {}, reason: '请先点击「签发测试口令」并朗读刚签发的数字'}, '');
                return;
            }
            var pol = state.policy;
            var hasVc = pol && pol.enabled && (pol.factors || []).indexOf('voice_challenge') >= 0;
            var body = {
                subject: s,
                challenge_id: state.verifyChallengeId,
                samples: {voice_challenge: {audio_base64: state.verifyAudioDataUrl}},
                require_face_liveness: false
            };
            var modeLabel = '';
            if (!hasVc) {
                body.override_policy = {rule: 'all', factors: ['voice_challenge']};
                modeLabel = '临时单因子测试';
            } else {
                modeLabel = '按已保存策略（all 缺人脸等其它项时整体不放行，可看下方分项得分）';
            }
            post('/api/biometrics/verify/mfa', body).then(function (d) {
                state.verifyChallengeId = '';
                $('mfaVerifyChallengeText').textContent = '已作废（请重新签发）';
                renderVerifyResult($('mfaVerifyResult'), d, modeLabel);
            }).catch(function (e) {
                state.verifyChallengeId = '';
                $('mfaVerifyChallengeText').textContent = '已作废（请重新签发）';
                renderVerifyResult($('mfaVerifyResult'), {passed: false, results: {}, reason: errText(e)}, '防重放拦截/校验失败');
            });
        });

        $('mfaSigVerifyBtn').addEventListener('click', function () {
            var s = ensureSubject('签名核验');
            if (!s) return;
            ensureVerifySigPad();
            var box = $('mfaSigVerifyResult');
            if (!state.verifySigPad || state.verifySigPad.point_count() < 8) {
                setMsg(box, '请先完整签一次名字再核验。', 'warn');
                return;
            }
            var p = state.verifySigPad.get_payload();
            p.image_base64 = state.verifySigPad.toCleanImageDataURL();
            setMsg(box, '正在比对…', '');
            post('/api/biometrics/verify/mfa', {
                subject: s,
                override_policy: {rule: 'all', factors: ['signature']},
                samples: {signature: p}
            }).then(function (d) {
                renderVerifyResult(box, d, '签名 1:1 比对');
            }).catch(function (e) {
                setMsg(box, '核验失败：' + errText(e), 'error');
            });
        });

        // NFC 卡管理（严格 CSP：全部事件绑定在此，无内联事件）
        $('mfaNfcUidInput').addEventListener('keydown', function (ev) {
            if (ev.key === 'Enter') {
                ev.preventDefault();
                var uid = acceptNfcInput($('mfaNfcUidInput'), 'nfcUid', $('mfaNfcMsg'));
                if (uid) setMsg($('mfaNfcMsg'), '已读取卡号 ****' + uid.slice(-4) + '（长度 ' + (uid.length / 2) + ' 字节），可填备注后点「绑定给当前人员」。', 'ok');
            }
        });
        $('mfaNfcUidInput').addEventListener('focus', function () {
            this.select();
        });
        $('mfaNfcReaderBtn').addEventListener('click', function () {
            readNfcHardware($('mfaNfcReaderBtn'), $('mfaNfcMsg'), function (uid) {
                $('mfaNfcUidInput').value = uid;
                acceptNfcInput($('mfaNfcUidInput'), 'nfcUid', $('mfaNfcMsg'));
                setMsg($('mfaNfcMsg'), '读卡器已读取卡号 ****' + uid.slice(-4) + '，可填备注后点「绑定给当前人员」。', 'ok');
            });
        });
        $('mfaNfcBindBtn').addEventListener('click', function () {
            var s = ensureSubject('绑定 NFC 卡');
            if (!s) return;
            var uid = '';
            if ($('mfaNfcUidInput').value.trim()) {
                uid = acceptNfcInput($('mfaNfcUidInput'), 'nfcUid', $('mfaNfcMsg'));
                if (!uid) return;
            } else if (state.nfcUid) {
                uid = state.nfcUid;
            } else {
                setMsg($('mfaNfcMsg'), '请先刷卡、读卡或输入卡号。', 'warn');
                return;
            }
            var btn = $('mfaNfcBindBtn');
            btn.disabled = true;
            setMsg($('mfaNfcMsg'), '正在绑定…', '');
            post('/api/biometrics/enroll', {
                subject: s, modality: 'nfc', uid: uid,
                card_label: $('mfaNfcLabelInput').value.trim()
            }).then(function (d) {
                btn.disabled = false;
                state.nfcUid = '';
                $('mfaNfcLabelInput').value = '';
                var detail = d && d.detail ? d.detail : {};
                var repCnt = (d && d.replaced_count != null) ? Number(d.replaced_count) : Number(detail.replaced_count || 0);
                var repTip = repCnt > 0 ? (' 已同步注销本人名下 ' + repCnt + ' 张旧卡（旧卡即刻失效，一人一卡）。') : '（当前本人唯一有效卡）。';
                setMsg($('mfaNfcMsg'), '已为「' + s + '」绑定卡片「' + (detail.label || '') + '」（' + (detail.masked_uid || '') + '）。' + repTip, 'ok');
                return loadSubject(s);
            }).catch(function (e) {
                btn.disabled = false;
                setMsg($('mfaNfcMsg'), '绑定失败：' + errText(e), 'error');
            });
        });
        $('mfaNfcClearBtn').addEventListener('click', function () {
            state.nfcUid = '';
            $('mfaNfcUidInput').value = '';
            $('mfaNfcUidInput').placeholder = '点此框后刷免驱键盘读卡器（自动输入并回车），或手动输入卡号';
            $('mfaNfcLabelInput').value = '';
            setMsg($('mfaNfcMsg'), '已清空输入。', '');
        });

        // NFC 核验测试
        $('mfaVerifyNfcInput').addEventListener('keydown', function (ev) {
            if (ev.key === 'Enter') {
                ev.preventDefault();
                runNfcVerify(false);
            }
        });
        $('mfaVerifyNfcReadBtn').addEventListener('click', function () {
            readNfcHardware($('mfaVerifyNfcReadBtn'), $('mfaVerifyNfcResult'), function (uid) {
                state.verifyNfcUid = uid;
                $('mfaVerifyNfcInput').value = '';
                runNfcVerify(false);
            });
        });
        $('mfaVerifyNfcBtn').addEventListener('click', function () { runNfcVerify(false); });
        $('mfaVerifyNfcPolicyBtn').addEventListener('click', function () { runNfcVerify(true); });
        $('mfaNfcSectorSaveKeyBtn').addEventListener('click', function () { saveSectorConfig($('mfaNfcSectorSaveKeyBtn')); });
        $('mfaNfcSectorBindBtn').addEventListener('click', function () { bindSectorCardLive($('mfaNfcSectorBindBtn')); });
        $('mfaVerifyNfcSectorBtn').addEventListener('click', function () { verifySectorCardLive($('mfaVerifyNfcSectorBtn')); });

        // 指纹现场录入（服务端采集器）
        bindFpHandPicker();
        if ($('mfaFpCaptureBtn')) {
            $('mfaFpCaptureBtn').addEventListener('click', captureFingerprintLive);
        }
        if ($('mfaFpSubmitBtn')) {
            $('mfaFpSubmitBtn').addEventListener('click', submitFingerprintLive);
        }
        if ($('mfaFpClearBtn')) {
            $('mfaFpClearBtn').addEventListener('click', function () {
                if (state.fpBusy) return;
                clearFpCapture('已清空待提交指纹（已写入库中的模板不受影响）。');
                if ($('mfaFpCaptureMsg')) {
                    $('mfaFpCaptureMsg').className = 'small text-muted';
                    $('mfaFpCaptureMsg').textContent = '尚未采集。点击「按压采集指纹」后，请把手指按在采集器上并保持不动。';
                }
            });
        }

        // 动态码 2FA（TOTP / Authenticator）
        if ($('mfaTotpBeginBtn')) {
            $('mfaTotpBeginBtn').addEventListener('click', beginTotpEnroll);
        }
        if ($('mfaTotpConfirmBtn')) {
            $('mfaTotpConfirmBtn').addEventListener('click', confirmTotpEnroll);
        }
        if ($('mfaTotpDeleteBtn')) {
            $('mfaTotpDeleteBtn').addEventListener('click', deleteTotp);
        }
        if ($('mfaTotpCode')) {
            $('mfaTotpCode').addEventListener('input', function () {
                var clean = ($('mfaTotpCode').value || '').replace(/\D+/g, '').slice(0, 6);
                if (clean !== $('mfaTotpCode').value) $('mfaTotpCode').value = clean;
            });
            $('mfaTotpCode').addEventListener('keydown', function (ev) {
                if (ev.key === 'Enter') { ev.preventDefault(); confirmTotpEnroll(); }
            });
        }

        // 校准
        addCalibRow('');
        addCalibRow('');
        $('mfaCalibAddPersonBtn').addEventListener('click', function () { addCalibRow(''); });
        $('mfaCalibRunBtn').addEventListener('click', function () {
            if (state.calibBusy) return;
            var rows = Array.prototype.slice.call(document.querySelectorAll('.mfa-calib-row'));
            var tasks = [];
            var seen = {};
            try {
                rows.forEach(function (r) {
                    var nm = (r.querySelector('.mfa-calib-name').value || '').trim();
                    var files = Array.prototype.slice.call(r.querySelector('.mfa-calib-files').files || []).slice(0, 5);
                    if (!nm && !files.length) return;
                    if (!nm) throw new Error('存在选择了文件但未填写姓名的行');
                    if (seen[nm]) throw new Error('姓名重复：' + nm);
                    seen[nm] = true;
                    tasks.push({name: nm, files: files});
                });
            } catch (ve) {
                $('mfaCalibResult').textContent = ve.message;
                return;
            }
            if (tasks.length < 2 || tasks.some(function (t) { return t.files.length < 2; })) {
                $('mfaCalibResult').textContent = '请至少提供 2 位不同姓名的人员，且每人至少选择 2 段 WAV 录音。';
                return;
            }
            state.calibBusy = true;
            var btn = $('mfaCalibRunBtn');
            btn.disabled = true;
            btn.textContent = '正在提取声纹并计算分布…';
            $('mfaCalibResult').textContent = '正在处理，请稍候（大文件可能需要十几秒）…';
            var bodyPromise = Promise.all(tasks.map(function (t) {
                return Promise.all(t.files.map(blobToDataUrl)).then(function (urls) {
                    return {name: t.name, urls: urls};
                });
            })).then(function (arr) {
                var map = {};
                arr.forEach(function (x) { map[x.name] = x.urls; });
                return post('/api/biometrics/voice/calibrate', {
                    samples_by_subject: map,
                    target_far: parseFloat($('mfaCalibTargetFar').value),
                    apply: false
                });
            });
            bodyPromise.then(function (ev) {
                state.calibBusy = false;
                btn.disabled = false;
                btn.textContent = '开始实测校准';
                renderCalibResult(ev);
            }).catch(function (e) {
                state.calibBusy = false;
                btn.disabled = false;
                btn.textContent = '开始实测校准';
                $('mfaCalibResult').textContent = '校准失败：' + errText(e);
            });
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
