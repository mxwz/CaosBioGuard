/* Externalized page script (strict script-src CSP compliant). */
const __DS_31269337 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_31269337(k) { return __DS_31269337[k] === undefined ? '' : __DS_31269337[k]; }
const SPECS = JSON.parse(__J_31269337('p0'));
const SUBJECTS = JSON.parse(__J_31269337('p1'));
const ALL_DEVICES = JSON.parse(__J_31269337('p2'));
const BUSINESS_TEMPLATES = JSON.parse(__J_31269337('p3'));
const SPEC_MAP = Object.fromEntries(SPECS.map(s => [s.name, s]));
const SAMPLE_HINT = {
    face: '人脸图片（jpg/png）', palmprint: '掌纹图片', fingerprint: '指纹图片',
    vein: '静脉图片', iris: '虹膜图片', retina: '眼底图片',
    voiceprint: 'WAV 音频', gait: '短视频（mp4）', signature: '签名图片（PNG/JPG）或分通道校准 JSON；推荐在线录入'
};
const SAMPLE_ACCEPT = {
    voiceprint: 'audio/wav,audio/x-wav', gait: 'video/mp4,video/*', signature: 'image/*,.json'
};
const ADMIN_KEY_LABELS = {face: '人脸', signature: '签名'};
const IS_SUPER = (__J_31269337('p4') === 'true');
const MOD_LABELS = {face: '人脸', voiceprint: '声纹', fingerprint: '指纹', palmprint: '掌纹',
                    vein: '指静脉', iris: '虹膜', retina: '视网膜', gait: '步态', signature: '签名'};
const GROUP_LABELS = {attendance: '考勤', access: '门禁'};
const LIST_LABELS = {white: '白名单', black: '黑名单'};

// ---------------------------------------------------------------------------
// 多选筛选 + 姓名模糊搜索（子序列 / 拼音 / 首字母）
// ---------------------------------------------------------------------------
const FILTER_MENUS = {
    groups: 'filterGroupsMenu', lists: 'filterListsMenu', devices: 'filterDevicesMenu',
    modalities: 'filterModalitiesMenu', roles: 'filterRolesMenu'
};
const SELECTED = {groups: new Set(), lists: new Set(), devices: new Set(),
                  modalities: new Set(), roles: new Set()};

function escHtml(value) {
    return String(value).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;',
                                                     '"': '&quot;', "'": '&#39;'}[c]));
}

function renderFilterMenu(kind, options) {
    const menu = document.getElementById(FILTER_MENUS[kind]);
    if (!menu) return;
    if (!options.length) {
        menu.innerHTML = '<span class="text-muted small px-2">没有可选项</span>';
        return;
    }
    menu.innerHTML = options.map(([value, label]) => `
        <label class="dropdown-item d-flex align-items-center gap-2 rounded">
            <input class="form-check-input mt-0 filter-check" type="checkbox"
                   data-filter-kind="${kind}" value="${escHtml(value)}">
            <span>${escHtml(label)}</span>
        </label>`).join('');
}

function buildFilters() {
    const groups = new Set(['attendance', 'access']);
    const devices = new Set(ALL_DEVICES || []);
    const modalities = new Set(Object.keys(MOD_LABELS));
    SUBJECTS.forEach(row => {
        (row.groups || '').split(',').forEach(g => { if (g && g !== 'all') groups.add(g); });
        (row.devices || []).forEach(d => { if (d) devices.add(d); });
        (row.modality_keys || []).forEach(m => { if (m) modalities.add(m); });
    });
    renderFilterMenu('groups', [...groups].map(g => [g, GROUP_LABELS[g] || g]));
    renderFilterMenu('lists', [['white', '白名单'], ['black', '黑名单']]);
    renderFilterMenu('devices', [...devices].map(d => [d, d === 'admin' ? '全局设备' : d]));
    renderFilterMenu('modalities', [...modalities].map(m => [m, SPEC_MAP[m]?.label || MOD_LABELS[m] || m]));
    renderFilterMenu('roles', [['admin', '云端管理员'], ['user', '普通人员']]);
    document.querySelectorAll('.filter-check').forEach(cb => {
        cb.addEventListener('change', () => {
            const kind = cb.dataset.filterKind;
            if (cb.checked) SELECTED[kind].add(cb.value); else SELECTED[kind].delete(cb.value);
            applyFilters();
        });
    });
}

function normalizeSearch(value) {
    return String(value || '').toLowerCase().replace(/[\s\-_·.·]/g, '');
}

function isSubsequence(query, text) {
    if (!query) return true;
    let pos = 0;
    for (const ch of text) {
        if (ch === query[pos]) pos += 1;
        if (pos >= query.length) return true;
    }
    return false;
}

function matchesName(row, query) {
    if (!query) return true;
    const name = normalizeSearch(row.dataset.subject);
    const hay = normalizeSearch(row.dataset.search);
    return name.includes(query) || hay.includes(query) || isSubsequence(query, hay);
}

function matchesFilter(row, kind) {
    const selected = SELECTED[kind];
    if (!selected.size) return true;
    const dataKey = {groups: 'groups', lists: 'list', devices: 'devices',
                     modalities: 'modalities', roles: 'role'}[kind] || kind;
    const values = String(row.dataset[dataKey] || '').split(/[|,]/).filter(Boolean);
    if (kind === 'groups') {
        return values.includes('all') || values.some(v => selected.has(v));
    }
    if (kind === 'devices') {
        return values.includes('admin') || values.some(v => selected.has(v));
    }
    return values.some(v => selected.has(v));
}

function updateFilterCounts() {
    Object.entries(SELECTED).forEach(([kind, set]) => {
        const badge = document.querySelector(`[data-count-for="${kind}"]`);
        if (!badge) return;
        badge.textContent = set.size;
        badge.className = 'badge filter-count ' + (set.size ? 'text-bg-primary' : 'text-bg-secondary');
    });
}

function applyFilters() {
    const query = normalizeSearch(document.getElementById('featureSearch').value);
    const rows = [...document.querySelectorAll('.subject-row')];
    let visible = 0;
    rows.forEach(row => {
        const show = matchesName(row, query)
            && matchesFilter(row, 'groups') && matchesFilter(row, 'lists')
            && matchesFilter(row, 'devices') && matchesFilter(row, 'modalities')
            && matchesFilter(row, 'roles');
        row.classList.toggle('d-none', !show);
        if (show) visible += 1;
    });
    const emptyRow = document.getElementById('emptyRow');
    if (emptyRow) emptyRow.classList.toggle('d-none', rows.length > 0);
    const noMatch = document.getElementById('noMatchRow');
    if (noMatch) noMatch.classList.toggle('d-none', !(rows.length > 0 && visible === 0));
    document.getElementById('filterSummary').textContent =
        rows.length ? `显示 ${visible} / ${rows.length} 人` : '';
    updateFilterCounts();
}

document.getElementById('featureSearch').addEventListener('input', applyFilters);
document.getElementById('clearFilters').addEventListener('click', () => {
    document.getElementById('featureSearch').value = '';
    Object.values(SELECTED).forEach(set => set.clear());
    document.querySelectorAll('.filter-check').forEach(cb => { cb.checked = false; });
    applyFilters();
});
buildFilters();
applyFilters();

function syncDeviceChecks(changed) {
    const admin = document.getElementById('dev_admin');
    const boxes = [...document.querySelectorAll('.device-checkbox')];
    if (changed === admin && admin.checked) boxes.forEach(cb => cb.checked = false);
    if (changed !== admin && boxes.some(cb => cb.checked)) admin.checked = false;
}
document.getElementById('dev_admin').addEventListener('change', e => syncDeviceChecks(e.target));
document.querySelectorAll('.device-checkbox').forEach(cb =>
    cb.addEventListener('change', e => syncDeviceChecks(e.target)));

/* ---------- 在线录入：仅开放浏览器真能采到的模态 ---------- */
const ONLINE_KIND = {face: 'camera', voiceprint: 'audio', signature: 'draw'};
const ONLINE_FILES = {};
const ONLINE_MEDIA = {};
let ONLINE_SIGNATURE_WIZARD = null;
let ONLINE_DEV = null;   // {video: bool, audio: bool}，null 表示未知（不据此禁用）

async function detectOnlineDevices() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return null;
    try {
        const list = await navigator.mediaDevices.enumerateDevices();
        if (!list.length) return null;
        return {
            video: list.some(d => d.kind === 'videoinput'),
            audio: list.some(d => d.kind === 'audioinput')
        };
    } catch (e) {
        return null;
    }
}

function paintOnlineDevices() {
    if (!ONLINE_DEV) return;
    document.querySelectorAll('.sample-block').forEach(block => {
        const kind = ONLINE_KIND[block.dataset.sample];
        if (kind !== 'camera' && kind !== 'audio') return;
        const has = kind === 'camera' ? ONLINE_DEV.video : ONLINE_DEV.audio;
        if (has) return;
        const btn = block.querySelector('.sample-switch button[data-mode="online"]');
        if (!btn || btn.disabled) return;
        btn.disabled = true;
        btn.textContent = '在线录入 · ' + (kind === 'camera' ? '无摄像头' : '无麦克风');
        btn.title = '未检测到' + (kind === 'camera' ? '摄像头' : '麦克风') + '，请连接设备后重试，或改用导入文件';
        if (block.dataset.mode === 'online') setSampleMode(block, 'file');
    });
}

function onlineCapability(m) {
    const kind = ONLINE_KIND[m];
    if (!kind) {
        return {ok: false, label: '不支持', reason: '该模态需要专用采集硬件，浏览器无法直接录入，请使用导入文件'};
    }
    if (kind === 'draw') {
        // 手写签名只用鼠标/指针事件，不调用摄像头或麦克风，无需 HTTPS 安全上下文
        return {ok: true, kind};
    }
    if (!window.isSecureContext) {
        return {ok: false, label: '需 HTTPS', reason: '在线录入需要 HTTPS 才能调用摄像头或麦克风'};
    }
    const md = navigator.mediaDevices;
    if ((kind === 'camera' || kind === 'audio') && !(md && md.getUserMedia)) {
        return {ok: false, label: '浏览器不支持', reason: '当前浏览器不允许网页调用' + (kind === 'camera' ? '摄像头' : '麦克风')};
    }
    return {ok: true, kind};
}

function sampleTitle(m) {
    return m === 'face' ? '人脸图片' : (SPEC_MAP[m] ? SPEC_MAP[m].label : m) + ' 样本';
}

function deviceLabel(dev, index, kind) {
    const label = dev.label || '';
    if (/facing\s*front|front camera|user facing|前置/i.test(label)) return '前置摄像头';
    if (/facing\s*back|rear camera|environment|后置/i.test(label)) return '后置摄像头';
    if (label) return label;
    return (kind === 'videoinput' ? '摄像头 ' : '麦克风 ') + (index + 1);
}

async function listInputDevices(kind) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return [];
    try {
        const list = await navigator.mediaDevices.enumerateDevices();
        return list.filter(d => d.kind === kind);
    } catch (e) {
        return [];
    }
}

function fillDeviceSelect(select, devices, selectedId, kind, placeholder) {
    if (!select) return;
    if (!devices.length) {
        select.innerHTML = `<option value="">${escHtml(placeholder)}</option>`;
        select.disabled = true;
        return;
    }
    select.innerHTML = (() => {
        const labels = devices.map((d, i) => deviceLabel(d, i, kind));
        const total = {};
        labels.forEach(l => { total[l] = (total[l] || 0) + 1; });
        const used = {};
        return devices.map((d, i) => {
            const id = d.deviceId || '';
            let text = labels[i];
            if (total[text] > 1) {
                used[text] = (used[text] || 0) + 1;
                text += '（' + used[text] + '）';
            }
            return `<option value="${escHtml(id)}" ${id === selectedId ? 'selected' : ''}>${escHtml(text)}</option>`;
        }).join('');
    })();
    select.disabled = devices.length < 2;
}

function setDeviceState(block, text, tone) {
    const el = block.querySelector('.online-device-state');
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('is-ok', tone === 'ok');
    el.classList.toggle('is-error', tone === 'error');
}

function onlinePaneHtml(m, cap) {
    if (!cap.ok) {
        return `<div class="sample-pane d-none" data-pane="online">
            <div class="online-unsupported"><i class="fas fa-ban me-1"></i>${escHtml(cap.reason)}</div>
        </div>`;
    }
    if (cap.kind === 'camera') {
        return `<div class="sample-pane d-none" data-pane="online">
            <div class="online-device">
                <select class="form-select form-select-sm online-cam-select" disabled>
                    <option value="">开启摄像头后可选择设备</option>
                </select>
                <button type="button" class="btn btn-outline-secondary online-cam-refresh" title="重新检测摄像头列表"><i class="fas fa-rotate"></i></button>
                <span class="online-device-state">未检测</span>
            </div>
            <div class="online-cam">
                <video class="online-video" playsinline muted autoplay hidden></video>
                <img class="online-preview" alt="已采集预览" hidden>
                <div class="online-empty"><i class="fas fa-camera"></i><span>开启摄像头后正对镜头，露出完整正脸</span></div>
            </div>
            <div class="online-actions">
                <button type="button" class="btn btn-sm btn-outline-info online-start"><i class="fas fa-video me-1"></i>开启摄像头</button>
                <button type="button" class="btn btn-sm btn-primary online-shot" disabled><i class="fas fa-camera me-1"></i>拍摄</button>
            </div>
            <div class="online-hint">拍摄当前画面生成注册样本；有多个摄像头时可先开启，再在左上角切换前后置或外接摄像头。</div>
        </div>`;
    }
    if (cap.kind === 'audio') {
        return `<div class="sample-pane d-none" data-pane="online">
            <div class="online-device">
                <select class="form-select form-select-sm online-mic-select" disabled>
                    <option value="">检测后可选择麦克风</option>
                </select>
                <button type="button" class="btn btn-outline-secondary online-mic-refresh" title="请求麦克风权限并检测设备"><i class="fas fa-sliders"></i> 检测</button>
                <span class="online-device-state">未检测</span>
            </div>
            <div class="online-rec">
                <button type="button" class="btn btn-sm btn-outline-info online-record"><i class="fas fa-microphone me-1"></i>开始录音</button>
                <span class="online-timer">00:00</span>
                <audio class="online-audio" controls hidden></audio>
            </div>
            <div class="online-hint">朗读「1、2、3、4、5，今天天气很好」，录 3–8 秒，停止后自动生成样本。切换麦克风会先做一次可用性检测。</div>
        </div>`;
    }
    return `<div class="sample-pane d-none" data-pane="online">
        <div class="signature-wizard-host"></div>
    </div>`;
}

function stopStream(rt) {
    if (rt && rt.stream) {
        if (!rt.intentional) rt.intentional = new WeakSet();
        rt.stream.getTracks().forEach(t => {
            rt.intentional.add(t);
            t.stop();
        });
        rt.stream = null;
    }
}

function stopVoice(rt) {
    if (!rt) return;
    if (rt.recording) rt.recording = false;
    if (rt.tick) { clearInterval(rt.tick); rt.tick = null; }
    if (rt.autoStop) { clearTimeout(rt.autoStop); rt.autoStop = null; }
    try { rt.processor && rt.processor.disconnect(); } catch (e) { /* ignore */ }
    try { rt.source && rt.source.disconnect(); } catch (e) { /* ignore */ }
    if (rt.audioCtx) { try { rt.audioCtx.close(); } catch (e) { /* ignore */ } rt.audioCtx = null; }
    stopStream(rt);
}

function stopOnline(m) {
    const rt = ONLINE_MEDIA[m];
    if (!rt) return;
    stopVoice(rt);
    stopStream(rt);
}

function stopAllOnline() {
    Object.keys(ONLINE_MEDIA).forEach(stopOnline);
    document.querySelectorAll('.online-video').forEach(v => {
        v.srcObject = null;
        v.hidden = true;
        const block = v.closest('.sample-block');
        if (!block) return;
        const preview = block.querySelector('.online-preview');
        if (preview && !preview.hidden) return;   // 已拍摄，保留预览
        const empty = block.querySelector('.online-empty');
        if (empty) empty.hidden = false;
        const start = block.querySelector('.online-start');
        if (start) {
            start.disabled = false;
            start.classList.remove('d-none');
            start.innerHTML = '<i class="fas fa-video me-1"></i>开启摄像头';
        }
        const shot = block.querySelector('.online-shot');
        if (shot) {
            shot.disabled = true;
            shot.innerHTML = '<i class="fas fa-camera me-1"></i>拍摄';
        }
    });
}

function resetOnlineUI(m) {
    const block = document.querySelector(`.sample-block[data-sample="${m}"]`);
    if (!block) return;
    const video = block.querySelector('.online-video');
    if (video) { video.srcObject = null; video.hidden = true; }
    const preview = block.querySelector('.online-preview');
    if (preview) { preview.hidden = true; preview.removeAttribute('src'); }
    const empty = block.querySelector('.online-empty');
    if (empty) empty.hidden = false;
    const start = block.querySelector('.online-start');
    if (start) { start.disabled = false; start.classList.remove('d-none'); start.innerHTML = '<i class="fas fa-video me-1"></i>开启摄像头'; }
    const shot = block.querySelector('.online-shot');
    if (shot) { shot.disabled = true; shot.innerHTML = '<i class="fas fa-camera me-1"></i>拍摄'; }
    const timer = block.querySelector('.online-timer');
    if (timer) timer.textContent = '00:00';
    const audio = block.querySelector('.online-audio');
    if (audio) { audio.hidden = true; audio.removeAttribute('src'); }
    const record = block.querySelector('.online-record');
    if (record) { record.classList.remove('is-recording'); record.innerHTML = '<i class="fas fa-microphone me-1"></i>开始录音'; }
    const camSelect = block.querySelector('.online-cam-select');
    if (camSelect) camSelect.disabled = true;
    const micSelect = block.querySelector('.online-mic-select');
    if (micSelect) micSelect.disabled = true;
    const micRefresh = block.querySelector('.online-mic-refresh');
    if (micRefresh) micRefresh.disabled = false;
    const devState = block.querySelector('.online-device-state');
    if (devState) {
        devState.textContent = '未检测';
        devState.classList.remove('is-ok', 'is-error');
    }
    const clearBtn = block.querySelector('.online-clear');
    if (clearBtn) clearBtn.click();
    if (ONLINE_MEDIA[m] && ONLINE_MEDIA[m].url) {
        URL.revokeObjectURL(ONLINE_MEDIA[m].url);
        ONLINE_MEDIA[m].url = null;
    }
}

function setSampleMode(block, mode) {
    block.dataset.mode = mode;
    block.querySelectorAll('.sample-switch button').forEach(b => {
        b.classList.toggle('is-active', b.dataset.mode === mode);
    });
    block.querySelectorAll('.sample-pane').forEach(p => {
        p.classList.toggle('d-none', p.dataset.pane !== mode);
    });
    if (mode === 'file') {
        const m = block.dataset.sample;
        stopOnline(m);
        delete ONLINE_FILES[m];
        resetOnlineUI(m);
    }
}

function mediaErrorText(err) {
    const name = (err && err.name) || '';
    if (name === 'NotAllowedError' || name === 'SecurityError') return '权限被拒绝，请在地址栏允许访问';
    if (name === 'NotFoundError' || name === 'DevicesNotFoundError') return '未找到设备，可能已被拔出';
    if (name === 'NotReadableError' || name === 'TrackStartError') return '设备被其他程序占用或系统拒绝访问';
    if (name === 'OverconstrainedError') return '该设备当前不可用';
    return (err && err.message) || '未知错误';
}

function initFaceCapture(block) {
    const m = 'face';
    const rt = ONLINE_MEDIA[m] || (ONLINE_MEDIA[m] = {});
    const video = block.querySelector('.online-video');
    const preview = block.querySelector('.online-preview');
    const empty = block.querySelector('.online-empty');
    const startBtn = block.querySelector('.online-start');
    const shotBtn = block.querySelector('.online-shot');
    const select = block.querySelector('.online-cam-select');
    const refreshBtn = block.querySelector('.online-cam-refresh');
    if (!video || !preview || !startBtn || !shotBtn) return;

    const refreshList = async (selectedId, quiet) => {
        const devices = await listInputDevices('videoinput');
        rt.devices = devices;
        const current = selectedId || rt.deviceId || '';
        fillDeviceSelect(select, devices, current, 'videoinput', '未检测到摄像头');
        if (!quiet) {
            if (devices.length) setDeviceState(block, '检测到 ' + devices.length + ' 个摄像头');
            else setDeviceState(block, '未检测到摄像头', 'error');
        }
        return devices;
    };

    const openCamera = async (deviceId) => {
        const openToken = (rt.openToken || 0) + 1;
        rt.openToken = openToken;
        startBtn.disabled = true;
        setDeviceState(block, '正在打开摄像头…');
        const videoConstraint = deviceId
            ? {deviceId: {exact: deviceId}, width: {ideal: 1280}, height: {ideal: 720}}
            : {width: {ideal: 1280}, height: {ideal: 720}};
        try {
            const stream = await navigator.mediaDevices.getUserMedia({video: videoConstraint, audio: false});
            const track = stream.getVideoTracks()[0];
            const actualId = (track && track.getSettings && track.getSettings().deviceId) || deviceId || '';
            const oldStream = rt.stream;
            // 个别浏览器/虚拟设备切换时会复用同一个轨道，此时不能停旧流，否则新流也被停掉
            const sameTrack = oldStream && track && oldStream.getTracks().indexOf(track) >= 0;
            if (oldStream && !sameTrack) stopStream(rt);
            rt.stream = stream;
            rt.deviceId = actualId;
            rt.track = track;
            video.srcObject = stream;
            video.hidden = false;
            preview.hidden = true;
            empty.hidden = true;
            delete ONLINE_FILES[m];   // 换设备后旧的拍摄样本作废
            shotBtn.disabled = false;
            shotBtn.innerHTML = '<i class="fas fa-camera me-1"></i>拍摄';
            startBtn.classList.add('d-none');
            startBtn.disabled = false;
            video.play().catch(() => {});
            if (track) {
                track.addEventListener('ended', () => {
                    if (rt.openToken !== openToken) return;   // 旧设备的迟到事件
                    if (rt.intentional && rt.intentional.has(track)) return;   // 主动切换/关闭，不算掉线
                    if (rt.track !== track) return;   // 已被新设备替换
                    rt.stream = null;
                    rt.track = null;
                    rt.deviceId = '';
                    setDeviceState(block, '摄像头已断开，请刷新或重新开启', 'error');
                    startBtn.classList.remove('d-none');
                    shotBtn.disabled = true;
                });
            }
            await refreshList(actualId, true);
            const opt = select && select.options[select.selectedIndex];
            setDeviceState(block, '已连接 · ' + (opt ? opt.text : '默认摄像头'), 'ok');
            return true;
        } catch (err) {
            startBtn.disabled = false;
            if (!rt.stream) {
                empty.hidden = false;
                empty.innerHTML = '<i class="fas fa-triangle-exclamation"></i><span>无法打开摄像头：' + escHtml(mediaErrorText(err)) + '</span>';
            }
            setDeviceState(block, '打开失败：' + mediaErrorText(err), 'error');
            await refreshList(rt.deviceId || '', true);
            return false;
        }
    };

    startBtn.addEventListener('click', () => openCamera(rt.deviceId || (select && select.value) || null));

    if (select) {
        select.addEventListener('change', async () => {
            const id = select.value;
            if (!id) return;
            const prev = rt.deviceId;
            select.disabled = true;
            const ok = await openCamera(id);
            if (!ok && prev) {
                rt.deviceId = prev;
                await refreshList(prev, true);
            }
            select.disabled = false;
        });
    }

    if (refreshBtn) {
        refreshBtn.addEventListener('click', async () => {
            if (rt.stream) {
                const list = await refreshList(rt.deviceId, true);
                if (list.length) setDeviceState(block, '已刷新，检测到 ' + list.length + ' 个摄像头', 'ok');
                else setDeviceState(block, '未检测到摄像头', 'error');
            } else {
                await openCamera(rt.deviceId || (select && select.value) || null);
            }
        });
    }

    shotBtn.addEventListener('click', async () => {
        if (!rt.stream) { await openCamera(rt.deviceId || null); return; }
        if (!preview.hidden) {
            // 已经拍过 → 回到取景，方便再拍一张
            preview.hidden = true;
            video.hidden = false;
            shotBtn.innerHTML = '<i class="fas fa-camera me-1"></i>拍摄';
            return;
        }
        const canvas = document.createElement('canvas');
        canvas.width = video.videoWidth || 1280;
        canvas.height = video.videoHeight || 720;
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        canvas.toBlob(blob => {
            if (!blob) return;
            if (rt.url) URL.revokeObjectURL(rt.url);
            rt.url = URL.createObjectURL(blob);
            ONLINE_FILES[m] = new File([blob], 'face_online.jpg', {type: 'image/jpeg'});
            preview.src = rt.url;
            preview.hidden = false;
            video.hidden = true;
            empty.hidden = true;
            shotBtn.innerHTML = '<i class="fas fa-rotate-right me-1"></i>重新拍摄';
        }, 'image/jpeg', 0.92);
    });
}

function initVoiceCapture(block) {
    const m = 'voiceprint';
    const rt = ONLINE_MEDIA[m] || (ONLINE_MEDIA[m] = {});
    const btn = block.querySelector('.online-record');
    const timer = block.querySelector('.online-timer');
    const audio = block.querySelector('.online-audio');
    const select = block.querySelector('.online-mic-select');
    const refreshBtn = block.querySelector('.online-mic-refresh');
    if (!btn) return;

    const fmt = sec => '0' + Math.floor(sec / 60) + ':' + String(sec % 60).padStart(2, '0');

    const refreshList = async (selectedId, quiet) => {
        const devices = await listInputDevices('audioinput');
        rt.devices = devices;
        const current = selectedId || rt.deviceId || '';
        fillDeviceSelect(select, devices, current, 'audioinput', '未检测到麦克风');
        if (!rt.recording && !quiet) {
            if (devices.length) setDeviceState(block, '检测到 ' + devices.length + ' 个麦克风');
            else setDeviceState(block, '未检测到麦克风', 'error');
        }
        return devices;
    };

    const probe = async (deviceId) => {
        if (rt.recording) return false;
        setDeviceState(block, '正在检测麦克风…');
        if (refreshBtn) refreshBtn.disabled = true;
        if (select) select.disabled = true;
        try {
            const constraints = deviceId ? {audio: {deviceId: {exact: deviceId}}} : {audio: true};
            const stream = await navigator.mediaDevices.getUserMedia(constraints);
            const track = stream.getAudioTracks()[0];
            const actualId = (track && track.getSettings && track.getSettings().deviceId) || deviceId || '';
            stream.getTracks().forEach(t => t.stop());
            rt.deviceId = actualId;
            await refreshList(actualId, true);
            const opt = select && select.options[select.selectedIndex];
            setDeviceState(block, '可用 · ' + (opt ? opt.text : '默认麦克风'), 'ok');
            return true;
        } catch (err) {
            setDeviceState(block, '不可用：' + mediaErrorText(err), 'error');
            await refreshList(rt.deviceId || '', true);
            return false;
        } finally {
            if (refreshBtn) refreshBtn.disabled = false;
            if (select) select.disabled = !rt.devices || rt.devices.length < 2;
        }
    };

    const finish = () => {
        if (!rt.recording) return;
        rt.recording = false;
        if (rt.tick) { clearInterval(rt.tick); rt.tick = null; }
        if (rt.autoStop) { clearTimeout(rt.autoStop); rt.autoStop = null; }
        stopVoice(rt);
        btn.classList.remove('is-recording');
        btn.innerHTML = '<i class="fas fa-microphone me-1"></i>重新录音';
        if (refreshBtn) refreshBtn.disabled = false;
        if (select) select.disabled = !rt.devices || rt.devices.length < 2;
        const total = (rt.chunks || []).reduce((n, c) => n + c.length, 0);
        if (total < (rt.sampleRate || 44100) * 0.8) {
            timer.textContent = '录音太短';
            setDeviceState(block, '录音太短，请至少录 1 秒', 'error');
            return;
        }
        const merged = new Float32Array(total);
        let offset = 0;
        (rt.chunks || []).forEach(c => { merged.set(c, offset); offset += c.length; });
        const wav = encodeWav(merged, rt.sampleRate || 44100);
        const blob = new Blob([wav], {type: 'audio/wav'});
        ONLINE_FILES[m] = new File([blob], 'voiceprint_online.wav', {type: 'audio/wav'});
        if (rt.url) URL.revokeObjectURL(rt.url);
        rt.url = URL.createObjectURL(blob);
        audio.src = rt.url;
        audio.hidden = false;
        timer.textContent = fmt(Math.round(total / (rt.sampleRate || 44100)));
        const opt = select && select.options[select.selectedIndex];
        setDeviceState(block, '录音完成 · ' + (opt ? opt.text : '默认麦克风'), 'ok');
    };

    btn.addEventListener('click', async () => {
        if (rt.recording) { finish(); return; }
        try {
            const constraints = rt.deviceId ? {audio: {deviceId: {exact: rt.deviceId}}} : {audio: true};
            rt.stream = await navigator.mediaDevices.getUserMedia(constraints);
            const track = rt.stream.getAudioTracks()[0];
            const actualId = (track && track.getSettings && track.getSettings().deviceId) || rt.deviceId || '';
            rt.deviceId = actualId;
            await refreshList(actualId, true);
            if (select) select.disabled = true;
            if (refreshBtn) refreshBtn.disabled = true;
            rt.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
            if (rt.audioCtx.state === 'suspended') await rt.audioCtx.resume();
            rt.sampleRate = rt.audioCtx.sampleRate;
            rt.chunks = [];
            rt.source = rt.audioCtx.createMediaStreamSource(rt.stream);
            rt.processor = rt.audioCtx.createScriptProcessor(4096, 1, 1);
            rt.processor.onaudioprocess = e => {
                if (rt.recording) rt.chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
            };
            rt.source.connect(rt.processor);
            rt.processor.connect(rt.audioCtx.destination);
            rt.recording = true;
            btn.classList.add('is-recording');
            btn.innerHTML = '<i class="fas fa-stop me-1"></i>停止并生成样本';
            audio.hidden = true;
            const started = Date.now();
            timer.textContent = '00:00';
            setDeviceState(block, '录音中…', 'ok');
            rt.tick = setInterval(() => {
                timer.textContent = fmt(Math.min(8, Math.floor((Date.now() - started) / 1000)));
            }, 200);
            rt.autoStop = setTimeout(finish, 8000);
        } catch (err) {
            timer.textContent = '无法访问麦克风';
            setDeviceState(block, '无法录音：' + mediaErrorText(err), 'error');
            if (refreshBtn) refreshBtn.disabled = false;
            if (select) select.disabled = !rt.devices || rt.devices.length < 2;
        }
    });

    if (select) {
        select.addEventListener('change', async () => {
            const id = select.value;
            if (!id) return;
            const prev = rt.deviceId;
            const ok = await probe(id);
            if (!ok && prev) {
                rt.deviceId = prev;
                await refreshList(prev, true);
            }
        });
    }

    if (refreshBtn) {
        refreshBtn.addEventListener('click', () => probe(select && select.value ? select.value : rt.deviceId || null));
    }
}

function encodeWav(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const writeString = (offset, text) => {
        for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
    };
    writeString(0, 'RIFF');
    view.setUint32(4, 36 + samples.length * 2, true);
    writeString(8, 'WAVE');
    writeString(12, 'fmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeString(36, 'data');
    view.setUint32(40, samples.length * 2, true);
    let offset = 44;
    for (let i = 0; i < samples.length; i++, offset += 2) {
        const s = Math.max(-1, Math.min(1, samples[i]));
        view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    return new Uint8Array(buffer);
}

function destroySignatureWizard() {
    if (ONLINE_SIGNATURE_WIZARD) {
        try { ONLINE_SIGNATURE_WIZARD.destroy(); } catch (e) { /* ignore */ }
        ONLINE_SIGNATURE_WIZARD = null;
    }
}

function initSignatureCapture(block) {
    destroySignatureWizard();
    const host = block.querySelector('.signature-wizard-host');
    if (!host || !window.CaosSignatureWizard) return;
    ONLINE_SIGNATURE_WIZARD = new window.CaosSignatureWizard(host, {
        default_policy: 'smart'
    });
}

function initSampleBlock(block) {
    const m = block.dataset.sample;
    block.querySelectorAll('.sample-switch button').forEach(btn => {
        btn.addEventListener('click', () => {
            if (btn.disabled) return;
            setSampleMode(block, btn.dataset.mode);
        });
    });
    if (m === 'face') initFaceCapture(block);
    else if (m === 'voiceprint') initVoiceCapture(block);
    else if (m === 'signature') initSignatureCapture(block);
}

document.getElementById('enrollModal').addEventListener('hidden.bs.modal', () => {
    stopAllOnline();
    destroySignatureWizard();
});
document.getElementById('enrollModal').addEventListener('shown.bs.modal', () => {
    detectOnlineDevices().then(dev => { ONLINE_DEV = dev; paintOnlineDevices(); });
});

function renderSampleFields() {
    stopAllOnline();
    destroySignatureWizard();
    const box = document.getElementById('sampleFields');
    const checked = [...document.querySelectorAll('.modality-check:checked')].map(c => c.value);
    if (!checked.length) {
        box.innerHTML = '';
        syncAdminKeyAvailability();
        return;
    }
    box.innerHTML = `<div class="sample-tip"><i class="fas fa-circle-info me-1"></i>
            可以导入现成文件，也可以直接在浏览器里在线录入；灰掉的「在线录入」表示当前设备或浏览器不支持。</div>` +
        checked.map(m => {
            const cap = onlineCapability(m);
            return `<div class="border rounded p-2 sample-block" data-sample="${m}" data-mode="file">
                <div class="sample-head">
                    <span class="fw-semibold">${sampleTitle(m)} <span class="text-danger">*</span></span>
                    <div class="sample-switch" role="group" aria-label="${escHtml(sampleTitle(m))}注册方式">
                        <button type="button" class="is-active" data-mode="file">导入文件</button>
                        <button type="button" data-mode="online" ${cap.ok ? '' : 'disabled'}
                                title="${escHtml(cap.reason || '')}">在线录入${cap.ok ? '' : ' · ' + cap.label}</button>
                    </div>
                </div>
                <div class="sample-pane" data-pane="file">
                    <input class="form-control form-control-sm sample-input" type="file"
                           data-modality="${m}" accept="${SAMPLE_ACCEPT[m] || 'image/*'}">
                    <div class="online-hint">${SAMPLE_HINT[m] || '样本文件'}</div>
                </div>
                ${onlinePaneHtml(m, cap)}
            </div>`;
        }).join('');
    box.querySelectorAll('.sample-block').forEach(initSampleBlock);
    detectOnlineDevices().then(dev => { ONLINE_DEV = dev; paintOnlineDevices(); });
    syncAdminKeyAvailability();
}

function selectedGroups() {
    return [...document.querySelectorAll('.group-check:checked')].map(cb => cb.value);
}

const TEMPLATE_SELECTION = {};
const TEMPLATE_DRAFT = {};

function fieldControl(templateKey, field) {
    const key = field.name;
    const id = `info_${templateKey}_${key}`;
    const plainLabel = field.label || key;
    const label = `${plainLabel}${field.required ? ' <span class="text-danger">*</span>' : ''}`;
    const required = field.required ? 'required' : '';
    const placeholder = escHtml(field.placeholder || field.label || key);
    const help = field.help ? `<div class="form-text">${escHtml(field.help)}</div>` : '';
    let control = '';
    if (field.type === 'enum') {
        control = `<select class="form-select form-select-sm info-field" id="${id}" data-info-key="${key}" ${required}>
            <option value="">请选择</option>
            ${(field.options || []).map(opt => `<option value="${escHtml(opt)}">${escHtml(opt)}</option>`).join('')}
        </select>`;
    } else if (field.type === 'multiselect') {
        const opts = field.options || [];
        // 自定义多选：一行可勾的胶囊，点一下就是一个值，不用按住 Ctrl 去点原生列表框
        control = `<div class="info-ms info-field" id="${id}" data-info-key="${key}" data-multi="1"
            data-required="${field.required ? '1' : '0'}" role="group" aria-label="${escHtml(plainLabel)}">
            ${opts.length ? opts.map((opt, i) => `
                <label class="info-ms-item">
                    <input class="form-check-input" type="checkbox" value="${escHtml(opt)}" id="${id}_${i}">
                    <span>${escHtml(opt)}</span>
                </label>`).join('') : '<span class="text-muted small">暂无可选项，请先在业务模板里维护选项</span>'}
        </div>`;
    } else if (field.type === 'textarea') {
        control = `<textarea class="form-control form-control-sm info-field" id="${id}"
            data-info-key="${key}" rows="2" placeholder="${placeholder}" ${required}></textarea>`;
    } else if (field.type === 'checkbox') {
        control = `<div class="form-check mt-2"><input class="form-check-input info-field" type="checkbox"
            id="${id}" data-info-key="${key}"><label class="form-check-label small" for="${id}">是</label></div>`;
    } else {
        const typeMap = {date: 'date', datetime: 'datetime-local', number: 'number',
                         tel: 'tel', email: 'email', url: 'url'};
        const type = typeMap[field.type] || 'text';
        const extra = field.type === 'id_card' ? ' maxlength="18" inputmode="text"' : '';
        control = `<input class="form-control form-control-sm info-field" id="${id}"
            data-info-key="${key}" type="${type}" placeholder="${placeholder}" ${required}${extra}>`;
    }
    return `<div class="col-md-6"><label class="form-label small mb-1" for="${id}">${label}</label>${control}${help}</div>`;
}

function readTemplateValues(block) {
    const values = {};
    block.querySelectorAll('.info-field').forEach(input => {
        if (input.dataset.multi) {
            const picked = [...input.querySelectorAll('input[type="checkbox"]:checked')].map(cb => cb.value);
            if (picked.length) values[input.dataset.infoKey] = picked;
        } else if (input.multiple) {
            const picked = [...input.selectedOptions].map(o => o.value).filter(Boolean);
            if (picked.length) values[input.dataset.infoKey] = picked;
        } else if (input.type === 'checkbox') {
            if (input.checked) values[input.dataset.infoKey] = true;
        } else if (input.value.trim()) {
            values[input.dataset.infoKey] = input.value.trim();
        }
    });
    return values;
}

function collectTemplateDrafts() {
    document.querySelectorAll('.info-template-block').forEach(block => {
        TEMPLATE_DRAFT[block.dataset.templateKey] = readTemplateValues(block);
    });
}

function missingRequiredInfo() {
    for (const input of document.querySelectorAll('.info-template-block .info-field[required], .info-template-block .info-field[data-required="1"]')) {
        const empty = input.dataset.multi
            ? !input.querySelector('input[type="checkbox"]:checked')
            : (input.multiple ? input.selectedOptions.length === 0
                : (input.type === 'checkbox' ? !input.checked : !input.value.trim()));
        if (empty) {
            const label = input.closest('.col-md-6')?.querySelector(':scope > label')?.textContent
                || input.closest('div')?.querySelector('label')?.textContent || '信息模板';
            return label.replace('*', '').trim();
        }
    }
    return '';
}

function paintMulti(input) {
    input.querySelectorAll('.info-ms-item input[type="checkbox"]').forEach(cb => {
        cb.closest('.info-ms-item').classList.toggle('is-checked', cb.checked);
    });
}

function applyTemplateDraft(block) {
    const draft = TEMPLATE_DRAFT[block.dataset.templateKey] || {};
    block.querySelectorAll('.info-field').forEach(input => {
        const value = draft[input.dataset.infoKey];
        if (input.dataset.multi) {
            input.querySelectorAll('input[type="checkbox"]').forEach(cb => {
                cb.checked = Array.isArray(value) && value.includes(cb.value);
            });
            paintMulti(input);
        } else if (input.multiple) {
            [...input.options].forEach(o => { o.selected = Array.isArray(value) && value.includes(o.value); });
        } else if (input.type === 'checkbox') {
            input.checked = value === true;
        } else if (value !== undefined && value !== null) {
            input.value = value;
        }
    });
}

function renderTemplateFields(container, templateKey, fields) {
    container.innerHTML = (fields || []).filter(f => f.name !== 'name')
        .map(f => fieldControl(templateKey, f)).join('');
}

function renderInfoTemplate() {
    const groups = selectedGroups();
    const panel = document.getElementById('infoTemplatePanel');
    const box = document.getElementById('infoTemplateFields');
    if (!groups.length) { panel.classList.add('d-none'); box.innerHTML = ''; return; }
    const blockHtml = groups.map(group => {
        const candidates = BUSINESS_TEMPLATES.filter(t => t.group === group);
        if (!candidates.length) return '';
        let selected = TEMPLATE_SELECTION[group];
        if (!candidates.some(t => t.key === selected)) {
            selected = (candidates.find(t => t.builtin) || candidates[0]).key;
            TEMPLATE_SELECTION[group] = selected;
        }
        const tpl = candidates.find(t => t.key === selected) || candidates[0];
        const groupLabel = tpl.group_label || (group === 'attendance' ? '考勤' : '门禁');
        const selector = candidates.length > 1 ? `
            <select class="form-select form-select-sm info-template-select" data-group="${escHtml(group)}" style="max-width:220px">
                ${candidates.map(t => `<option value="${escHtml(t.key)}" ${t.key === selected ? 'selected' : ''}>${escHtml(t.label)}${t.builtin ? '（默认）' : ''}</option>`).join('')}
            </select>` : '';
        return `<div class="col-12 info-template-block border rounded p-2"
                     data-group="${escHtml(group)}" data-template-key="${escHtml(tpl.key)}">
            <div class="d-flex justify-content-between align-items-center mb-2 flex-wrap gap-2">
                <div>
                    <span class="fw-semibold">${escHtml(tpl.label)}</span>
                    <span class="badge text-bg-light border ms-1">${escHtml(groupLabel)}</span>
                    ${tpl.builtin ? '<span class="badge text-bg-secondary ms-1">默认模板</span>' : '<span class="badge text-bg-info ms-1">自定义模板</span>'}
                </div>
                ${selector}
            </div>
            <div class="row g-2 info-template-fields"></div>
        </div>`;
    }).filter(Boolean);
    if (!blockHtml.length) {
        panel.classList.add('d-none');
        box.innerHTML = '';
        return;
    }
    panel.classList.remove('d-none');
    box.innerHTML = blockHtml.join('');
    box.querySelectorAll('.info-template-block').forEach(block => {
        const tpl = BUSINESS_TEMPLATES.find(t => t.key === block.dataset.templateKey);
        renderTemplateFields(block.querySelector('.info-template-fields'),
                             block.dataset.templateKey, tpl ? tpl.fields : []);
        applyTemplateDraft(block);
    });
    box.querySelectorAll('.info-template-select').forEach(sel => {
        sel.addEventListener('change', () => {
            collectTemplateDrafts();
            TEMPLATE_SELECTION[sel.dataset.group] = sel.value;
            renderInfoTemplate();
        });
    });
}
document.querySelectorAll('.group-check').forEach(cb => cb.addEventListener('change', () => {
    collectTemplateDrafts();
    renderInfoTemplate();
}));

// 多选胶囊：勾选后立刻高亮（不支持 :has 的浏览器也有兜底）
document.getElementById('infoTemplateFields').addEventListener('change', ev => {
    const cb = ev.target.closest('.info-ms-item input[type="checkbox"]');
    if (cb) cb.closest('.info-ms-item').classList.toggle('is-checked', cb.checked);
});

function syncAdminUI() {
    const adminBox = document.getElementById('enrollAdmin');
    const black = document.getElementById('enrollListType').value === 'black';
    if (black) adminBox.checked = false;
    // 黑名单不能设管理员；非内置管理员也不能设。直接禁用，避免“看似勾上”
    adminBox.disabled = black || !IS_SUPER;
    const isAdmin = adminBox.checked;
    document.getElementById('adminKeyPanel').classList.toggle('d-none', !isAdmin);
    syncAdminKeyAvailability();
}

function syncAdminKeyAvailability() {
    if (!document.getElementById('enrollAdmin').checked) return;
    const enrolled = new Set([...document.querySelectorAll('.modality-check:checked')].map(c => c.value));
    const keyBoxes = [...document.querySelectorAll('.admin-key-check')];
    keyBoxes.forEach(cb => {
        // 不在本次勾选里的钥匙仍可能是此前已注册的，保留可选项，只提示
        cb.title = enrolled.has(cb.value) ? '' : '本次未勾选该模态；只有此前已注册该模态时才可作钥匙';
    });
    const checkedKeys = keyBoxes.filter(cb => cb.checked).map(cb => cb.value);
    if (!checkedKeys.length || checkedKeys.every(k => !enrolled.has(k))) {
        const preferred = ['face', 'signature'].find(k => enrolled.has(k));
        if (preferred) keyBoxes.forEach(cb => { cb.checked = cb.value === preferred; });
    }
}
document.getElementById('enrollAdmin').addEventListener('change', syncAdminUI);
document.getElementById('enrollListType').addEventListener('change', () => {
    syncAdminUI();
});
syncAdminUI();

document.querySelectorAll('.modality-check').forEach(cb => cb.addEventListener('change', () => {
    cb.closest('.modality-card').classList.toggle('border-primary', cb.checked);
    renderSampleFields();
}));

document.querySelectorAll('.feature-detail').forEach(btn => btn.addEventListener('click', () => {
    const row = SUBJECTS.find(s => s.subject === btn.dataset.subject);
    const body = document.getElementById('featureDetailBody');
    if (!row) { body.innerHTML = '<div class="text-muted">没有找到该主体</div>'; return; }
    const modalities = (row.modalities || []).map(m => {
        const deviceText = (m.devices && m.devices.length ? m.devices : [m.device_id || '—']).join('、');
        return `<tr><td>${escHtml(SPEC_MAP[m.modality]?.label || m.modality)}</td><td>${escHtml(deviceText)}</td>
         <td>${m.quality == null ? '—' : Number(m.quality).toFixed(3)}</td></tr>`;
    }).join('');
    const roleText = row.is_super ? '内置管理员（唯一）' : (row.is_admin ? '云端管理员' : '普通人员');
    const keys = row.is_admin ? (row.admin_modalities || []).map(k => ADMIN_KEY_LABELS[k] || k).join('、') : '—';
    const sections = row.info_sections || [];
    const infoHtml = sections.length ? sections.map(sec => {
        const badgeClass = sec.status === '已填写' ? 'text-bg-success' : 'text-bg-warning';
        let rows = '';
        for (let i = 0; i < sec.fields.length; i += 2) {
            const a = sec.fields[i];
            const b = sec.fields[i + 1];
            rows += `<tr><th class="text-secondary fw-normal" style="width:18%">${escHtml(a.label)}</th>
                <td style="width:32%">${a.value ? escHtml(a.value) : '—'}</td>
                <th class="text-secondary fw-normal" style="width:18%">${b ? escHtml(b.label) : ''}</th>
                <td style="width:32%">${b ? (b.value ? escHtml(b.value) : '—') : ''}</td></tr>`;
        }
        return `<div class="mb-3">
            <div class="d-flex align-items-center gap-2 mb-1">
                <span class="fw-semibold">${escHtml(sec.label)}</span>
                <span class="badge ${badgeClass}">${escHtml(sec.status)}</span>
                ${sec.group_label ? `<span class="badge text-bg-light border">${escHtml(sec.group_label)}</span>` : ''}
            </div>
            <table class="table table-sm table-bordered mb-0"><tbody>${rows}</tbody></table>
        </div>`;
    }).join('') : '<span class="text-muted">—</span>';
    body.innerHTML = `<table class="table table-bordered mb-0">
        <tr><th style="width:30%">姓名</th><td>${escHtml(row.subject)}</td></tr>
        <tr><th>所属设备</th><td>${escHtml((row.devices || []).join('、') || '—')}</td></tr>
        <tr><th>分组</th><td>${escHtml(row.groups === 'all' ? '全部' : (row.groups || '—'))}</td></tr>
        <tr><th>名单类型</th><td>${row.list_type === 'black' ? '黑名单' : '白名单'}</td></tr>
        <tr><th>角色</th><td>${roleText}</td></tr>
        <tr><th>后台登录钥匙</th><td>${escHtml(keys)}</td></tr>
    </table>
    <h6 class="mt-3">业务信息模板</h6>
    ${infoHtml}
    <h6 class="mt-3">已注册特征</h6>
    <table class="table table-sm table-bordered mb-0"><thead><tr><th>模态</th><th>设备</th><th>质量</th></tr></thead>
    <tbody>${modalities || '<tr><td colspan="3" class="text-muted">无</td></tr>'}</tbody></table>`;
    new bootstrap.Modal(document.getElementById('featureDetailModal')).show();
}));

async function postEnroll(form) {
    return fetch('/api/features/enroll', {method: 'POST', body: form});
}

document.getElementById('enrollSubmit').addEventListener('click', async () => {
    const name = document.getElementById('enrollName').value.trim();
    const checked = [...document.querySelectorAll('.modality-check:checked')].map(c => c.value);
    const devices = [...document.querySelectorAll('.device-admin-check:checked, .device-checkbox:checked')]
        .map(cb => cb.value);
    const groups = selectedGroups();
    const adminChecked = document.getElementById('enrollAdmin').checked;
    const adminKeys = [...document.querySelectorAll('.admin-key-check:checked')].map(cb => cb.value);
    const infoTemplate = {};
    collectTemplateDrafts();
    document.querySelectorAll('.info-template-block').forEach(block => {
        const key = block.dataset.templateKey;
        const values = {enabled: true, ...(TEMPLATE_DRAFT[key] || readTemplateValues(block))};
        infoTemplate[key] = values;
    });
    const box = document.getElementById('enrollResult');
    const show = (cls, text) => { box.className = 'alert mt-3 mb-0 ' + cls; box.textContent = text; };
    if (!name) return show('alert-warning', '请填写姓名');
    if (!checked.length) return show('alert-warning', '至少选择一个特征');
    if (adminChecked && !adminKeys.length) return show('alert-warning', '管理员至少选择一种登录钥匙');
    if (adminChecked && document.getElementById('enrollListType').value === 'black') {
        return show('alert-warning', '黑名单人员不能设为管理员');
    }
    const missingInfo = missingRequiredInfo();
    if (missingInfo) return show('alert-warning', `请填写必填项：${missingInfo}`);
    const form = new FormData();
    form.append('name', name);
    form.append('device_ids', JSON.stringify(devices.length ? devices : ['admin']));
    form.append('groups', JSON.stringify(groups));
    form.append('list_type', document.getElementById('enrollListType').value);
    form.append('is_admin', adminChecked ? '1' : '0');
    form.append('admin_modalities', JSON.stringify(adminKeys));
    form.append('info_template', JSON.stringify(infoTemplate));
    form.append('modalities', JSON.stringify(checked));
    for (const m of checked) {
        const block = document.querySelector(`.sample-block[data-sample="${m}"]`);
        const mode = block && block.dataset.mode === 'online' ? 'online' : 'file';
        if (m === 'signature' && mode === 'online') {
            if (!ONLINE_SIGNATURE_WIZARD) {
                return show('alert-warning', '请先切换到「在线录入」加载米字签名校准框');
            }
            const check = ONLINE_SIGNATURE_WIZARD.canSubmit();
            if (!check.ok) return show('alert-warning', check.message);
            const bundleText = JSON.stringify(ONLINE_SIGNATURE_WIZARD.build_bundle());
            form.append('signature_bundle', bundleText);
            form.append('file_signature', new File([bundleText], 'signature_bundle.json', {type: 'application/json'}),
                        'signature_bundle.json');
            continue;
        }
        if (mode === 'online') {
            const file = ONLINE_FILES[m];
            if (!file) {
                return show('alert-warning', `请先完成「${sampleTitle(m)}」的在线采集`);
            }
            form.append(`file_${m}`, file, file.name);
            continue;
        }
        const input = document.querySelector(`.sample-input[data-modality="${m}"]`);
        if (!input || !input.files.length) {
            return show('alert-warning', `请为「${sampleTitle(m)}」选择样本文件，或切换到在线录入`);
        }
        form.append(`file_${m}`, input.files[0]);
    }
    const btn = document.getElementById('enrollSubmit');
    btn.disabled = true;
    show('alert-info', '正在校验并注册…');
    try {
        let resp = await postEnroll(form);
        let data = await resp.json();
        if (resp.status === 409 && data.code === 'exists') {
            const msg = data.message || '所选模态中已有同名模态记录，覆盖后仅更新这些模态。确定继续吗？';
            show('alert-warning', msg);
            if (!confirm(msg)) {
                show('alert-secondary', '已取消覆盖，原有特征保持不变。');
                return;
            }
            form.set('overwrite', '1');
            show('alert-info', '正在覆盖同名模态并注册…');
            resp = await postEnroll(form);
            data = await resp.json();
        }
        if (data.saved && data.saved.length) {
            const okNames = [...new Set(data.saved.map(s => SPEC_MAP[s.modality]?.label || s.modality))].join('、');
            const failText = (data.failed || []).map(f =>
                `${SPEC_MAP[f.modality]?.label || f.modality}${f.device_id ? '(' + f.device_id + ')' : ''}：${f.reason}`).join('；');
            show(data.failed && data.failed.length ? 'alert-warning' : 'alert-success',
                 `已保存：${okNames}` + (failText ? `。未通过：${failText}` : '。'));
            setTimeout(() => location.reload(), 1800);
        } else {
            show('alert-danger', data.message || ('没有特征通过校验：' + (data.failed || []).map(f => f.reason).join('；')));
        }
    } catch (e) {
        show('alert-danger', '提交失败：' + e.message);
    } finally {
        btn.disabled = false;
    }
});

document.querySelectorAll('.feature-del').forEach(a => a.addEventListener('click', async ev => {
    ev.preventDefault();
    const chip = a.closest('.feature-chip');
    const label = SPEC_MAP[chip.dataset.modality]?.label || chip.dataset.modality;
    if (!confirm(`删除 ${chip.dataset.subject} 的「${label}」？\n该模态在所有设备上的记录都会删除。`)) return;
    const resp = await fetch('/api/features/delete', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({subject: chip.dataset.subject, modality: chip.dataset.modality})
    });
    const data = await resp.json();
    if (data.ok) location.reload(); else alert(data.message || '删除失败');
}));

document.querySelectorAll('.delete-subject').forEach(btn => btn.addEventListener('click', async () => {
    const subject = btn.dataset.subject;
    if (!confirm(`删除 ${subject} 的全部特征（含人脸和管理员角色）？`)) return;
    const resp = await fetch('/api/features/delete', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({subject})
    });
    const data = await resp.json();
    if (data.ok) location.reload(); else alert(data.message || '删除失败');
}));

document.getElementById('importZipBtn').addEventListener('click', () => {
    document.getElementById('importZipInput').click();
});
document.getElementById('importZipInput').addEventListener('change', async ev => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    const box = document.getElementById('importStatus');
    box.className = 'alert alert-info mb-3';
    box.textContent = '正在导入 ' + file.name + '…';
    const form = new FormData();
    form.append('file', file);
    try {
        const resp = await fetch('/api/features/import', {method: 'POST', body: form});
        const data = await resp.json();
        const failed = (data.failed || []).map(f => `${f.name || ''}/${f.modality || ''}：${f.reason}`);
        const ignored = (data.ignored || []).map(f => `${f.name || ''}：${f.reason}`);
        const success = data.success_names || [];
        box.className = 'alert ' + (data.ok ? (failed.length ? 'alert-warning' : 'alert-success') : 'alert-danger') + ' mb-3';
        box.innerHTML = `<div class="fw-semibold mb-1">${escHtml(data.message || '导入完成')}</div>
            ${success.length ? `<div class="small mb-1">成功名单：${success.map(n => `<span class="badge text-bg-success me-1">${escHtml(n)}</span>`).join('')}</div>` : ''}
            ${failed.length ? `<details class="small"><summary class="text-danger">失败 ${failed.length} 条</summary><ul class="mb-0 mt-1">${failed.map(x => `<li>${escHtml(x)}</li>`).join('')}</ul></details>` : ''}
            ${ignored.length ? `<details class="small mt-1"><summary class="text-secondary">忽略 ${ignored.length} 个内容</summary><ul class="mb-0 mt-1">${ignored.map(x => `<li>${escHtml(x)}</li>`).join('')}</ul></details>` : ''}`;
        if (data.ok) setTimeout(() => location.reload(), 3000);
    } catch (e) {
        box.className = 'alert alert-danger mb-3';
        box.textContent = '导入失败：' + e.message;
    } finally {
        ev.target.value = '';
    }
});

document.getElementById('importLogsBtn').addEventListener('click', async () => {
    const body = document.getElementById('importLogsBody');
    body.innerHTML = '<div class="text-muted">正在读取…</div>';
    bootstrap.Modal.getOrCreateInstance(document.getElementById('importLogsModal')).show();
    try {
        const resp = await fetch('/api/features/import_logs');
        const data = await resp.json();
        const logs = data.logs || [];
        if (!logs.length) {
            body.innerHTML = '<div class="text-muted">还没有导入记录。</div>';
            return;
        }
        body.innerHTML = logs.map(log => {
            const failed = log.failed || [];
            const ignored = log.ignored || [];
            return `<div class="border rounded p-3 mb-3">
                <div class="d-flex justify-content-between flex-wrap gap-2 mb-2">
                    <div><span class="fw-semibold">${escHtml(log.filename || '压缩包')}</span>
                        <span class="text-secondary small ms-2">${escHtml(log.time || '')} · ${escHtml(log.operator || '')}</span></div>
                    <div>
                        <span class="badge text-bg-success">成功 ${log.success_count || 0} 人</span>
                        <span class="badge text-bg-primary ms-1">${log.saved_count || 0} 项特征</span>
                        <span class="badge text-bg-warning ms-1">失败 ${failed.length}</span>
                        <span class="badge text-bg-secondary ms-1">忽略 ${ignored.length}</span>
                    </div>
                </div>
                <div class="small mb-1">成功名单：${(log.success_names || []).map(n => `<span class="badge text-bg-light border me-1">${escHtml(n)}</span>`).join('') || '—'}</div>
                ${failed.length ? `<details class="small"><summary class="text-danger">失败原因</summary><ul class="mb-0 mt-1">${failed.map(f => `<li>${escHtml(f.name || '')}/${escHtml(f.modality || '')}：${escHtml(f.reason || '')}</li>`).join('')}</ul></details>` : ''}
                ${ignored.length ? `<details class="small mt-1"><summary class="text-secondary">被忽略内容</summary><ul class="mb-0 mt-1">${ignored.map(f => `<li>${escHtml(f.name || '')}：${escHtml(f.reason || '')}</li>`).join('')}</ul></details>` : ''}
            </div>`;
        }).join('');
    } catch (e) {
        body.innerHTML = `<div class="text-danger">读取失败：${escHtml(e.message)}</div>`;
    }
});

/* ---------------- 签名风格校对弹窗（移植自旧 biometrics 页，统一入口在特征管理） ---------------- */
(function () {
    const modalEl = document.getElementById('sigStyleModal');
    if (!modalEl) return;
    let stylePad = null;
    let styleSeq = 0;
    const CHANNEL_LABELS = {mouse: '鼠标', touchpad: '触控板', touch: '触摸屏', pen: '触控笔/手写笔', default: '通用静态'};

    function scoreBar(label, val) {
        if (val == null) return '';
        const pct = Math.max(0, Math.min(100, Math.round(Number(val) * 100)));
        return '<div class="caos-sig-score-bar"><div>' + escHtml(label) + ' <strong>' + pct + '%</strong></div>' +
            '<div class="bar-track"><div class="bar-fill" style="width:' + pct + '%"></div></div></div>';
    }

    async function loadSubjects() {
        const sel = document.getElementById('fsStyleSubject');
        const prev = sel.value;
        let names = [];
        try {
            const res = await fetch('/api/biometrics/subjects', {credentials: 'same-origin'});
            const body = await res.json();
            const rows = (body && body.data) || [];
            rows.forEach(s => {
                if ((s.modalities || []).indexOf('signature') !== -1 && names.indexOf(s.subject) === -1) {
                    names.push(s.subject);
                }
            });
        } catch (e) { /* 回退使用页面内已加载主体 */ }
        if (!names.length && Array.isArray(SUBJECTS)) {
            SUBJECTS.forEach(s => {
                const keys = s.modality_keys || [];
                if (keys.indexOf('signature') !== -1 && names.indexOf(s.subject) === -1) names.push(s.subject);
            });
        }
        sel.innerHTML = names.length
            ? names.map(n => '<option value="' + escHtml(n) + '">' + escHtml(n) + '</option>').join('')
            : '<option value="">（尚无签名模板，请先录入签名基准）</option>';
        if (prev && names.indexOf(prev) !== -1) sel.value = prev;
    }

    async function runStyleCheck() {
        const subject = document.getElementById('fsStyleSubject').value;
        const box = document.getElementById('fsStyleResult');
        if (!subject) {
            box.innerHTML = '<div class="alert alert-warning mb-0">请先选择已录入签名的主体。</div>';
            return;
        }
        if (!stylePad) return;
        const chk = stylePad.local_check();
        if (!chk.ok) {
            box.innerHTML = '<div class="alert alert-warning mb-0">' + escHtml(chk.message) + '</div>';
            return;
        }
        const seq = ++styleSeq;
        const payload = stylePad.get_payload();
        box.innerHTML = '<div class="text-muted">正在比对签名风格与重建参考叠影…</div>';
        try {
            const res = await fetch('/api/biometrics/signature/style-check', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({subject: subject, sample: payload})
            });
            const data = await res.json().catch(() => ({}));
            if (seq !== styleSeq || subject !== document.getElementById('fsStyleSubject').value) return;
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
                '<div class="small text-muted">匹配基准通道：' + escHtml(CHANNEL_LABELS[comp.matched_channel] || '通用') +
                    (comp.cross_channel ? '（跨输入方式比对）' : '（同通道基准）') + '</div>' +
                '<div class="caos-sig-score-bars">' +
                    scoreBar('字形静态', comp.static_score) +
                    scoreBar('笔序轨迹', comp.traj_score) +
                    scoreBar('书写节奏', comp.rhythm_score) +
                    (comp.pressure_score != null ? scoreBar('压感节奏', comp.pressure_score) : '') +
                '</div>' +
                (qIssues.length ? '<div class="alert alert-warning py-1 px-2 small">' + qIssues.map(escHtml).join('；') + '</div>' : '') +
                '<ul class="small ps-3 mb-2">' + (fb.length ? fb.map(t => '<li>' + escHtml(t) + '</li>').join('') : '<li>无额外建议</li>') + '</ul>' +
                '<div class="small text-muted">' + escHtml(data.disclaimer || '') + '</div>' +
                '<div class="small text-muted mt-1"><i class="fas fa-circle-info me-1"></i>画布中的淡色虚线是参考基准叠影；点「保留叠影重写」可只清空笔迹、保留参考线再写一次。</div>';
        } catch (e) {
            if (seq !== styleSeq) return;
            box.innerHTML = '<div class="alert alert-danger mb-0">风格校对失败：' + escHtml(e.message) + '</div>';
        }
    }

    modalEl.addEventListener('shown.bs.modal', function () {
        if (!stylePad && window.CaosSignaturePad) {
            stylePad = new window.CaosSignaturePad(document.getElementById('fsStylePadHost'), {
                allowed_channel: 'auto', channel_selector: true, toolbar: true
            });
            window.fsStylePad = stylePad;
        } else if (stylePad) {
            window.dispatchEvent(new Event('resize'));
        }
        loadSubjects();
    });

    document.getElementById('fsStyleRunBtn').addEventListener('click', runStyleCheck);
    document.getElementById('fsStyleTraceBtn').addEventListener('click', function () {
        if (stylePad) stylePad.clear_ink(true);
    });
    document.getElementById('fsStyleClearAllBtn').addEventListener('click', function () {
        if (stylePad) stylePad.clear();
    });
    document.getElementById('fsStyleSubject').addEventListener('change', function () {
        styleSeq += 1;
        if (stylePad) stylePad.clear();
        document.getElementById('fsStyleResult').innerHTML = '<div class="text-muted small">已切换主体，请试签后重新点击「开始风格校对」。</div>';
    });
})();

/* -------------------------------------------------------------------------
 * 边缘端（本机服务器）硬件支持与实时录入能力面板
 * ------------------------------------------------------------------------- */
(function () {
    const cardsEl = document.getElementById('edgeHwCards');
    const tbodyEl = document.getElementById('edgeCapTbody');
    const refreshBtn = document.getElementById('edgeHwRefreshBtn');
    const spkBtn = document.getElementById('edgeSpkTestBtn');
    const spkResult = document.getElementById('edgeSpkResult');
    if (!cardsEl || !tbodyEl) return;

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[c]));
    }

    function pill(ok, okText, noText, warnWhenFalse) {
        const cls = ok ? 'text-bg-success' : (warnWhenFalse ? 'text-bg-warning' : 'text-bg-secondary');
        return `<span class="badge ${cls}">${esc(ok ? okText : noText)}</span>`;
    }

    function hwMiniCard(colClass, title, badgeHtml, linesHtml) {
        return `<div class="${colClass}"><div class="border rounded p-2 h-100">
            <div class="d-flex justify-content-between align-items-center gap-1 mb-1 flex-wrap">
                <span class="small fw-semibold">${esc(title)}</span>${badgeHtml}
            </div>${linesHtml}
        </div></div>`;
    }

    async function loadEdgeHardware(refresh) {
        if (refreshBtn) {
            refreshBtn.disabled = true;
            refreshBtn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i>检测中…';
        }
        try {
            const resp = await fetch('/api/hardware/edge-capabilities' + (refresh ? '?refresh=1' : ''), {
                headers: {'Accept': 'application/json'}
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok || !data.ok || !data.data) {
                throw new Error(data.message || data.error || ('HTTP ' + resp.status));
            }
            const d = data.data;
            const hostLine = document.getElementById('edgeHwHostLine');
            if (hostLine && d.host_info) {
                const hi = d.host_info;
                hostLine.textContent = '被探测主机：' + (hi.hostname || '本机') +
                    (hi.model ? ' · ' + hi.model : '') +
                    (hi.is_raspberry_pi ? '（树莓派边缘终端）' : '（' + (hi.system || '服务器') + '）');
            }
            const hw = d.hardware || {};
            const pi = d.pointer_inputs || {};

            const cam = hw.camera || {};
            const mic = hw.microphone || {};
            const spk = hw.speaker || {};
            const touch = hw.touch_panel || {};
            const nfc = hw.nfc || {};
            const nfcModes = nfc.modes || {};

            let html = '';
            const colCls = 'col-6 col-md-4 col-xl-3';
            html += hwMiniCard(colCls, '摄像头',
                pill(!!cam.ok, '硬件在', '未检测到', false),
                `<div class="small text-muted">${esc((cam.devices || []).slice(0, 2).join('、') || cam.detail || '')}</div>` +
                (d.camera_live_streaming ? '<div class="mt-1"><span class="badge text-bg-info">主程序实时取景中</span></div>' : ''));

            html += hwMiniCard(colCls, '麦克风',
                pill(!!mic.ok, '已连接', '未连接麦克风', true),
                `<div class="small text-muted">${esc(mic.ok ? (mic.device || '') : '边缘端声纹实采需先接麦克风；Web 浏览器录音不受影响')}</div>`);

            html += hwMiniCard(colCls, '扬声器 / 音频输出',
                spk.ok ? '<span class="badge text-bg-info">输出接口在</span>' : '<span class="badge text-bg-secondary">无输出接口</span>',
                `<div class="small text-muted">${esc(spk.ok ? '接口/声卡已识别；外接喇叭是否已接并出声，请点上方「测试本机扬声器」' : '未检测到声卡或 HDMI 音频输出')}</div>`);

            html += hwMiniCard(colCls, '触摸屏',
                pill(!!touch.ok, '有触摸屏', '无触摸屏', false),
                `<div class="small text-muted">${esc(touch.ok ? (touch.devices || []).slice(0, 1).join('') : '无触摸屏不影响签名，鼠标/触控板即可签字')}</div>`);

            const chNames = {mouse: '鼠标', touchpad: '触控板', touch: '触屏', pen: '手写笔'};
            const chBadges = ['mouse', 'touchpad', 'touch', 'pen'].map(k => {
                const ok = !!(pi[k] && pi[k].ok);
                return `<span class="badge ${ok ? 'text-bg-success' : 'text-bg-secondary'} me-1 mb-1">${chNames[k]}${ok ? '✓' : '—'}</span>`;
            }).join('');
            html += hwMiniCard(colCls, '签名输入通道',
                pi.mouse && pi.mouse.ok ? '<span class="badge text-bg-success">可签字</span>' : '<span class="badge text-bg-warning">无鼠标</span>',
                `<div>${chBadges}</div><div class="small text-muted">四通道独立建模，有什么输入方式就分开录</div>`);

            const nfcBadges =
                `<span class="badge ${nfcModes.pcsc && nfcModes.pcsc.ok ? 'text-bg-success' : 'text-bg-secondary'} me-1 mb-1">PC/SC</span>` +
                `<span class="badge ${nfcModes.uart_pn532 && nfcModes.uart_pn532.ok ? 'text-bg-success' : 'text-bg-secondary'} me-1 mb-1">PN532串口</span>` +
                `<span class="badge text-bg-info me-1 mb-1">键盘HID支持</span>`;
            html += hwMiniCard(colCls, 'NFC 读卡器',
                pill(!!nfc.ok, '自动读卡在', '未接自动读卡器', false),
                `<div>${nfcBadges}</div><div class="small text-muted">免驱键盘读卡器仅支持卡号；加密卡需 PC/SC 或 PN532</div>`);

            const ps = hw.presence_sensor || {};
            const psBadge = ps.online
                ? pill(!!ps.present, '在线·有人', '在线·无人', false)
                : pill(!!ps.configured, '已配置·未握手', '未配置/不在线', true);
            const psBody = `<div class="small text-muted">${esc(ps.detail || ps.reason || '')}</div>` +
                `<div class="small text-muted mt-1">深待机硬门禁：必须协议握手在线，当前 ${ps.online && ps.distance_m != null ? ('距离 ' + esc(String(ps.distance_m)) + ' m') : (ps.port ? esc('端口 ' + String(ps.port)) : '未占用串口')}</div>`;
            html += hwMiniCard(colCls, '人体存在传感器', psBadge, psBody);

            const bl = hw.backlight || {};
            const blBadge = bl.controllable
                ? pill(true, '可调背光', '', false)
                : (bl.supported ? '<span class="badge text-bg-warning">有节点·无权限</span>' : '<span class="badge text-bg-secondary">无背光节点</span>');
            const blPct = (bl.current_percent !== null && bl.current_percent !== undefined)
                ? ` · 当前 ${esc(String(bl.current_percent))}%` : '';
            html += hwMiniCard(colCls, '屏幕背光控制', blBadge,
                `<div class="small text-muted">${esc(bl.detail || '')}${esc(blPct)}</div>` +
                '<div class="small text-muted mt-1">无背光节点时自动用纯黑覆盖层替代，不报错</div>');

            cardsEl.innerHTML = html;

            let rows = '';
            (d.capabilities || []).forEach(c => {
                const en = c.edge_live_enroll || {};
                const ver = c.edge_live_verify || {};
                const wb = c.web_browser_enroll || {};
                const modBadge = c.is_biometric ? '' : ' <span class="badge text-bg-light text-muted border">非生物特征</span>';

                const hwBadge = c.modality === 'signature'
                    ? '<span class="badge text-bg-success">可书写</span>'
                    : (c.hardware_ok
                        ? '<span class="badge text-bg-success">已具备</span>'
                        : `<span class="badge ${c.modality === 'voiceprint' ? 'text-bg-warning' : 'text-bg-secondary'}">未检测到</span>`);

                const enBadge = en.supported
                    ? '<span class="badge text-bg-success">支持实时录入</span>'
                    : (c.modality === 'voiceprint'
                        ? '<span class="badge text-bg-warning">当前缺麦不可实采</span>'
                        : (c.modality === 'nfc' ? '<span class="badge text-bg-info">可绑定/刷卡</span>'
                           : '<span class="badge text-bg-secondary">仅文件联调</span>'));

                const verBadge = ver.supported
                    ? '<span class="badge text-bg-success">支持现场核验</span>'
                    : `<span class="badge ${c.modality === 'voiceprint' ? 'text-bg-warning' : 'text-bg-secondary'}">不可现场核验</span>`;

                let wbBadge, wbBody;
                if (wb.supported) {
                    wbBadge = '<span class="badge text-bg-info">浏览器实时采集</span>';
                    wbBody = `<div class="small text-muted">${esc(wb.reason || '')}</div>`;
                } else {
                    wbBadge = c.modality === 'nfc'
                        ? '<span class="badge text-bg-secondary">手填卡号/边缘刷</span>'
                        : '<span class="badge text-bg-secondary">仅导入文件</span>';
                    wbBody = `<div class="small text-muted">${esc(wb.reason || '')}</div>`;
                }

                rows += `<tr>
                    <td class="fw-semibold">${esc(c.label)}${modBadge}</td>
                    <td title="${esc(c.engine_detail || '')}">${pill(!!c.engine_ok, '就绪', '未就绪', false)}</td>
                    <td>${hwBadge}<div class="small text-muted">${esc(c.hardware_detail || '')}</div></td>
                    <td>${enBadge}<div class="small text-muted">${esc(en.reason || '')}</div></td>
                    <td>${verBadge}<div class="small text-muted">${esc(ver.reason || '')}</div></td>
                    <td>${wbBadge}${wbBody}</td>
                </tr>`;
            });
            tbodyEl.innerHTML = rows || '<tr><td colspan="6" class="text-muted small">无数据</td></tr>';
        } catch (e) {
            cardsEl.innerHTML = `<div class="col-12"><div class="alert alert-warning mb-0 small">边缘端硬件读取失败：${esc(e.message)}</div></div>`;
        } finally {
            if (refreshBtn) {
                refreshBtn.disabled = false;
                refreshBtn.innerHTML = '<i class="fas fa-rotate me-1"></i>重新检测硬件';
            }
        }
    }

    if (refreshBtn) refreshBtn.addEventListener('click', () => loadEdgeHardware(true));
    if (spkBtn) {
        spkBtn.addEventListener('click', async () => {
            spkBtn.disabled = true;
            if (spkResult) spkResult.innerHTML = '<span class="text-muted">正在通过树莓派/服务器本机扬声器播放双音测试音（约 1 秒）…</span>';
            try {
                const resp = await fetch('/api/hardware/test/speaker', {
                    method: 'POST', headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: '{}'
                });
                const data = await resp.json().catch(() => ({}));
                const r = (data && data.data) || {};
                if (spkResult) {
                    spkResult.innerHTML = `<div class="alert ${r.ok ? 'alert-success' : 'alert-warning'} py-1 px-2 mb-0">${esc(r.detail || data.message || (r.ok ? '播放完成' : '播放失败'))}</div>`;
                }
            } catch (e) {
                if (spkResult) spkResult.innerHTML = `<div class="alert alert-warning py-1 px-2 mb-0">测试请求失败：${esc(e.message)}</div>`;
            } finally {
                spkBtn.disabled = false;
            }
        });
    }

    loadEdgeHardware(false);
})();
