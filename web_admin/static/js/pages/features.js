/* Externalized page script (strict script-src CSP compliant). */
const __DS_31269337 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_31269337(k) { return __DS_31269337[k] === undefined ? '' : __DS_31269337[k]; }
const SPECS = JSON.parse(__J_31269337('p0'));
const SUBJECTS = JSON.parse(__J_31269337('p1'));
const ALL_DEVICES = JSON.parse(__J_31269337('p2'));
const BUSINESS_TEMPLATES = JSON.parse(__J_31269337('p3'));
const SPEC_MAP = Object.fromEntries(SPECS.map(s => [s.name, s]));
const SAMPLE_HINT = {
    face: '人脸图片（jpg/png）', palmprint: '掌纹图片', fingerprint: '指纹灰度图（PNG/JPG/BMP；采集器导出的 300×400 / 500dpi 图像最佳）',
    vein: '静脉图片', iris: '虹膜图片', retina: '眼底图片',
    voiceprint: 'WAV 音频', gait: '短视频（mp4）', signature: '签名图片（PNG/JPG）或分通道校准 JSON；推荐在线录入'
};
const SAMPLE_ACCEPT = {
    voiceprint: 'audio/wav,audio/x-wav', gait: 'video/mp4,video/*', signature: 'image/*,.json'
};
const FINGER_SLOTS = [
    ['left_thumb', '左手拇指'], ['left_index', '左手食指'], ['left_middle', '左手中指'],
    ['left_ring', '左手无名指'], ['left_little', '左手小指'],
    ['right_thumb', '右手拇指'], ['right_index', '右手食指'], ['right_middle', '右手中指'],
    ['right_ring', '右手无名指'], ['right_little', '右手小指']
];
const FINGER_SLOT_LABELS = Object.fromEntries(FINGER_SLOTS);
// 「添加特征」模态内的指纹手型选指 & 服务端指纹采集器现场采集状态
let ENROLL_FP_LAST_SLOT = 'right_thumb';
let ENROLL_FP_HAND = 'right';
let ENROLL_FP_ENROLLED = [];
let FP_SERVER_CAP = null;   // null=检测中；{available, code, reason}
let ENROLL_FP_CAPTURING = false;
const ADMIN_KEY_LABELS = {face: '人脸', voice_challenge: '声纹口令', signature: '签名'};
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
    const keep = (typeof SELECTED !== 'undefined' && SELECTED[kind]) ? SELECTED[kind] : null;
    if (keep) menu.querySelectorAll('.filter-check').forEach(cb => { cb.checked = keep.has(cb.value); });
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
    if (typeof window.__syncBatchSelectionUI === 'function') window.__syncBatchSelectionUI();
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
    if (m === 'fingerprint') {
        let cap;
        if (!FP_SERVER_CAP) {
            cap = {ok: false, kind: 'collector', label: '检测中…', reason: '正在检测 Web 服务所在主机是否连接指纹采集器…'};
        } else if (!FP_SERVER_CAP.available) {
            cap = {ok: false, kind: 'collector',
                   label: FP_SERVER_CAP.code === 'no_admin' ? '仅内置管理员' : '无采集器',
                   reason: FP_SERVER_CAP.reason || '当前 Web 服务所在主机没有可用的指纹采集器'};
        } else {
            cap = {ok: true, kind: 'collector', reason: ''};
        }
        return cap;
    }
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

function enrollFpHandHtml() {
    const options = FINGER_SLOTS.map(([key, label]) =>
        `<option value="${key}"${key === ENROLL_FP_LAST_SLOT ? ' selected' : ''}>${label}</option>`).join('');
    return `<div class="enroll-fp-picker border rounded p-2 mb-2" id="enrollFpPicker">
        <div class="d-flex flex-wrap gap-3 align-items-start">
            <div class="fp-hand-picker">
                <div class="d-flex align-items-center justify-content-between gap-2 mb-1">
                    <span class="small fw-semibold text-nowrap">点击指尖选择手指</span>
                    <div class="btn-group btn-group-sm flex-shrink-0" role="group" aria-label="选择左手或右手">
                        <button type="button" class="btn btn-outline-primary text-nowrap" id="enrollFpHandLeft" data-hand="left" aria-pressed="false">左手</button>
                        <button type="button" class="btn btn-primary active text-nowrap" id="enrollFpHandRight" data-hand="right" aria-pressed="true">右手</button>
                    </div>
                </div>
                <div class="fp-hand-stage" id="enrollFpHandStage" data-hand="right">
                    <svg viewBox="0 0 240 280" class="fp-hand-svg" role="group" aria-label="手型选指：点击指尖选择要录入的手指">
                        <path class="fp-palm" d="M78 148 C62 162 60 196 68 222 C72 240 78 258 88 274 L184 274 C194 258 200 240 204 222 C210 196 206 162 192 148 Z"/>
                        <path class="fp-palm-line" d="M92 262 Q135 271 178 262"/>
                        <path class="fp-palm-line" d="M88 212 Q135 228 195 208"/>
                        <g class="fp-svg-finger" data-fp-finger="thumb" data-fp-zh="拇指" transform="translate(66 198) rotate(-35)" tabindex="0" role="button" aria-label="拇指" aria-pressed="false">
                            <title>拇指</title>
                            <rect class="fp-finger-body" x="-15" y="-49" width="30" height="98" rx="15"/>
                            <g class="fp-finger-ridges"><ellipse cx="0" cy="-34" rx="14" ry="10.5"/><ellipse cx="0" cy="-34" rx="10" ry="7.5"/><ellipse cx="0" cy="-34" rx="6" ry="4.5"/></g>
                            <circle class="fp-enrolled-dot" cx="9" cy="-41" r="4"/>
                        </g>
                        <g class="fp-svg-finger" data-fp-finger="index" data-fp-zh="食指" transform="translate(96 128)" tabindex="0" role="button" aria-label="食指" aria-pressed="false">
                            <title>食指</title>
                            <rect class="fp-finger-body" x="-15.5" y="-63" width="31" height="126" rx="15.5"/>
                            <g class="fp-finger-ridges"><ellipse cx="0" cy="-44" rx="14" ry="10.5"/><ellipse cx="0" cy="-44" rx="10" ry="7.5"/><ellipse cx="0" cy="-44" rx="6" ry="4.5"/></g>
                            <circle class="fp-enrolled-dot" cx="9" cy="-55" r="4"/>
                        </g>
                        <g class="fp-svg-finger" data-fp-finger="middle" data-fp-zh="中指" transform="translate(128 114)" tabindex="0" role="button" aria-label="中指" aria-pressed="false">
                            <title>中指</title>
                            <rect class="fp-finger-body" x="-16" y="-75" width="32" height="150" rx="16"/>
                            <g class="fp-finger-ridges"><ellipse cx="0" cy="-56" rx="14" ry="10.5"/><ellipse cx="0" cy="-56" rx="10" ry="7.5"/><ellipse cx="0" cy="-56" rx="6" ry="4.5"/></g>
                            <circle class="fp-enrolled-dot" cx="9" cy="-66" r="4"/>
                        </g>
                        <g class="fp-svg-finger" data-fp-finger="ring" data-fp-zh="无名指" transform="translate(160 126)" tabindex="0" role="button" aria-label="无名指" aria-pressed="false">
                            <title>无名指</title>
                            <rect class="fp-finger-body" x="-15.5" y="-65" width="31" height="130" rx="15.5"/>
                            <g class="fp-finger-ridges"><ellipse cx="0" cy="-46" rx="14" ry="10.5"/><ellipse cx="0" cy="-46" rx="10" ry="7.5"/><ellipse cx="0" cy="-46" rx="6" ry="4.5"/></g>
                            <circle class="fp-enrolled-dot" cx="9" cy="-57" r="4"/>
                        </g>
                        <g class="fp-svg-finger" data-fp-finger="little" data-fp-zh="小指" transform="translate(189 146)" tabindex="0" role="button" aria-label="小指" aria-pressed="false">
                            <title>小指</title>
                            <rect class="fp-finger-body" x="-14" y="-50" width="28" height="100" rx="14"/>
                            <g class="fp-finger-ridges"><ellipse cx="0" cy="-32" rx="12" ry="9"/><ellipse cx="0" cy="-32" rx="8.5" ry="6.5"/><ellipse cx="0" cy="-32" rx="5" ry="4"/></g>
                            <circle class="fp-enrolled-dot" cx="8" cy="-42" r="4"/>
                        </g>
                    </svg>
                </div>
                <div class="small text-muted text-center mt-1"><span class="fp-legend-dot fp-legend-dot-enrolled"></span>绿色=已录入 <span class="fp-legend-dot fp-legend-dot-selected ms-2"></span>蓝色=当前选中</div>
            </div>
            <div class="flex-grow-1" style="min-width:190px">
                <label class="form-label small mb-1" for="enrollFpSlot">精确选择（与手型联动）</label>
                <select id="enrollFpSlot" class="form-select form-select-sm mb-2">${options}</select>
                <div id="enrollFpSlotLabel" class="fw-semibold text-primary mb-1">当前选中：${FINGER_SLOT_LABELS[ENROLL_FP_LAST_SLOT] || '右手拇指'}</div>
                <div class="small text-muted">先点「左手 / 右手」，再点手型上带指纹纹路的指尖即可选中要录入的手指。同一个人可录入多根手指，每根手指独立一条模板互不覆盖。</div>
                <div id="enrollFpSlots" class="small text-muted mt-2">该人员已录入手指：请先选择人员。</div>
            </div>
        </div>
    </div>`;
}

function fpCollectorPaneHtml(cap) {
    const cls = cap.ok ? 'text-muted' : 'text-danger';
    const msg = cap.ok ? '尚未采集。点击「按压采集指纹」后，请把所选手指按在采集器上并保持不动。'
                       : (cap.reason || '当前 Web 服务所在主机没有可用的指纹采集器');
    return `<div class="sample-pane d-none" data-pane="online">
        <div class="online-hint mb-2">由运行本页面的服务器调用其连接的指纹采集器（如 Live 20R）。请先在上方手型选中要录入的手指，再点击按压采集；采集结果会随下方「提交」一起入库到所选手指槽位。</div>
        <div class="d-flex flex-wrap gap-2 align-items-center mb-2">
            <button type="button" class="btn btn-sm btn-primary fp-live-capture" ${cap.ok ? '' : 'disabled'}><i class="fas fa-fingerprint me-1"></i>按压采集指纹</button>
            <label class="form-label small mb-0">等待手指</label>
            <input type="number" class="form-control form-control-sm fp-live-timeout" style="width:80px" min="5" max="30" value="15">
            <span class="small text-muted">秒（5–30）</span>
        </div>
        <div class="fp-live-msg small ${cls}">${escHtml(msg)}</div>
        <div class="mt-2 d-flex gap-2 align-items-start">
            <img class="fp-live-preview" alt="指纹采集预览" style="max-width:120px;width:100%;border:1px solid #dee2e6;border-radius:6px;display:none">
            <div class="fp-live-meta small text-muted"></div>
        </div>
    </div>`;
}

function onlinePaneHtml(m, cap) {
    if (cap.kind === 'collector') return fpCollectorPaneHtml(cap);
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
    // 指纹现场采集：清空预览、提示与已采样本
    const fpPreview = block.querySelector('.fp-live-preview');
    if (fpPreview) { fpPreview.style.display = 'none'; fpPreview.removeAttribute('src'); }
    const fpMeta = block.querySelector('.fp-live-meta');
    if (fpMeta) fpMeta.textContent = '';
    const fpMsg = block.querySelector('.fp-live-msg');
    if (fpMsg && block.dataset.sample === 'fingerprint') {
        const cap = onlineCapability('fingerprint');
        fpMsg.className = 'fp-live-msg small ' + (cap.ok ? 'text-muted' : 'text-danger');
        fpMsg.textContent = cap.ok ? '尚未采集。点击「按压采集指纹」后，请把所选手指按在采集器上并保持不动。'
                                   : (cap.reason || '当前无法现场采集');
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

/* ---------- 「添加特征」模态：指纹手型选指 + 服务端采集器现场采集 ---------- */
function enrollFpSlotLabel() {
    const sel = document.getElementById('enrollFpSlot');
    if (!sel) return FINGER_SLOT_LABELS[ENROLL_FP_LAST_SLOT] || '右手拇指';
    const opt = sel.options[sel.selectedIndex];
    return (opt && opt.textContent) || FINGER_SLOT_LABELS[sel.value] || '右手拇指';
}

function enrollFpCurrentSubject() {
    const mode = document.querySelector('input[name="enrollPersonMode"]:checked')?.value || 'existing';
    if (mode !== 'existing') return '';
    const sel = document.getElementById('enrollSubjectSelect');
    return sel && sel.value ? String(sel.value) : '';
}

function syncEnrollFpHandPicker() {
    const sel = document.getElementById('enrollFpSlot');
    if (!sel) return;
    const slot = sel.value || 'right_thumb';
    const hand = String(slot).indexOf('left_') === 0 ? 'left' : 'right';
    const finger = String(slot).split('_')[1] || 'thumb';
    ENROLL_FP_HAND = hand;
    ENROLL_FP_LAST_SLOT = slot;
    const stage = document.getElementById('enrollFpHandStage');
    if (stage) stage.setAttribute('data-hand', hand);
    [['left', document.getElementById('enrollFpHandLeft')], ['right', document.getElementById('enrollFpHandRight')]].forEach(pair => {
        const h = pair[0], btn = pair[1];
        if (!btn) return;
        const on = h === hand;
        btn.classList.toggle('active', on);
        btn.classList.toggle('btn-primary', on);
        btn.classList.toggle('btn-outline-primary', !on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    document.querySelectorAll('#enrollFpHandStage [data-fp-finger]').forEach(g => {
        const f = g.getAttribute('data-fp-finger');
        const s = hand + '_' + f;
        const selNow = f === finger;
        g.classList.toggle('selected', selNow);
        g.classList.toggle('enrolled', ENROLL_FP_ENROLLED.indexOf(s) >= 0);
        g.setAttribute('aria-pressed', selNow ? 'true' : 'false');
        g.setAttribute('aria-label', (hand === 'left' ? '左手' : '右手') + (g.getAttribute('data-fp-zh') || f));
    });
    const labelEl = document.getElementById('enrollFpSlotLabel');
    if (labelEl) labelEl.textContent = '当前选中：' + enrollFpSlotLabel();
}

function clearEnrollFpCapture(keepMsg) {
    delete ONLINE_FILES.fingerprint;
    const block = document.querySelector('.sample-block[data-sample="fingerprint"]');
    if (!block) return;
    const input = block.querySelector('.sample-input[data-modality="fingerprint"]');
    if (input) input.value = '';
    const preview = block.querySelector('.fp-live-preview');
    if (preview) { preview.style.display = 'none'; preview.removeAttribute('src'); }
    const meta = block.querySelector('.fp-live-meta');
    if (meta) meta.textContent = '';
    const msg = block.querySelector('.fp-live-msg');
    if (msg && !keepMsg) {
        const cap = onlineCapability('fingerprint');
        msg.className = 'fp-live-msg small ' + (cap.ok ? 'text-muted' : 'text-danger');
        msg.textContent = cap.ok ? '尚未采集。点击「按压采集指纹」后，请把所选手指按在采集器上并保持不动。'
                                 : (cap.reason || '当前无法现场采集');
    }
}

function selectEnrollFpSlot(slot, opts) {
    const sel = document.getElementById('enrollFpSlot');
    if (!sel) return;
    const exists = [...sel.options].some(o => o.value === slot);
    if (!exists) return;
    const prev = ENROLL_FP_LAST_SLOT;
    sel.value = slot;
    syncEnrollFpHandPicker();
    if ((!opts || opts.announce !== false) && prev && prev !== slot) {
        clearEnrollFpCapture(true);
        const block = document.querySelector('.sample-block[data-sample="fingerprint"]');
        const msg = block && block.querySelector('.fp-live-msg');
        if (msg) {
            msg.className = 'fp-live-msg small text-muted';
            msg.textContent = '已选择「' + enrollFpSlotLabel() + '」。请按压采集该手指，或重新选择该手指的指纹图片。';
        }
    }
}

function setEnrollFpHand(hand) {
    const sel = document.getElementById('enrollFpSlot');
    if (!sel) return;
    const finger = String(sel.value || 'right_thumb').split('_')[1] || 'thumb';
    selectEnrollFpSlot((hand === 'left' ? 'left' : 'right') + '_' + finger);
}

function bindEnrollFpHandPicker() {
    const sel = document.getElementById('enrollFpSlot');
    if (!sel) return;
    if (!ENROLL_FP_LAST_SLOT || ![...sel.options].some(o => o.value === ENROLL_FP_LAST_SLOT)) {
        ENROLL_FP_LAST_SLOT = 'right_thumb';
    }
    sel.value = ENROLL_FP_LAST_SLOT;
    [['left', document.getElementById('enrollFpHandLeft')], ['right', document.getElementById('enrollFpHandRight')]].forEach(pair => {
        const hand = pair[0], btn = pair[1];
        if (!btn || btn._fpBound) return;
        btn._fpBound = true;
        btn.addEventListener('click', () => setEnrollFpHand(hand));
    });
    document.querySelectorAll('#enrollFpHandStage [data-fp-finger]').forEach(g => {
        if (g._fpBound) return;
        g._fpBound = true;
        const pick = () => selectEnrollFpSlot(ENROLL_FP_HAND + '_' + g.getAttribute('data-fp-finger'));
        g.addEventListener('click', pick);
        g.addEventListener('keydown', ev => {
            if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(); }
        });
    });
    if (!sel._fpBound) {
        sel._fpBound = true;
        sel.addEventListener('change', () => selectEnrollFpSlot(sel.value));
    }
    syncEnrollFpHandPicker();
}

function loadEnrollFpSlotsForCurrentPerson() {
    const node = document.getElementById('enrollFpSlots');
    if (!node) return Promise.resolve();
    const subject = enrollFpCurrentSubject();
    if (!subject) {
        ENROLL_FP_ENROLLED = [];
        node.textContent = '该人员已录入手指：请先选择人员。';
        syncEnrollFpHandPicker();
        return Promise.resolve();
    }
    return fetch('/api/biometrics/fingerprint/slots?subject=' + encodeURIComponent(subject), {credentials: 'same-origin'})
        .then(r => r.json().then(body => {
            if (!r.ok || body.status !== 'ok') throw new Error((body && (body.error || body.message)) || ('HTTP ' + r.status));
            return body.data || {};
        }))
        .then(d => {
            if (enrollFpCurrentSubject() !== subject) return;   // 等待期间已切换人员，丢弃过期响应
            const slots = d.slots || [];
            ENROLL_FP_ENROLLED = slots.map(x => x.slot);
            syncEnrollFpHandPicker();
            if (!slots.length) {
                node.textContent = '「' + subject + '」尚未录入指纹。';
                return;
            }
            const labels = d.slot_labels || FINGER_SLOT_LABELS;
            node.textContent = '「' + subject + '」已录入手指：' + slots.map(x =>
                (x.label || labels[x.slot] || x.slot) + '（质量 ' + Number(x.quality || 0).toFixed(2) + '）').join('、');
        })
        .catch(err => {
            if (enrollFpCurrentSubject() !== subject) return;
            ENROLL_FP_ENROLLED = [];
            syncEnrollFpHandPicker();
            node.textContent = '读取已录入手指失败：' + (err && err.message ? err.message : err);
        });
}

function fetchFingerprintCapability(force) {
    if (FP_SERVER_CAP && !force) {
        applyFingerprintCapabilityToDom();
        return Promise.resolve(FP_SERVER_CAP);
    }
    return fetch('/api/biometrics/fingerprint/capability', {credentials: 'same-origin'})
        .then(r => r.json().then(body => {
            if (!r.ok || body.status !== 'ok') throw new Error((body && (body.error || body.message)) || ('HTTP ' + r.status));
            return body.data || {};
        }))
        .then(d => {
            FP_SERVER_CAP = {
                available: !!d.available,
                hardware_online: !!d.hardware_online,
                code: d.code || (d.available ? 'ok' : 'no_hardware'),
                reason: d.reason || ''
            };
        })
        .catch(err => {
            FP_SERVER_CAP = {available: false, hardware_online: false, code: 'no_hardware',
                             reason: '读取指纹采集器状态失败：' + (err && err.message ? err.message : err)};
        })
        .then(() => {
            applyFingerprintCapabilityToDom();
            return FP_SERVER_CAP;
        });
}

function applyFingerprintCapabilityToDom() {
    const block = document.querySelector('.sample-block[data-sample="fingerprint"]');
    if (!block) return;
    const cap = onlineCapability('fingerprint');
    const btn = block.querySelector('.sample-switch button[data-mode="online"]');
    if (btn) {
        btn.disabled = !cap.ok;
        btn.textContent = '现场采集' + (cap.ok ? '' : ' · ' + cap.label);
        btn.title = cap.reason || '';
    }
    const capBtn = block.querySelector('.fp-live-capture');
    if (capBtn && !ENROLL_FP_CAPTURING) capBtn.disabled = !cap.ok;
    const msg = block.querySelector('.fp-live-msg');
    if (msg && !ONLINE_FILES.fingerprint && !ENROLL_FP_CAPTURING) {
        msg.className = 'fp-live-msg small ' + (cap.ok ? 'text-muted' : 'text-danger');
        msg.textContent = cap.ok ? '尚未采集。点击「按压采集指纹」后，请把所选手指按在采集器上并保持不动。'
                                 : (cap.reason || '当前无法现场采集');
    }
    if (!cap.ok && block.dataset.mode === 'online') setSampleMode(block, 'file');
}

function dataUrlToFile(dataUrl, filename) {
    const parts = String(dataUrl || '').split(',');
    if (parts.length < 2) throw new Error('采集结果格式错误');
    const mimeMatch = /data:([^;]+)/.exec(parts[0]);
    const mime = (mimeMatch && mimeMatch[1]) || 'image/png';
    const bin = atob(parts[1]);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return new File([arr], filename, {type: mime});
}

function initFingerprintCollectorCapture(block) {
    const btn = block.querySelector('.fp-live-capture');
    if (!btn || btn._fpBound) return;
    btn._fpBound = true;
    btn.addEventListener('click', async () => {
        if (ENROLL_FP_CAPTURING) return;
        const tInput = block.querySelector('.fp-live-timeout');
        let sec = parseInt((tInput && tInput.value) || '15', 10);
        if (isNaN(sec)) sec = 15;
        sec = Math.max(5, Math.min(30, sec));
        const slot = (document.getElementById('enrollFpSlot') && document.getElementById('enrollFpSlot').value) || 'right_thumb';
        const slotLabel = enrollFpSlotLabel();
        const msg = block.querySelector('.fp-live-msg');
        const meta = block.querySelector('.fp-live-meta');
        const preview = block.querySelector('.fp-live-preview');
        ENROLL_FP_CAPTURING = true;
        btn.disabled = true;
        delete ONLINE_FILES.fingerprint;
        if (preview) { preview.style.display = 'none'; preview.removeAttribute('src'); }
        if (meta) meta.textContent = '';
        if (msg) {
            msg.className = 'fp-live-msg small text-primary';
            msg.textContent = '正在等待按压（最长 ' + sec + ' 秒）…请把' + slotLabel + '按在指纹采集器上并保持不动。';
        }
        try {
            const resp = await fetch('/api/biometrics/fingerprint/live-capture', {
                method: 'POST', credentials: 'same-origin',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({timeout_sec: sec})
            });
            let body = {};
            try { body = await resp.json(); } catch (_) { body = {}; }
            if (!resp.ok || body.status !== 'ok') {
                throw new Error((body && (body.error || body.message)) || ('HTTP ' + resp.status));
            }
            const d = body.data || {};
            if (!d.image_base64) throw new Error('采集结果缺少图像');
            if (!document.body.contains(block)) return;   // 模态已关闭，丢弃迟到响应
            ONLINE_FILES.fingerprint = dataUrlToFile(d.image_base64, 'fingerprint_live_' + slot + '.png');
            if (preview) { preview.src = d.image_base64; preview.style.display = 'inline-block'; }
            if (meta) {
                meta.textContent = '采集成功：' + (d.width || '-') + '×' + (d.height || '-') +
                    ' · 质量 ' + (d.quality || 0) + ' · 模板长度 ' + (d.template_len || 0) + ' 字节' +
                    ' · 将写入「' + slotLabel + '」（尚未入库，请点击本弹窗底部「提交」）';
            }
            if (msg) {
                msg.className = 'fp-live-msg small text-success';
                msg.textContent = '采集完成（' + slotLabel + '）。确认预览与手型选中的手指一致后，点击底部「提交」。';
            }
        } catch (err) {
            if (document.body.contains(block)) {
                if (msg) {
                    msg.className = 'fp-live-msg small text-danger';
                    msg.textContent = '采集失败：' + (err && err.message ? err.message : err);
                }
            }
        } finally {
            ENROLL_FP_CAPTURING = false;
            if (document.body.contains(block)) {
                const cap = onlineCapability('fingerprint');
                btn.disabled = !cap.ok;
            }
        }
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
    else if (m === 'fingerprint') {
        bindEnrollFpHandPicker();
        initFingerprintCollectorCapture(block);
    }
}

function enrollExistingPeople() {
    return [...SUBJECTS].filter(s => s && s.subject).sort((a, b) =>
        String(a.display_name || a.name || a.subject).localeCompare(String(b.display_name || b.name || b.subject), 'zh-CN'));
}

function enrollSearchMatches(s, rawQuery) {
    const query = normalizeSearch(rawQuery);
    if (!query) return true;
    const disp = String(s.display_name || s.name || s.subject || '');
    const hay = normalizeSearch([
        disp, s.subject || '', s.reg_no || '', s.login_account || '',
        s.pinyin || '', s.pinyin_initials || ''
    ].join(' '));
    if (hay.includes(query)) return true;
    // 支持中间字/跳字模糊：姓名、全拼、首字母任意子序列按顺序命中
    return isSubsequence(query, normalizeSearch(disp))
        || isSubsequence(query, normalizeSearch(s.pinyin || ''))
        || isSubsequence(query, normalizeSearch(s.pinyin_initials || ''));
}

function enrollPersonLabel(s) {
    const disp = s.display_name || s.name || s.subject;
    return `${disp} ｜ 注册编号 ${s.reg_no || '未生成'} ｜ 登录账号 ${s.login_account || '未生成'}`;
}

function updateEnrollSelectedIdentity() {
    const sel = document.getElementById('enrollSubjectSelect');
    const tip = document.getElementById('enrollSelectedIdentity');
    if (!sel || !tip) return;
    const person = enrollExistingPeople().find(s => String(s.subject) === String(sel.value));
    if (!person) {
        tip.className = 'form-text';
        tip.textContent = '按注册编号与随机登录账号区分同名人员，避免重复建档。';
        return;
    }
    tip.className = 'form-text text-info';
    tip.textContent = `已选：${person.display_name || person.name || person.subject} · 注册编号 ${person.reg_no || '未生成'} · 登录账号 ${person.login_account || '未生成'}（内部标识 ${person.subject}）`;
}

function renderEnrollSubjectOptions(keepValue) {
    const sel = document.getElementById('enrollSubjectSelect');
    if (!sel) return;
    const prev = keepValue !== undefined ? String(keepValue) : String(sel.value || '');
    const all = enrollExistingPeople();
    const rawQuery = String(document.getElementById('enrollSubjectSearch')?.value || '');
    const filtered = all.filter(s => enrollSearchMatches(s, rawQuery));
    const current = all.find(s => String(s.subject) === prev) || null;
    const shown = (current && !filtered.includes(current)) ? [current, ...filtered] : filtered;
    let placeholder = '请选择已有人员（姓名 / 注册编号 / 登录账号）';
    if (rawQuery.trim()) {
        placeholder = filtered.length
            ? `匹配 ${filtered.length} 人（共 ${all.length} 人），请选择已有人员`
            : `未找到匹配人员（共 ${all.length} 人），可调整搜索词或切换到「新建人员」`;
    } else if (all.length) {
        placeholder = `请选择已有人员（共 ${all.length} 人，可按姓名/拼音/首字母/编号搜索）`;
    }
    sel.innerHTML = `<option value="">${escHtml(placeholder)}</option>` +
        shown.map(s => `<option value="${escHtml(s.subject)}">${escHtml(enrollPersonLabel(s))}</option>`).join('');
    if (current) sel.value = String(current.subject);
    else sel.value = '';
    updateEnrollSelectedIdentity();
}

function updateEnrollNewNameState() {
    const input = document.getElementById('enrollName');
    const warn = document.getElementById('enrollNameDupWarn');
    const wrap = document.getElementById('enrollCreateNewWrap');
    const cb = document.getElementById('enrollCreateNew');
    if (!input || !warn || !wrap || !cb) return;
    const raw = input.value.trim();
    const dups = raw ? enrollExistingPeople().filter(s =>
        String(s.display_name || s.name || s.subject) === raw || String(s.subject) === raw) : [];
    if (!dups.length) {
        warn.classList.add('d-none');
        warn.innerHTML = '';
        wrap.classList.add('d-none');
        cb.checked = false;
        return;
    }
    wrap.classList.remove('d-none');
    warn.classList.remove('d-none');
    warn.innerHTML = '已存在同名人员：' + dups.map(s =>
        `<button type="button" class="btn btn-link btn-sm p-0 align-baseline enroll-pick-existing" data-subject="${escHtml(s.subject)}">`
        + `${escHtml(s.display_name || s.name || s.subject)}（${escHtml(s.reg_no || '无注册编号')} / ${escHtml(s.login_account || '无登录账号')}）</button>`).join('、')
        + '。请直接点击姓名改为选择已有人员，避免重复建档；确需另建独立档案请勾选下方确认。';
    warn.querySelectorAll('.enroll-pick-existing').forEach(btn => btn.addEventListener('click', () => {
        const mode = document.getElementById('enrollModeExisting');
        if (mode) mode.checked = true;
        syncEnrollPersonMode();
        const sel = document.getElementById('enrollSubjectSelect');
        if (sel) { sel.value = btn.dataset.subject || ''; updateEnrollSelectedIdentity(); updateEnrollRestVisibility(); }
    }));
}

function enrollHasChosenPerson() {
    const mode = document.querySelector('input[name="enrollPersonMode"]:checked')?.value || 'existing';
    if (mode === 'existing') {
        const sel = document.getElementById('enrollSubjectSelect');
        return !!(sel && String(sel.value || '').trim());
    }
    const input = document.getElementById('enrollName');
    return !!(input && String(input.value || '').trim());
}

function updateEnrollRestVisibility() {
    const hasPerson = enrollHasChosenPerson();
    const rest = document.getElementById('enrollRestPanel');
    const hint = document.getElementById('enrollNeedPersonHint');
    if (rest) rest.classList.toggle('d-none', !hasPerson);
    if (hint) hint.classList.toggle('d-none', hasPerson);
    const submit = document.getElementById('enrollSubmit');
    if (submit) submit.disabled = !hasPerson;
    return hasPerson;
}

function syncEnrollPersonMode() {
    const mode = document.querySelector('input[name="enrollPersonMode"]:checked')?.value || 'existing';
    const exBox = document.getElementById('enrollExistingBox');
    const newBox = document.getElementById('enrollNewBox');
    if (exBox) exBox.hidden = mode !== 'existing';
    if (newBox) newBox.hidden = mode !== 'new';
    if (mode === 'existing') renderEnrollSubjectOptions();
    else updateEnrollNewNameState();
    if (document.getElementById('enrollFpSlots')) loadEnrollFpSlotsForCurrentPerson();
    updateEnrollRestVisibility();
}

document.querySelectorAll('input[name="enrollPersonMode"]').forEach(r =>
    r.addEventListener('change', syncEnrollPersonMode));
document.getElementById('enrollSubjectSelect')?.addEventListener('change', () => {
    updateEnrollSelectedIdentity();
    loadEnrollFpSlotsForCurrentPerson();
    updateEnrollRestVisibility();
});
document.getElementById('enrollSubjectSearch')?.addEventListener('input', () => renderEnrollSubjectOptions());
document.getElementById('enrollSubjectSearchClear')?.addEventListener('click', () => {
    const el = document.getElementById('enrollSubjectSearch');
    if (el) { el.value = ''; el.focus(); }
    renderEnrollSubjectOptions();
});
document.getElementById('enrollName')?.addEventListener('input', () => {
    const cb = document.getElementById('enrollCreateNew');
    if (cb) cb.checked = false;
    updateEnrollNewNameState();
    updateEnrollRestVisibility();
});

document.getElementById('enrollModal').addEventListener('hidden.bs.modal', () => {
    stopAllOnline();
    destroySignatureWizard();
    clearEnrollFpCapture();
});
document.getElementById('enrollModal').addEventListener('shown.bs.modal', () => {
    const searchEl = document.getElementById('enrollSubjectSearch');
    if (searchEl) searchEl.value = '';
    syncEnrollPersonMode();
    updateEnrollRestVisibility();
    fetchFingerprintCapability(true);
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
            可以导入现成文件，也可以直接在浏览器/当前 Web 服务所在主机在线录入；灰掉的「在线录入 / 现场采集」表示当前设备、浏览器或服务器不支持。</div>` +
        checked.map(m => {
            const cap = onlineCapability(m);
            const modeName = m === 'fingerprint' ? '现场采集' : '在线录入';
            return `<div class="border rounded p-2 sample-block" data-sample="${m}" data-mode="file">
                <div class="sample-head">
                    <span class="fw-semibold">${sampleTitle(m)} <span class="text-danger">*</span></span>
                    <div class="sample-switch" role="group" aria-label="${escHtml(sampleTitle(m))}注册方式">
                        <button type="button" class="is-active" data-mode="file">导入文件</button>
                        <button type="button" data-mode="online" ${cap.ok ? '' : 'disabled'}
                                title="${escHtml(cap.reason || '')}">${modeName}${cap.ok ? '' : ' · ' + cap.label}</button>
                    </div>
                </div>
                ${m === 'fingerprint' ? enrollFpHandHtml() : ''}
                <div class="sample-pane" data-pane="file">
                    <input class="form-control form-control-sm sample-input" type="file"
                           data-modality="${m}" accept="${SAMPLE_ACCEPT[m] || 'image/*'}">
                    <div class="online-hint">${SAMPLE_HINT[m] || '样本文件'}</div>
                </div>
                ${onlinePaneHtml(m, cap)}
            </div>`;
        }).join('');
    box.querySelectorAll('.sample-block').forEach(initSampleBlock);
    if (checked.includes('fingerprint')) {
        fetchFingerprintCapability();
        loadEnrollFpSlotsForCurrentPerson();
    }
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
        const preferred = ['face', 'voice_challenge', 'signature'].find(k => enrolled.has(k));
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

async function postEnroll(form) {
    return fetch('/api/features/enroll', {method: 'POST', body: form});
}

document.getElementById('enrollSubmit').addEventListener('click', async () => {
    const personMode = document.querySelector('input[name="enrollPersonMode"]:checked')?.value || 'existing';
    const subjectSelect = document.getElementById('enrollSubjectSelect');
    const createNewCb = document.getElementById('enrollCreateNew');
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
    if (personMode === 'existing') {
        if (!subjectSelect || !subjectSelect.value) return show('alert-warning', '请选择已有人员，或切换到「新建人员」');
    } else {
        if (!name) return show('alert-warning', '请填写姓名');
        const dups = enrollExistingPeople().filter(s =>
            String(s.display_name || s.name || s.subject) === name || String(s.subject) === name);
        if (dups.length && !(createNewCb && createNewCb.checked)) {
            const who = dups.map(s => `${s.display_name || s.name || s.subject}（${s.reg_no || '无注册编号'} / ${s.login_account || '无登录账号'}）`).join('、');
            return show('alert-warning', `已存在同名人员：${who}。请切换到「选择已有人员」直接选人；如确需另建独立档案，请勾选「我确认新建同名独立档案」`);
        }
    }
    if (!checked.length) return show('alert-warning', '至少选择一个特征');
    if (adminChecked && !adminKeys.length) return show('alert-warning', '管理员至少选择一种登录钥匙');
    if (adminChecked && document.getElementById('enrollListType').value === 'black') {
        return show('alert-warning', '黑名单人员不能设为管理员');
    }
    const missingInfo = missingRequiredInfo();
    if (missingInfo) return show('alert-warning', `请填写必填项：${missingInfo}`);
    const form = new FormData();
    if (personMode === 'existing') {
        const picked = enrollExistingPeople().find(s => String(s.subject) === String(subjectSelect.value));
        form.append('name', picked ? (picked.display_name || picked.name || picked.subject) : subjectSelect.value);
        form.append('subject', subjectSelect.value);
    } else {
        form.append('name', name);
        if (createNewCb?.checked) form.append('create_new', '1');
    }
    form.append('device_ids', JSON.stringify(devices.length ? devices : ['admin']));
    form.append('groups', JSON.stringify(groups));
    form.append('list_type', document.getElementById('enrollListType').value);
    form.append('is_admin', adminChecked ? '1' : '0');
    form.append('admin_modalities', JSON.stringify(adminKeys));
    form.append('info_template', JSON.stringify(infoTemplate));
    form.append('modalities', JSON.stringify(checked));
    if (checked.includes('fingerprint')) {
        const fpSlotEl = document.getElementById('enrollFpSlot');
        form.append('finger_slot', (fpSlotEl && fpSlotEl.value) || 'right_thumb');
    }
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
                return show('alert-warning', m === 'fingerprint'
                    ? '请先点击「按压采集指纹」完成现场采集，或切换到「导入文件」'
                    : `请先完成「${sampleTitle(m)}」的在线采集`);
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
            const okNames = [...new Set(data.saved.map(s => (SPEC_MAP[s.modality]?.label || s.modality) +
                (s.finger_slot_label ? `（${s.finger_slot_label}）` : '')))].join('、');
            const failText = (data.failed || []).map(f =>
                `${SPEC_MAP[f.modality]?.label || f.modality}${f.device_id ? '(' + f.device_id + ')' : ''}：${f.reason}`).join('；');
            show(data.failed && data.failed.length ? 'alert-warning' : 'alert-success',
                 `已保存：${okNames}` + (failText ? `。未通过：${failText}` : '。') +
                 (data.reg_no ? ` 注册编号 ${data.reg_no}，登录账号 ${data.login_account || '—'}（${data.display_name || ''}）` : ''));
            if (typeof window.refreshSubjectsPartial === 'function') window.refreshSubjectsPartial();
            setTimeout(() => {
                const em = document.getElementById('enrollModal');
                if (em && window.bootstrap) {
                    const inst = bootstrap.Modal.getInstance(em);
                    if (inst) inst.hide();
                }
            }, 1500);
        } else {
            show('alert-danger', data.message || ('没有特征通过校验：' + (data.failed || []).map(f => f.reason).join('；')));
        }
    } catch (e) {
        show('alert-danger', '提交失败：' + e.message);
    } finally {
        btn.disabled = false;
        updateEnrollRestVisibility();
    }
});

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
    const ow = document.getElementById('importOverwriteChk');
    if (ow && ow.checked) form.append('overwrite', '1');
    try {
        const resp = await fetch('/api/features/import', {method: 'POST', body: form});
        let data;
        try { data = await resp.json(); } catch (_) { data = {ok: false, message: '服务器返回非 JSON 响应（HTTP ' + resp.status + '）'}; }
        const failed = (data.failed || []).map(f => `${f.name || ''}/${f.modality || ''}：${f.reason}`);
        const ignored = (data.ignored || []).map(f => `${f.name || ''}：${f.reason}`);
        const success = data.success_names || [];
        box.className = 'alert ' + (data.ok ? (failed.length ? 'alert-warning' : 'alert-success') : 'alert-danger') + ' mb-3';
        box.innerHTML = `<div class="fw-semibold mb-1">${escHtml(data.message || '导入完成')}</div>
            ${success.length ? `<div class="small mb-1">成功名单：${success.map(n => `<span class="badge text-bg-success me-1">${escHtml(n)}</span>`).join('')}</div>` : ''}
            ${failed.length ? `<details class="small"><summary class="text-danger">失败 ${failed.length} 条</summary><ul class="mb-0 mt-1">${failed.map(x => `<li>${escHtml(x)}</li>`).join('')}</ul></details>` : ''}
            ${ignored.length ? `<details class="small mt-1"><summary class="text-secondary">忽略 ${ignored.length} 个内容</summary><ul class="mb-0 mt-1">${ignored.map(x => `<li>${escHtml(x)}</li>`).join('')}</ul></details>` : ''}`;
        if (data.ok) setTimeout(() => { if (typeof window.refreshSubjectsPartial === 'function') window.refreshSubjectsPartial(); }, 400);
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


// ---------------------------------------------------------------------------
// 精细特征管理：详情操作 / 精确删除 / 样本版本 / NFC 范围 / 管理员密码 / 批量勾选与导出（全部局部重绘，不整页刷新）
// ---------------------------------------------------------------------------
(function () {
    'use strict';
    const CURRENT_USER = __J_31269337('p5') || '';
    const SELECTED_SUBJECTS = new Set();
    const CHANNEL_NAMES = {mouse: '鼠标', touchpad: '触控板', touch: '触屏', pen: '手写笔', default: '默认通道'};
    const GROUP_NAMES = {all: '全部', attendance: '考勤', access: '门禁', 'attendance,access': '考勤+门禁', 'access,attendance': '考勤+门禁'};
    const MOD_LABEL_CN = {face: '人脸', voiceprint: '声纹', voice_challenge: '声纹口令', signature: '签名', nfc: 'NFC',
                          fingerprint: '指纹', palmprint: '掌纹', vein: '指静脉', iris: '虹膜', retina: '视网膜', gait: '步态'};
    let currentDetailSubject = '';
    let currentDetailData = null;
    let detailReqSeq = 0;
    let refreshSeq = 0;
    let detailModalEl = null;

    function detailModal() {
        if (!detailModalEl) detailModalEl = document.getElementById('featureDetailModal');
        return detailModalEl;
    }

    async function fetchJson(url, payload, method) {
        const opts = {method: method || 'POST', credentials: 'same-origin',
                      headers: {'Content-Type': 'application/json'}};
        if (opts.method !== 'GET') opts.body = JSON.stringify(payload || {});
        const resp = await fetch(url, opts);
        const text = await resp.text();
        let data = null;
        try { data = JSON.parse(text); } catch (_) { data = null; }
        if (!data || typeof data !== 'object') {
            data = {ok: false, message: '服务器返回异常响应（HTTP ' + resp.status + '）'};
        }
        if (data.ok === undefined) data.ok = resp.ok;
        return {status: resp.status, data};
    }

    function fmtTime(ts) {
        const n = Number(ts || 0);
        if (!n) return '—';
        try { return new Date(n * 1000).toLocaleString('zh-CN', {hour12: false}); } catch (_) { return String(ts); }
    }

    function modLabelCN(key) {
        return (SPEC_MAP[key] && SPEC_MAP[key].label) || MOD_LABEL_CN[key] || key;
    }

    // -----------------------------------------------------------------------
    // 列表行渲染与局部刷新（保留筛选条件、搜索词、滚动位置与有效勾选状态）
    // -----------------------------------------------------------------------
    function buildSubjectRowHtml(s) {
        const name = String(s.subject || '');
        const disp = String(s.name || s.display_name || name);
        const regNo = String(s.reg_no || '');
        const loginAcc = String(s.login_account || '');
        const selChecked = SELECTED_SUBJECTS.has(name) && s.can_select;
        const groupsRaw = String(s.groups || 'all');
        const groupsAttr = groupsRaw || 'all';
        const devs = Array.isArray(s.devices) ? s.devices : [];
        const devsAttr = devs.join('|');
        const mKeys = Array.isArray(s.modality_keys) ? s.modality_keys.join('|') : '';
        const roleAttr = s.is_super ? 'super' : (s.is_admin ? 'admin' : 'user');
        const searchAttr = [disp, regNo, loginAcc, name, s.pinyin || '', s.pinyin_initials || ''].join(' ').toLowerCase();
        let avatar = `<div class="rounded-circle bg-secondary d-flex justify-content-center align-items-center" style="width:50px;height:50px;color:#fff;"><i class="fas fa-user"></i></div>`;
        if (s.has_image && s.face_image_device) {
            const src = '/face_image/' + encodeURIComponent(name) + '?device_id=' + encodeURIComponent(s.face_image_device);
            avatar = `<img src="${escHtml(src)}" alt="${escHtml(disp)}" width="50" height="50" class="rounded-circle">`;
        }
        const chips = (Array.isArray(s.modalities) ? s.modalities : []).map(m => {
            const mk = m.modality;
            const label = modLabelCN(mk);
            const q = (m.quality != null) ? `<span class="text-muted">${Number(m.quality).toFixed(2)}</span>` : '';
            const delA = (s.can_manage || name === CURRENT_USER)
                ? `<a href="#" class="text-danger ms-1 feature-del" title="删除该模态（多来源可选精确删单设备或打开详情）">&times;</a>` : '';
            const devsTitle = (m.devices && m.devices.length ? m.devices.join('、') : (m.device_id || ''));
            return `<span class="badge rounded-pill text-bg-light border me-1 mb-1 feature-chip" data-subject="${escHtml(name)}" data-modality="${escHtml(mk)}" data-device="${escHtml(m.device_id || '')}" title="${escHtml(devsTitle + (m.quality ? ' · 质量 ' + Number(m.quality).toFixed(3) : ''))}">${escHtml(label)} ${q}${delA}</span>`;
        }).join('');
        const nfcChip = s.nfc_count
            ? `<span class="badge rounded-pill text-bg-warning text-dark border me-1 mb-1 feature-detail" role="button" data-subject="${escHtml(name)}" title="已绑定 NFC 卡，点击查看范围、解绑或绑定新卡">NFC ${s.nfc_count}</span>` : '';
        const devBadges = devs.length ? devs.map(d => `<span class="badge bg-info me-1">${escHtml(d)}</span>`).join('') : '<span class="text-muted">—</span>';
        let grpHtml;
        if (groupsRaw === 'all' || !groupsRaw) grpHtml = '<span class="badge bg-info">全部</span>';
        else grpHtml = groupsRaw.split(',').filter(Boolean).map(g =>
            `<span class="badge ${g === 'attendance' ? 'bg-primary' : 'bg-success'}">${escHtml(g === 'attendance' ? '考勤' : (g === 'access' ? '门禁' : g))}</span>`).join('');
        const listHtml = s.list_type === 'black'
            ? '<span class="badge bg-dark">黑名单</span>' : '<span class="badge bg-light text-dark">白名单</span>';
        const roleHtml = s.is_super ? '<span class="badge bg-dark"><i class="fas fa-key"></i> 内置管理员</span>'
            : (s.is_admin ? '<span class="badge bg-success"><i class="fas fa-user-shield"></i> 云端管理员</span>'
                          : '<span class="badge bg-secondary">普通人员</span>');
        const pwdBadge = s.has_password ? '<span class="badge text-bg-success ms-1" title="已设置后台登录密码">密</span>' : '';
        const delDisabled = !s.can_manage ? 'disabled title="不能操作内置管理员、同级管理员或自己"' : '';
        const cbAttr = s.can_select ? '' : 'disabled title="无权勾选该人员"';
        return `<tr class="subject-row" data-subject="${escHtml(name)}" data-groups="${escHtml(groupsAttr)}" data-devices="${escHtml(devsAttr)}" data-modalities="${escHtml(mKeys)}" data-list="${escHtml(s.list_type || 'white')}" data-role="${roleAttr}" data-search="${escHtml(searchAttr)}">
            <td><input class="form-check-input subject-select-cb" type="checkbox" data-subject="${escHtml(name)}" ${selChecked ? 'checked' : ''} ${cbAttr}></td>
            <td>${avatar}</td>
            <td>${escHtml(disp)}${pwdBadge}${name === 'admin' ? '' : `<div class="small text-muted font-monospace">${escHtml(regNo || '—')}${loginAcc ? ' · ' + escHtml(loginAcc) : ''}</div>`}</td>
            <td>${chips}${nfcChip}</td>
            <td class="small">${devBadges}</td>
            <td>${grpHtml}</td>
            <td>${listHtml}</td>
            <td><button class="btn btn-sm btn-info feature-detail" data-subject="${escHtml(name)}"><i class="fas fa-info-circle"></i> 详情</button></td>
            <td>${roleHtml}</td>
            <td><button class="btn btn-sm btn-danger delete-subject" data-subject="${escHtml(name)}" ${delDisabled}>删除</button></td>
        </tr>`;
    }

    async function refreshSubjectsPartial() {
        const mySeq = ++refreshSeq;
        const scroller = document.querySelector('#subjectTable')?.closest('.table-responsive');
        const winY = window.scrollY || document.documentElement.scrollTop || 0;
        const scTop = scroller ? scroller.scrollTop : 0;
        try {
            const resp = await fetch('/api/features/subjects', {method: 'GET', credentials: 'same-origin'});
            const data = await resp.json();
            if (mySeq !== refreshSeq || !data || !data.ok || !Array.isArray(data.data)) return false;
            const fresh = data.data;
            const valid = new Map(fresh.map(s => [String(s.subject), s]));
            [...SELECTED_SUBJECTS].forEach(nm => {
                const s = valid.get(nm);
                if (!s || !s.can_select) SELECTED_SUBJECTS.delete(nm);
            });
            SUBJECTS.splice(0, SUBJECTS.length, ...fresh);
            if (typeof renderEnrollSubjectOptions === 'function') renderEnrollSubjectOptions();
            const table = document.getElementById('subjectTable');
            const tbody = table ? table.querySelector('tbody') : null;
            if (!tbody) return false;
            tbody.innerHTML = fresh.map(buildSubjectRowHtml).join('') +
                `<tr id="emptyRow"${fresh.length ? ' class="d-none"' : ''}><td colspan="10" class="text-center text-muted py-4">还没有注册任何特征</td></tr>` +
                `<tr id="noMatchRow" class="d-none"><td colspan="10" class="text-center text-muted py-4">没有符合筛选条件的人员</td></tr>`;
            buildFilters();
            applyFilters();
            window.scrollTo(0, winY);
            if (scroller) scroller.scrollTop = scTop;
            return true;
        } catch (e) {
            console.warn('局部刷新人员列表失败：', e);
            return false;
        }
    }
    window.refreshSubjectsPartial = refreshSubjectsPartial;

    // -----------------------------------------------------------------------
    // 批量勾选栏
    // -----------------------------------------------------------------------
    function syncBatchSelectionUI() {
        const cntEl = document.getElementById('batchSelectedCount');
        if (cntEl) cntEl.textContent = String(SELECTED_SUBJECTS.size);
        document.querySelectorAll('.subject-select-cb').forEach(cb => {
            cb.checked = SELECTED_SUBJECTS.has(cb.dataset.subject);
        });
        const allBox = document.getElementById('selectAllSubjects');
        if (allBox) {
            const visCbs = [...document.querySelectorAll('.subject-row:not(.d-none) .subject-select-cb:not(:disabled)')];
            const checkedN = visCbs.filter(cb => cb.checked).length;
            allBox.checked = visCbs.length > 0 && checkedN === visCbs.length;
            allBox.indeterminate = checkedN > 0 && checkedN < visCbs.length;
        }
    }
    window.__syncBatchSelectionUI = syncBatchSelectionUI;

    function renderBatchScopeDevices() {
        const box = document.getElementById('batchScopeDevicesBox');
        if (!box) return;
        const devs = [];
        const seen = new Set();
        (ALL_DEVICES || []).forEach(d => {
            const id = String(d || '').trim();
            if (id && id !== 'admin' && !seen.has(id)) { seen.add(id); devs.push(id); }
        });
        devs.push('WEB');
        box.innerHTML = '<div class="text-muted mb-1">勾选目标设备（选择「指定设备使用」时生效；非 Web 边缘核验按发生设备判定）：</div>' +
            devs.map(d => `<label class="form-check form-check-inline mb-1">
                <input class="form-check-input batch-scope-dev-cb" type="checkbox" value="${escHtml(d)}">
                <span class="form-check-label">${escHtml(d === 'WEB' ? 'WEB（Web 后台登录）' : d)}</span>
            </label>`).join('');
    }

    function showBatchResult(cls, html) {
        const box = document.getElementById('batchResult');
        if (!box) return;
        box.className = 'alert mt-2 mb-0 ' + cls;
        box.innerHTML = html;
    }

    async function runBatchOperation(act, triggerBtn) {
        const subjects = [...SELECTED_SUBJECTS];
        if (!subjects.length) { alert('请先勾选要操作的人员'); return; }
        const payload = {action: act, subjects};
        let confirmText = '';
        if (act === 'delete_modality') {
            const mod = document.getElementById('batchModality').value;
            const ch = document.getElementById('batchChannel').value;
            payload.modality = mod;
            if (mod === 'signature' && ch) {
                payload.channels = [ch];
                confirmText = `将对 ${subjects.length} 人批量删除「签名·${CHANNEL_NAMES[ch] || ch}通道」？\n仅删该输入通道，其余通道与其他模态保留。`;
            } else {
                confirmText = `将对 ${subjects.length} 人批量删除「${modLabelCN(mod)}」全部来源的特征？\n若某人删后将无任何可用登录方式，该项会单独失败并给出原因，不影响其他人。`;
            }
        } else if (act === 'delete_subjects') {
            confirmText = `⚠ 将对 ${subjects.length} 人执行整人删除（清空全部生物特征模板、样本版本、NFC 绑定、管理员角色、密码哈希与底图）！\n内置超管、本人和同级管理员会被后端拒绝。确定继续？`;
        } else if (act === 'set_groups') {
            const g = document.getElementById('batchGroupsSel').value;
            payload.groups = g;
            confirmText = `将 ${subjects.length} 人的业务分组改为「${GROUP_NAMES[g] || g}」？`;
        } else if (act === 'set_list_type') {
            const lt = document.getElementById('batchListSel').value;
            payload.list_type = lt;
            confirmText = lt === 'black'
                ? `将 ${subjects.length} 人改为「黑名单」？管理员被加入黑名单会立即撤销管理员资格、物理删除登录密码并强制下线！`
                : `将 ${subjects.length} 人改为「白名单」？`;
        } else if (act === 'set_scope') {
            const sc = document.getElementById('batchScopeSel').value;
            const mod = document.getElementById('batchScopeModality').value;
            payload.device_scope = sc;
            payload.modality = mod;
            if (sc === 'devices') {
                const bound = [...document.querySelectorAll('.batch-scope-dev-cb:checked')].map(c => c.value);
                if (!bound.length) { alert('选择「指定设备使用」时请至少勾选一个目标设备'); return; }
                payload.bound_devices = bound;
                confirmText = `将 ${subjects.length} 人的「${modLabelCN(mod)}」改为指定设备使用：${bound.join('、')}？`;
            } else {
                payload.bound_devices = [];
                confirmText = `将 ${subjects.length} 人的「${modLabelCN(mod)}」改为「全局使用」？`;
            }
        }
        if (!confirm(confirmText || `确认执行批量操作 ${act}（共 ${subjects.length} 人）？`)) return;
        if (triggerBtn) { triggerBtn.disabled = true; triggerBtn.dataset.busy = '1'; }
        showBatchResult('alert-info', '正在逐项执行批量操作（成功项独立提交，部分失败不拖死其他项）…');
        try {
            const {data} = await fetchJson('/api/features/batch', payload);
            const results = Array.isArray(data.results) ? data.results : [];
            const fails = results.filter(r => !r.ok);
            const oks = results.filter(r => r.ok);
            let html = `<div class="fw-semibold">${escHtml(data.message || (data.ok ? '批量操作完成' : '批量操作未全部成功'))}</div>`;
            if (results.length) {
                html += `<div class="small mt-1">成功 ${oks.length} 项，失败 ${fails.length} 项</div>`;
            }
            if (fails.length) {
                html += `<details class="small mt-1" open><summary class="text-danger">查看失败明细（${fails.length}）</summary><ul class="mb-0 mt-1">` +
                    fails.map(r => `<li>${escHtml(r.subject)}：${escHtml(r.message || '失败')}</li>`).join('') + '</ul></details>';
            }
            showBatchResult(!data.ok && !oks.length ? 'alert-danger' : (fails.length ? 'alert-warning' : 'alert-success'), html);
            await refreshSubjectsPartial();
        } catch (e) {
            showBatchResult('alert-danger', '批量请求失败：' + escHtml((e && e.message) || String(e)));
        } finally {
            if (triggerBtn) { triggerBtn.disabled = false; delete triggerBtn.dataset.busy; }
        }
    }

    async function runBatchExport(triggerBtn) {
        const subjects = [...SELECTED_SUBJECTS];
        if (!subjects.length) { alert('请先勾选要导出的人员'); return; }
        if (triggerBtn) { triggerBtn.disabled = true; triggerBtn.dataset.busy = '1'; }
        try {
            const resp = await fetch('/api/features/export', {
                method: 'POST', credentials: 'same-origin',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({subjects})
            });
            const ct = String(resp.headers.get('Content-Type') || '');
            if (resp.ok && (ct.includes('zip') || ct.includes('octet-stream'))) {
                const blob = await resp.blob();
                const url = URL.createObjectURL(blob);
                const a = document.createElement('a');
                const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
                a.href = url;
                a.download = `features_export_${stamp}.zip`;
                document.body.appendChild(a);
                a.click();
                a.remove();
                setTimeout(() => URL.revokeObjectURL(url), 5000);
                showBatchResult('alert-success', `已导出 ${subjects.length} 人特征压缩包（不含 NFC 扇区密钥、完整卡号敏感字段与密码哈希）。`);
            } else {
                let msg = '导出失败（HTTP ' + resp.status + '）';
                try { const d = await resp.json(); if (d && d.message) msg = d.message; } catch (_) { /* ignore */ }
                showBatchResult('alert-danger', escHtml(msg));
            }
        } catch (e) {
            showBatchResult('alert-danger', '导出异常：' + escHtml((e && e.message) || String(e)));
        } finally {
            if (triggerBtn) { triggerBtn.disabled = false; delete triggerBtn.dataset.busy; }
        }
    }

    // -----------------------------------------------------------------------
    // 详情弹窗：从后端拉实时详情并渲染可交互面板
    // -----------------------------------------------------------------------
    function devOptionsHtml(availableDevices, selectedList, includeWeb) {
        const selected = new Set((selectedList || []).map(String));
        const out = [];
        const seen = new Set();
        (availableDevices || []).forEach(item => {
            const id = typeof item === 'string' ? item : String((item && (item.device_id || item.id)) || '');
            const label = typeof item === 'string' ? item : String((item && (item.label || item.name)) || id);
            if (!id || id === 'admin' || seen.has(id)) return;
            if (!includeWeb && id.toUpperCase() === 'WEB') return;
            seen.add(id);
            const lab = (!includeWeb || id.toUpperCase() !== 'WEB') ? label : (label.includes('WEB') ? label : `WEB（Web 后台登录）`);
            out.push(`<label class="form-check form-check-inline mb-1">
                <input class="form-check-input scope-dev-cb" type="checkbox" value="${escHtml(id)}" ${selected.has(id) ? 'checked' : ''}>
                <span class="form-check-label">${escHtml(lab)}</span>
            </label>`);
        });
        if (includeWeb && !seen.has('WEB')) {
            out.unshift(`<label class="form-check form-check-inline mb-1">
                <input class="form-check-input scope-dev-cb" type="checkbox" value="WEB" ${selected.has('WEB') ? 'checked' : ''}>
                <span class="form-check-label">WEB（Web 后台登录）</span>
            </label>`);
        }
        return out.join('') || '<span class="text-muted">暂无可选设备（可先选「全局使用」）</span>';
    }

    function renderDetailInto(detail) {
        const body = document.getElementById('featureDetailBody');
        const subject = String(detail.subject || '');
        const row = SUBJECTS.find(s => s.subject === subject) || {
            subject, devices: [...new Set((detail.features || []).map(f => f.device_id).filter(Boolean))],
            groups: (detail.groups && detail.groups.length) ? detail.groups.join(',') : 'all',
            list_type: detail.list_type || 'white', modalities: []
        };
        const canRowManage = row.can_manage !== undefined ? row.can_manage : (subject !== 'admin');
        const dispName = String(detail.display_name || detail.name || row.name || row.display_name || subject);
        const regNo = String(detail.reg_no || row.reg_no || '');
        const loginAcc = String(detail.login_account || row.login_account || '');
        const perms = detail.permissions || {};
        const roleText = detail.is_builtin_admin ? '内置管理员（唯一）' : (detail.is_admin ? '云端管理员' : '普通人员');
        const keys = detail.is_admin
            ? ((detail.login_modalities || []).map(k => ADMIN_KEY_LABELS[k] || k).join('、') || '—')
            : '—';
        const deviceText = (detail.face_mirror_devices && detail.face_mirror_devices.length ? detail.face_mirror_devices : row.devices || []).join('、') || '—';
        const grpLabel = (detail.groups && detail.groups.length) ? detail.groups.map(g => GROUP_NAMES[g] || g).join('、') : '全部';

        // 业务信息模板（沿用列表数据的已转义结构）
        const sections = row.info_sections || [];
        const infoHtml = sections.length ? sections.map(sec => {
            const badgeClass = sec.status === '已填写' ? 'text-bg-success' : 'text-bg-warning';
            let trs = '';
            for (let i = 0; i < sec.fields.length; i += 2) {
                const a = sec.fields[i], b = sec.fields[i + 1];
                trs += `<tr><th class="text-secondary fw-normal" style="width:18%">${escHtml(a.label)}</th>
                    <td style="width:32%">${a.value ? escHtml(a.value) : '—'}</td>
                    <th class="text-secondary fw-normal" style="width:18%">${b ? escHtml(b.label) : ''}</th>
                    <td style="width:32%">${b ? (b.value ? escHtml(b.value) : '—') : '—'}</td></tr>`;
            }
            return `<div class="mb-2">
                <div class="d-flex align-items-center gap-2 mb-1">
                    <span class="fw-semibold small">${escHtml(sec.label)}</span>
                    <span class="badge ${badgeClass}">${escHtml(sec.status)}</span>
                </div>
                <table class="table table-sm table-bordered mb-0"><tbody>${trs}</tbody></table>
            </div>`;
        }).join('') : '<span class="text-muted small">—</span>';

        // 管理员角色与钥匙（仅内置超管可操作他人角色）
        let adminBlockHtml = '';
        if (perms.can_manage_role) {
            const curKeys = new Set(detail.login_modalities || []);
            adminBlockHtml = `<div class="card border-warning mb-3">
                <div class="card-body py-2">
                    <div class="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-2">
                        <span class="fw-semibold small text-warning-emphasis"><i class="fas fa-user-shield me-1"></i>管理员角色与后台登录钥匙</span>
                        <div class="d-flex gap-2">
                            ${detail.is_admin ? `<button type="button" class="btn btn-outline-danger btn-sm" data-fact="revoke_admin">撤销管理员</button>` : ''}
                            <button type="button" class="btn btn-outline-success btn-sm" data-fact="grant_admin">${detail.is_admin ? '保存角色授权' : '授予管理员'}</button>
                        </div>
                    </div>
                    <div class="small mb-1">后台登录钥匙（可多选；不含自由朗读声纹与 NFC）：</div>
                    <div class="d-flex flex-wrap gap-3">
                        ${['face', 'voice_challenge', 'signature'].map(k => `<label class="form-check">
                            <input class="form-check-input detail-key-cb" type="checkbox" value="${k}" ${curKeys.has(k) ? 'checked' : ''}>
                            <span class="form-check-label">${ADMIN_KEY_LABELS[k]}</span>
                        </label>`).join('')}
                    </div>
                    <div class="d-flex align-items-center gap-2 mt-2">
                        <button type="button" class="btn btn-primary btn-sm" data-fact="save_keys">保存登录钥匙</button>
                        <span class="text-muted small">在职保存钥匙或角色授权不清除密码；撤销管理员/拉黑/转非管理员会立即物理删除密码、递增会话代次强制下线，重授后旧密码绝不恢复。至少保留一种可核验登录方式。</span>
                    </div>
                </div>
            </div>`;
        }

        // 唯一身份：注册编号不可改，登录账号仅超管可改
        let identityBlockHtml = '';
        if (subject !== 'admin') {
            identityBlockHtml = `<div class="card border-info-subtle mb-3">
                <div class="card-body py-2">
                    <div class="fw-semibold small mb-2"><i class="fas fa-id-card me-1"></i>唯一身份（云边同步）</div>
                    <div class="d-flex flex-wrap align-items-center gap-2 mb-2">
                        <span class="small text-muted">注册编号</span>
                        <code class="px-2 py-1 bg-light border rounded">${escHtml(regNo || '—')}</code>
                        <span class="small text-muted">不可修改，用于注册编号模式登录</span>
                    </div>
                    <div class="d-flex flex-wrap align-items-center gap-2">
                        <span class="small text-muted">登录账号</span>
                        <input class="form-control form-control-sm font-monospace" id="detailLoginAccountInput" style="max-width:200px" value="${escHtml(loginAcc)}" ${CURRENT_USER === 'admin' ? '' : 'disabled'}>
                        ${CURRENT_USER === 'admin' ? '<button type="button" class="btn btn-outline-primary btn-sm" data-fact="save_login_account">保存登录账号</button>' : ''}
                    </div>
                    <div class="form-text">登录账号为随机字母+数字，仅内置超管 admin 可修改；密码登录时系统按顶部全局开关二选一（注册编号 / 登录账号），另一种立即失效。</div>
                </div>
            </div>`;
        }

        // 密码面板（仅本人或超管且目标为管理员）
        let pwdBlockHtml = '';
        if (perms.can_set_password) {
            pwdBlockHtml = `<div class="card border-primary-subtle mb-3">
                <div class="card-body py-2">
                    <div class="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-2">
                        <span class="fw-semibold small"><i class="fas fa-key me-1"></i>后台登录密码（仅管理员可用）</span>
                        <span class="badge ${detail.has_password ? 'text-bg-success' : 'text-bg-secondary'}">${detail.has_password ? '已设置密码' : '未设置密码'}</span>
                    </div>
                    <div class="d-flex flex-wrap align-items-center gap-2">
                        <input type="password" class="form-control form-control-sm" id="detailPwdInput" style="max-width:280px" placeholder="8~128位，含字母和数字，首尾无空格" autocomplete="new-password">
                        <button type="button" class="btn btn-primary btn-sm" data-fact="set_password">设置 / 重置密码</button>
                        ${detail.has_password ? `<button type="button" class="btn btn-outline-danger btn-sm" data-fact="clear_password">清空密码</button>` : ''}
                    </div>
                    <div class="form-text">登录页「密码」页输入当前启用的登录标识（注册编号或登录账号，同一时间仅一种有效）+ 密码登录；内置超管固定用 admin。改密或清密后其他已登录会话立即失效。</div>
                </div>
            </div>`;
        } else if (detail.is_admin) {
            pwdBlockHtml = `<div class="text-muted small mb-3"><i class="fas fa-circle-info me-1"></i>密码登录仅对管理员开放；密码状态：${detail.has_password ? '已设置' : '未设置'}（改密需本人或内置 admin 操作）。</div>`;
        }

        // 全局归属与名单
        const curG = (detail.groups && detail.groups.length) ? detail.groups.slice().sort().join(',') : 'all';
        const gOpts = [['all', '全部'], ['attendance', '考勤'], ['access', '门禁'], ['attendance,access', '考勤+门禁']]
            .map(([v, l]) => `<option value="${v}" ${curG === v || (v === 'attendance,access' && curG === 'access,attendance') ? 'selected' : ''}>${l}</option>`).join('');
        const curLt = detail.list_type === 'black' ? 'black' : 'white';
        const ownershipHtml = `<div class="card mb-3">
            <div class="card-body py-2">
                <div class="fw-semibold small mb-2"><i class="fas fa-users-gear me-1"></i>归属与名单（全局同步到边缘）</div>
                <div class="d-flex flex-wrap align-items-center gap-2">
                    <span class="small text-muted">分组</span>
                    <select class="form-select form-select-sm w-auto" id="detailGroupsSel">${gOpts}</select>
                    <span class="small text-muted">名单</span>
                    <select class="form-select form-select-sm w-auto" id="detailListSel">
                        <option value="white" ${curLt === 'white' ? 'selected' : ''}>白名单</option>
                        <option value="black" ${curLt === 'black' ? 'selected' : ''}>黑名单</option>
                    </select>
                    <button type="button" class="btn btn-outline-primary btn-sm" data-fact="save_ownership">保存归属与名单</button>
                    ${detail.is_blacklisted ? '<span class="badge bg-dark">当前已列入黑名单（现场拒绝通行/开锁）</span>' : ''}
                </div>
                <div class="form-text">本人不可自行修改本人的分组、名单类型或角色；管理员改黑名单会立即撤销该人管理员权限并清空密码。修改实时写入云边同步队列。</div>
            </div>
        </div>`;

        // 逐项特征精细操作
        const feats = Array.isArray(detail.features) ? detail.features : [];
        const featHtml = feats.length ? feats.map((f, idx) => {
            const isNfc = f.store_modality === 'nfc' || f.modality === 'nfc' || f.modality === 'nfc';
            const isSig = (f.store_modality || f.modality) === 'signature';
            const smod = String(f.store_modality || f.modality || '');
            const fdev = String(f.device_id || '');
            const label = f.label || modLabelCN(smod);
            const scope = f.device_scope === 'devices' ? 'devices' : 'global';
            const itemKey = `fk_${idx}`;
            let badges = '';
            if (f.quality) badges += `<span class="badge text-bg-light border ms-1">质量 ${Number(f.quality).toFixed(3)}</span>`;
            if (f.orphan) badges += '<span class="badge text-bg-warning text-dark ms-1">仅样本存档</span>';
            if (smod === 'voiceprint' && f.is_v2_voice === false) badges += '<span class="badge text-bg-warning text-dark ms-1" title="数字口令模板需重新录入">旧版模板·不支持口令登录</span>';

            let chHtml = '';
            if (isSig && Array.isArray(f.channel_labels) && f.channel_labels.length) {
                chHtml = `<div class="mt-2 d-flex flex-wrap align-items-center gap-2">
                    <span class="small text-muted">签名通道：</span>` +
                    f.channel_labels.map(c => `<span class="badge text-bg-secondary">
                        ${escHtml(c.label || CHANNEL_NAMES[c.key] || c.key)}
                        ${!f.orphan ? `<button type="button" class="btn btn-link btn-sm p-0 ms-1 text-white text-decoration-none" data-fact="del_channel" data-mod="signature" data-dev="${escHtml(fdev)}" data-channel="${escHtml(c.key)}" title="只删此输入通道，保留其他通道">&times;</button>` : ''}
                    </span>`).join('') +
                    `<span class="text-muted small">删光最后一个通道才会删除签名模板</span></div>`;
            }

            let scopeHtml = '';
            if (!f.orphan && !isNfc) {
                scopeHtml = `<div class="border rounded p-2 mt-2 bg-white" data-scope-box="${itemKey}">
                    <div class="d-flex flex-wrap align-items-center gap-2 mb-1">
                        <span class="small text-muted">使用范围</span>
                        <select class="form-select form-select-sm w-auto scope-sel" data-scope-target="${itemKey}">
                            <option value="global" ${scope === 'global' ? 'selected' : ''}>全局使用</option>
                            <option value="devices" ${scope === 'devices' ? 'selected' : ''}>指定设备 / 多设备使用</option>
                        </select>
                        <button type="button" class="btn btn-outline-primary btn-sm" data-fact="save_scope" data-mod="${escHtml(smod)}" data-scope-key="${itemKey}">保存范围</button>
                    </div>
                    <div class="scope-dev-wrap small ${scope === 'global' ? 'd-none' : ''}" data-scope-wrap="${itemKey}">
                        ${devOptionsHtml(detail.available_devices, f.bound_devices || [], true)}
                    </div>
                    <div class="form-text">当前：${escHtml(f.scope_label || (scope === 'global' ? '全局' : '指定设备'))}。非 Web 终端按发生设备核验；「WEB」控制是否允许在 Web 后台登录。修改对该模态的全部来源行生效。</div>
                </div>`;
            } else if (isNfc && !f.orphan) {
                const nc = f.nfc_card || {};
                const nScope = nc.device_scope === 'devices' ? 'devices' : (f.device_scope === 'devices' ? 'devices' : 'global');
                const nBound = (nc.bound_devices && nc.bound_devices.length) ? nc.bound_devices : (f.bound_devices || []);
                scopeHtml = `<div class="border rounded p-2 mt-2 bg-white" data-scope-box="${itemKey}">
                    <div class="d-flex flex-wrap align-items-center gap-2 mb-1">
                        <span class="small text-muted">NFC 使用范围</span>
                        <select class="form-select form-select-sm w-auto scope-sel" data-scope-target="${itemKey}">
                            <option value="global" ${nScope === 'global' ? 'selected' : ''}>全局使用（所有边缘设备）</option>
                            <option value="devices" ${nScope === 'devices' ? 'selected' : ''}>指定设备 / 多设备使用</option>
                        </select>
                        <button type="button" class="btn btn-outline-primary btn-sm" data-fact="save_nfc_scope" data-mod="nfc" data-card-slot="${escHtml(fdev)}" data-scope-key="${itemKey}">保存 NFC 范围</button>
                        <button type="button" class="btn btn-outline-danger btn-sm ms-auto" data-fact="nfc_unbind" data-card-slot="${escHtml(fdev)}">解绑此卡</button>
                    </div>
                    <div class="scope-dev-wrap small ${nScope === 'global' ? 'd-none' : ''}" data-scope-wrap="${itemKey}">
                        ${devOptionsHtml(detail.available_devices, nBound, false)}
                    </div>
                    <div class="form-text">当前：${escHtml(f.scope_label || '—')}。一人一卡：NFC 必须绑定到人；核验按发生设备判定，NFC 不能单独登录后台。NFC 在部分边缘终端还可受设备绑定策略约束，详见 NFC 安全边界。</div>
                </div>`;
            }

            let capsHtml = '';
            if (Array.isArray(f.captures) && f.captures.length) {
                capsHtml = `<div class="mt-2"><div class="small text-muted mb-1">样本版本（回滚会立即写回生效比对模板库并同步边缘）：</div>
                    <div class="d-flex flex-wrap gap-2">` +
                    f.captures.map(c => `<span class="border rounded px-2 py-1 small bg-white">
                        v${escHtml(c.version)} ${c.active ? '<span class="badge text-bg-success">生效中</span>' : ''}
                        ${!c.active ? `<button type="button" class="btn btn-link btn-sm p-0 ms-1" data-fact="rollback_ver" data-mod="${escHtml(smod)}" data-dev="${escHtml(fdev)}" data-version="${escHtml(c.version)}">回滚到此</button>` : ''}
                        <button type="button" class="btn btn-link btn-sm p-0 ms-1 text-danger" data-fact="del_ver" data-mod="${escHtml(smod)}" data-dev="${escHtml(fdev)}" data-version="${escHtml(c.version)}">删除版本</button>
                    </span>`).join('') + `</div></div>`;
            } else {
                capsHtml = `<div class="small text-muted mt-2">${escHtml(f.version_summary || '模板已入库')}</div>`;
            }

            const delBtn = (!isNfc && !f.orphan)
                ? `<button type="button" class="btn btn-outline-danger btn-sm" data-fact="del_item" data-mod="${escHtml(smod)}" data-dev="${escHtml(fdev)}" data-label="${escHtml(label)}" title="只删来源设备 ${escHtml(fdev)} 上的该模态，其他设备不受影响">删除此来源特征</button>`
                : (f.orphan ? `<button type="button" class="btn btn-outline-danger btn-sm" data-fact="del_item" data-mod="${escHtml(smod)}" data-dev="${escHtml(fdev)}" data-label="${escHtml(label)}">清理该设备存档</button>` : '');

            return `<div class="card mb-2" data-feat-card="${idx}">
                <div class="card-body py-2">
                    <div class="d-flex flex-wrap align-items-center justify-content-between gap-2">
                        <div class="fw-semibold">${escHtml(label)} <span class="badge text-bg-light border ms-1">来源：${escHtml(fdev)}</span>${badges}</div>
                        ${delBtn}
                    </div>
                    <div class="small text-muted mt-1">质量：${f.quality ? Number(f.quality).toFixed(4) : '—'} · 更新：${escHtml(fmtTime(f.updated_at))} · 后端：${escHtml(f.backend || '—')}</div>
                    ${chHtml}
                    ${scopeHtml}
                    ${capsHtml}
                </div>
            </div>`;
        }).join('') : '<div class="text-muted mb-2">当前没有已录入的生物特征（可在顶部「添加特征」录入）。</div>';

        // 简单汇总表（保留既有 XSS 转义测试契约的字段写法）
        const modalitiesSummary = (row.modalities || []).map(m => {
            const dText = (m.devices && m.devices.length ? m.devices : [m.device_id || '—']).join('、');
            return `<tr><td>${escHtml(SPEC_MAP[m.modality]?.label || m.modality)}</td><td>${escHtml(dText)}</td></tr>`;
        }).join('');

        // NFC 卡列表与按卡号绑定入口
        const nfcCards = Array.isArray(detail.nfc_cards) ? detail.nfc_cards : [];
        const nfcSummaryHtml = `<div class="card mb-3 border-warning-subtle">
            <div class="card-body py-2">
                <div class="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-2">
                    <span class="fw-semibold small"><i class="fas fa-id-card me-1"></i>NFC 卡绑定（一人一卡 · 卡与人绑定 · 全局或指定设备）</span>
                    <span class="badge text-bg-warning text-dark">已绑 ${nfcCards.length} 张</span>
                </div>
                ${nfcCards.length ? `<div class="small mb-2">当前卡槽：${nfcCards.map(c => `<span class="badge text-bg-light border me-1">${escHtml(c.device_scope === 'devices' ? ('指定设备：' + (c.bound_devices || []).join('、')) : '全局')}</span>`).join('')}</div>` : '<div class="text-muted small mb-2">尚未绑定 NFC 卡。</div>'}
                <div class="row g-2 align-items-end">
                    <div class="col-md-4">
                        <label class="form-label small mb-1">新卡完整卡号 / UID</label>
                        <input class="form-control form-control-sm" id="detailNfcUid" placeholder="如 04A1B2C3D4 或 10位卡号">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small mb-1">备注标签（可选）</label>
                        <input class="form-control form-control-sm" id="detailNfcLabel" placeholder="如 门禁卡1">
                    </div>
                    <div class="col-md-3">
                        <label class="form-label small mb-1">使用范围</label>
                        <select class="form-select form-select-sm" id="detailNfcScopeSel">
                            <option value="global">全局使用</option>
                            <option value="devices">指定设备</option>
                        </select>
                    </div>
                    <div class="col-md-2">
                        <button type="button" class="btn btn-warning btn-sm w-100" data-fact="nfc_bind">绑定新卡</button>
                    </div>
                </div>
                <div class="mt-2 small" id="detailNfcDevWrap" hidden>
                    ${devOptionsHtml(detail.available_devices, [], false)}
                </div>
                <div class="form-text mt-1">
                    一人一卡规则：绑定新卡会在同一事务内注销本人此前的全部旧卡，最终库里恒为 1 张有效卡。<br>
                    <strong>原地重录 ≠ 换卡</strong>：给同一张卡重新写密钥/重录更新该卡自身信息，不会把自己顶掉；只有绑定一张<strong>新卡号</strong>才代表换卡并注销旧卡。<br>
                    加密扇区卡（MF1 S50 定制 KeyA）请到本页下方「多因子管理 → NFC」用读卡器现场写卡绑定；上方输入框按明文卡号绑定（适用于未启用扇区加密的普通卡）。NFC 只能进 all 策略辅助因子，禁止单独放行。
                </div>
            </div>
        </div>`;

        body.innerHTML = `
        <div id="detailActionMsg" class="mb-2"></div>
        <div class="d-flex flex-wrap justify-content-between align-items-center mb-2">
            <div>
                <h5 class="mb-1 d-inline-block">${escHtml(dispName)}</h5>
                ${subject === 'admin' ? '' : `<div class="small text-muted font-monospace mt-1">${escHtml(regNo || '')}${loginAcc ? ' · ' + escHtml(loginAcc) : ''}</div>`}
                <span class="badge ${detail.is_builtin_admin ? 'bg-dark' : (detail.is_admin ? 'bg-success' : 'bg-secondary')} ms-2">${escHtml(roleText)}</span>
                ${detail.is_revoked ? '<span class="badge bg-danger ms-1" title="存在撤权标记，旧密码与旧会话已作废">已撤权标记</span>' : ''}
                ${detail.is_blacklisted ? '<span class="badge bg-dark ms-1">黑名单</span>' : ''}
            </div>
            <div class="small text-muted">会话代次 epoch：${escHtml(detail.auth_epoch)} · 登录方式：<strong>${escHtml(keys)}</strong></div>
        </div>
        <table class="table table-sm table-bordered mb-2">
            <tr><th style="width:18%">名单与分组</th><td style="width:32%">${escHtml(curLtText(detail.list_type))} · ${escHtml(grpLabel)}</td>
                <th style="width:18%">镜像设备</th><td style="width:32%">${escHtml(deviceText)}</td></tr>
            <tr><th>列表设备汇总</th><td colspan="3">${escHtml((row.devices || []).join('、') || '—')}</td></tr>
        </table>
        ${adminBlockHtml}
        ${identityBlockHtml}
        ${pwdBlockHtml}
        ${ownershipHtml}
        ${nfcSummaryHtml}
        <h6 class="mt-3 mb-2">已注册特征与精细操作（${feats.length}）</h6>
        ${featHtml}
        ${sections.length ? `<details class="mt-3"><summary class="fw-semibold small">业务信息模板与汇总预览</summary><div class="mt-2">${infoHtml}
            <table class="table table-sm table-bordered mt-2 mb-0"><thead><tr><th>模态</th><th>来源设备</th></tr></thead><tbody>${modalitiesSummary || '<tr><td colspan="2" class="text-muted">无</td></tr>'}</tbody></table></div></details>` : ''}
        <div class="text-muted small mt-3 border-top pt-2">
            规则速览：① 管理员删除模态后，系统保证至少保留一种可核验登录方式（剩余已录入且在范围内的登录钥匙，或已设置的管理员密码），否则拒绝并提示 409；② 删模态会同步从角色 login_modalities 移除该钥匙；③ 删除本人整人被禁止，本人可删本人单项模态或签名通道；④ 所有修改云权威、幂等，通过 outbox 与 LWW 墓碑同步到边缘，边缘离线时返回 503 且本地零写入。
        </div>`;
    }

    function curLtText(lt) { return lt === 'black' ? '黑名单' : '白名单'; }

    async function openDetailModal(subject) {
        const subj = String(subject || '').trim();
        if (!subj) return;
        currentDetailSubject = subj;
        const seq = ++detailReqSeq;
        const body = document.getElementById('featureDetailBody');
        body.innerHTML = '<div class="text-center py-4"><div class="spinner-border spinner-border-sm text-primary me-2"></div>正在加载最新详情…</div>';
        const modalEl = detailModal();
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
        const {status, data} = await fetchJson('/api/features/detail', {subject});
        if (seq !== detailReqSeq || currentDetailSubject !== subj) return;  // 旧请求不得覆盖新打开的详情
        if (status === 200 && data.ok) {
            currentDetailData = data;
            renderDetailInto(data);
        } else {
            body.innerHTML = `<div class="alert alert-danger mb-0">${escHtml(data.message || '加载详情失败')}</div>`;
        }
    }

    function setDetailMsg(text, kind) {
        const box = document.getElementById('detailActionMsg');
        if (!box) return;
        box.className = 'mb-2 alert alert-' + (kind || 'info') + ' py-2 small';
        box.textContent = text;
    }

    async function afterDetailMutation(data, opts) {
        const o = opts || {};
        if (!o.silentMsg) {
            setDetailMsg(data.message || (data.ok ? '操作成功' : '操作失败'), data.ok ? 'success' : 'danger');
        } else if (o.msgBoxText) {
            const tmp = o.msgBoxText;
            setDetailMsg(tmp, data.ok ? 'success' : 'danger');
        }
        if (data.ok) {
            const keepMsg = document.getElementById('detailActionMsg')?.innerHTML || '';
            const keepKind = document.getElementById('detailActionMsg')?.className || 'mb-2';
            const subj = currentDetailSubject;
            await refreshSubjectsPartial();
            // 刷新详情（只有弹窗仍打开且仍是同一主体时才覆盖）
            const el = detailModal();
            if (subj && el && el.classList.contains('show')) {
                const seq = ++detailReqSeq;
                const {status, data: fresh} = await fetchJson('/api/features/detail', {subject: subj});
                if (seq === detailReqSeq && currentDetailSubject === subj && status === 200 && fresh.ok) {
                    currentDetailData = fresh;
                    renderDetailInto(fresh);
                    const msgEl = document.getElementById('detailActionMsg');
                    if (msgEl) { msgEl.className = keepKind; msgEl.innerHTML = keepMsg; }
                }
            }
        }
    }

    // -----------------------------------------------------------------------
    // 详情弹窗事件委托
    // -----------------------------------------------------------------------
    function bindDetailBodyDelegation() {
        const body = document.getElementById('featureDetailBody');
        if (!body) return;

        body.addEventListener('change', ev => {
            const sel = ev.target.closest('.scope-sel');
            if (sel) {
                const key = sel.getAttribute('data-scope-target');
                const wrap = body.querySelector(`[data-scope-wrap="${key}"]`);
                if (wrap) wrap.classList.toggle('d-none', sel.value !== 'devices');
                return;
            }
            if (ev.target.id === 'detailNfcScopeSel') {
                const wrap = document.getElementById('detailNfcDevWrap');
                if (wrap) wrap.hidden = ev.target.value !== 'devices';
            }
        });

        body.addEventListener('click', async ev => {
            const btn = ev.target.closest('[data-fact]');
            if (!btn || btn.dataset.busy === '1') return;
            const fact = btn.getAttribute('data-fact');
            const subj = currentDetailSubject;
            if (!subj) return;
            let url = '';
            let payload = {subject: subj};
            let confirmMsg = '';
            const scopeKeyOf = () => btn.getAttribute('data-scope-key');
            const scopeValsFor = key => {
                const sel = body.querySelector(`.scope-sel[data-scope-target="${key}"]`);
                const scope = sel ? sel.value : 'global';
                const wrap = body.querySelector(`[data-scope-wrap="${key}"]`);
                const bound = wrap ? [...wrap.querySelectorAll('.scope-dev-cb:checked')].map(c => c.value) : [];
                return {scope, bound};
            };

            if (fact === 'del_item') {
                url = '/api/features/delete';
                payload = {subject: subj, modality: btn.getAttribute('data-mod'), device_id: btn.getAttribute('data-dev')};
                confirmMsg = `确认删除 ${subj} 在来源设备「${payload.device_id}」上的「${btn.getAttribute('data-label')}」？\n只删该来源行，其他设备不受影响；删模态会同步移除角色中的该登录钥匙，且至少保留一种可核验登录方式。`;
            } else if (fact === 'del_channel') {
                url = '/api/features/delete';
                const ch = btn.getAttribute('data-channel');
                payload = {subject: subj, modality: 'signature', channels: [ch]};
                confirmMsg = `确认删除 ${subj} 的签名通道「${CHANNEL_NAMES[ch] || ch}」？\n其他签名输入通道保留；若这是最后一个通道，将删除整个签名模板。`;
            } else if (fact === 'save_scope') {
                url = '/api/features/scope';
                const {scope, bound} = scopeValsFor(scopeKeyOf());
                if (scope === 'devices' && !bound.length) { setDetailMsg('选择「指定设备使用」时至少勾选一个目标设备', 'warning'); return; }
                payload = {subject: subj, modality: btn.getAttribute('data-mod'), device_scope: scope, bound_devices: scope === 'devices' ? bound : []};
                confirmMsg = `确认修改 ${subj} 的「${modLabelCN(payload.modality)}」使用范围为：${scope === 'global' ? '全局使用' : '指定设备（' + bound.join('、') + '）'}？`;
            } else if (fact === 'save_nfc_scope') {
                url = '/api/features/scope';
                const {scope, bound} = scopeValsFor(scopeKeyOf());
                if (scope === 'devices' && !bound.length) { setDetailMsg('NFC 指定设备范围不能为空', 'warning'); return; }
                payload = {subject: subj, modality: 'nfc', card_slot: btn.getAttribute('data-card-slot'), device_scope: scope, bound_devices: scope === 'devices' ? bound : []};
                confirmMsg = `确认修改此 NFC 卡的使用范围为：${scope === 'global' ? '全局使用（所有边缘设备）' : '指定设备（' + bound.join('、') + '）'}？\n变更将通过云边同步下发到边缘终端。`;
            } else if (fact === 'nfc_unbind') {
                url = '/api/features/nfc/unbind';
                payload = {subject: subj, card_slot: btn.getAttribute('data-card-slot'), device_id: btn.getAttribute('data-card-slot')};
                confirmMsg = '确认解绑此 NFC 卡？解绑后该卡立即失效，并通过同步下发到各边缘设备。';
            } else if (fact === 'nfc_bind') {
                const uid = (document.getElementById('detailNfcUid')?.value || '').trim();
                const label = (document.getElementById('detailNfcLabel')?.value || '').trim();
                const scope = document.getElementById('detailNfcScopeSel')?.value || 'global';
                const wrap = document.getElementById('detailNfcDevWrap');
                const bound = wrap ? [...wrap.querySelectorAll('.scope-dev-cb:checked')].map(c => c.value) : [];
                if (!uid) { setDetailMsg('请输入新卡完整卡号 / UID', 'warning'); return; }
                if (scope === 'devices' && !bound.length) { setDetailMsg('指定设备范围请至少勾选一个设备', 'warning'); return; }
                url = '/api/features/nfc/bind';
                payload = {subject: subj, uid, card_label: label, device_scope: scope, bound_devices: scope === 'devices' ? bound : []};
                confirmMsg = `确认为 ${subj} 绑定新卡？\n按「一人一卡」规则：绑定新卡号会自动注销该人此前的全部旧卡（仅原地重录同一卡号则不会误注销自己）。\n注意：若启用了加密扇区，普通卡号绑定可能无法直接写入 KeyA，请优先在多因子页用读卡器写卡绑定。`;
            } else if (fact === 'rollback_ver') {
                url = '/api/features/captures/rollback';
                payload = {subject: subj, modality: btn.getAttribute('data-mod'), device_id: btn.getAttribute('data-dev'), version: Number(btn.getAttribute('data-version'))};
                confirmMsg = `确认回滚到样本版本 v${payload.version} 并立即写回生效比对模板库？\n写回后立即生效并同步到边缘设备。`;
            } else if (fact === 'del_ver') {
                url = '/api/features/captures/delete_version';
                payload = {subject: subj, modality: btn.getAttribute('data-mod'), device_id: btn.getAttribute('data-dev'), version: Number(btn.getAttribute('data-version'))};
                confirmMsg = `确认删除样本版本 v${payload.version}？（后端会拒绝删除仅剩的最后一份样本版本）`;
            } else if (fact === 'save_login_account') {
                const acc = (document.getElementById('detailLoginAccountInput')?.value || '').trim();
                if (!acc) { setDetailMsg('登录账号不能为空', 'warning'); return; }
                url = '/api/features/identity/account';
                payload = {subject: subj, login_account: acc};
                confirmMsg = `确认把 ${subj} 的随机登录账号改为「${acc}」？修改后旧登录账号立即失效。`;
            } else if (fact === 'set_password') {
                const pwd = document.getElementById('detailPwdInput')?.value || '';
                if (pwd.length < 8) { setDetailMsg('密码长度至少 8 位，且需包含字母和数字', 'warning'); return; }
                url = '/api/features/password';
                payload = {subject: subj, password: pwd};
            } else if (fact === 'clear_password') {
                url = '/api/features/password';
                payload = {subject: subj, clear: true};
                confirmMsg = '确认清空该管理员的后台登录密码？清空后密码登录立即失效（生物特征登录不受影响），且所有已登录会话立即清退。';
            } else if (fact === 'grant_admin') {
                url = '/api/features/scope';
                const checkedKeys = [...body.querySelectorAll('.detail-key-cb:checked')].map(c => c.value);
                if (detail.is_admin) {
                    payload = {subject: subj, login_modalities: checkedKeys};
                    confirmMsg = `确认更新 ${subj} 的角色与登录钥匙为：${checkedKeys.length ? checkedKeys.map(k => ADMIN_KEY_LABELS[k] || k).join('、') : '（仅密码）'}？\n在职更新不清除现有密码、不踢出无关会话；被取消勾选的钥匙对应会话会被精确清退。`;
                } else {
                    payload = {subject: subj, make_admin: true};
                    if (checkedKeys.length) payload.login_modalities = checkedKeys;
                    confirmMsg = `确认授予 ${subj} 管理员权限？\n按安全规则，新授管理员绝不继承或恢复任何历史密码（须授予后由本人或超管重设密码），登录钥匙取下方勾选（未勾选时由后端自动挑选已录入的可用特征）。`;
                }
            } else if (fact === 'revoke_admin') {
                url = '/api/features/scope';
                payload = {subject: subj, make_admin: false};
                confirmMsg = `确认撤销 ${subj} 的管理员权限？\n撤销后：密码哈希立即物理删除、会话代次递增使已登录会话立即清退、登录钥匙角色移除，并同步到边缘端。即使日后重新授予管理员，旧密码也绝不恢复。`;
            } else if (fact === 'save_keys') {
                url = '/api/features/scope';
                const checkedKeys = [...body.querySelectorAll('.detail-key-cb:checked')].map(c => c.value);
                payload = {subject: subj, login_modalities: checkedKeys};
                confirmMsg = checkedKeys.length
                    ? `确认调整 ${subj} 的后台登录钥匙为：${checkedKeys.map(k => ADMIN_KEY_LABELS[k] || k).join('、')}？\n密码保持不变；被取消钥匙对应的已登录会话会立即清退。自由朗读声纹与 NFC 永不作为后台登录钥匙。`
                    : `确认清空 ${subj} 的全部生物登录钥匙（仅保留密码登录）？\n后端会严格校验：若没有可用管理员密码（不满足至少一种可核验登录方式），将拒绝保存（409）。`;
            } else if (fact === 'save_ownership') {
                url = '/api/features/scope';
                const g = document.getElementById('detailGroupsSel')?.value || 'all';
                const lt = document.getElementById('detailListSel')?.value || 'white';
                payload = {subject: subj, groups: g, list_type: lt};
                if (lt === 'black') confirmMsg = '将该人员设为「黑名单」后：现场拒绝通行/开锁；若其为管理员会立即撤销管理员并清空密码强制下线。确认保存？';
            }

            if (!url) return;
            if (confirmMsg && !confirm(confirmMsg)) return;
            btn.dataset.busy = '1';
            btn.disabled = true;
            setDetailMsg('正在提交修改…', 'info');
            try {
                const {status, data} = await fetchJson(url, payload);
                if (!data.ok && status === 409) {
                    setDetailMsg('操作被拒绝（防自锁保护）：' + (data.message || '至少保留一种可核验登录方式'), 'danger');
                    return;
                }
                await afterDetailMutation(data);
            } catch (e) {
                setDetailMsg('请求异常：' + ((e && e.message) || String(e)), 'danger');
            } finally {
                if (btn.isConnected) { delete btn.dataset.busy; btn.disabled = false; }
            }
        });
    }

    // -----------------------------------------------------------------------
    // 全局列表事件委托 + 批量栏事件（只绑定一次，局部重绘后依然生效）
    // -----------------------------------------------------------------------
    function bindGlobalDelegation() {
        document.addEventListener('click', async ev => {
            const delChip = ev.target.closest('.feature-del');
            if (delChip) {
                ev.preventDefault();
                ev.stopPropagation();
                if (delChip.dataset.busy === '1') return;
                const chip = delChip.closest('.feature-chip');
                if (!chip) return;
                const subj = chip.dataset.subject;
                const mod = chip.dataset.modality;
                const repDev = chip.dataset.device || '';
                const label = modLabelCN(mod);
                const row = SUBJECTS.find(s => s.subject === subj);
                const mInfo = row ? (row.modalities || []).find(m => m.modality === mod) : null;
                const allDevs = mInfo && mInfo.devices ? mInfo.devices : [repDev];
                let payload = {subject: subj, modality: mod};
                let confirmText = '';
                if (allDevs.length > 1) {
                    if (confirm(`「${subj}」的「${label}」录入在多台设备：${allDevs.join('、')}。\n\n点「确定」= 删除该模态在所有设备上的记录；\n点「取消」= 打开详情弹窗按单个设备精确删除。`)) {
                        payload = {subject: subj, modality: mod};
                        confirmText = `再次确认：删除 ${subj} 的「${label}」全部来源（${allDevs.join('、')}）？`;
                    } else {
                        openDetailModal(subj);
                        return;
                    }
                } else {
                    payload = {subject: subj, modality: mod};
                    if (repDev) payload.device_id = repDev;
                    confirmText = `确认删除 ${subj} 在「${repDev || '默认来源'}」上的「${label}」？`;
                }
                if (!confirm(confirmText)) return;
                delChip.dataset.busy = '1';
                try {
                    const {data} = await fetchJson('/api/features/delete', payload);
                    if (data.ok) await refreshSubjectsPartial();
                    else alert('删除失败：' + (data.message || '操作被拒绝'));
                } catch (e) {
                    alert('删除请求异常：' + ((e && e.message) || String(e)));
                } finally {
                    if (delChip.isConnected) delete delChip.dataset.busy;
                }
                return;
            }

            const delSubBtn = ev.target.closest('.delete-subject');
            if (delSubBtn) {
                ev.preventDefault();
                if (delSubBtn.disabled || delSubBtn.dataset.busy === '1') return;
                const subj = delSubBtn.dataset.subject;
                if (!confirm(`确认整人删除 ${subj}？\n将彻底清空其全部生物特征模板、原始样本版本、NFC 卡绑定、人脸库/底图、管理员角色、密码哈希、授权 epoch 与主体元数据，并记录管理员审计日志和同步墓碑。\n此操作不可撤销！`)) return;
                delSubBtn.dataset.busy = '1';
                delSubBtn.disabled = true;
                try {
                    const {data} = await fetchJson('/api/features/delete', {subject: subj, whole_person: true});
                    if (data.ok) await refreshSubjectsPartial();
                    else alert('整人删除失败：' + (data.message || '操作被拒绝'));
                } catch (e) {
                    alert('删除请求异常：' + ((e && e.message) || String(e)));
                } finally {
                    if (delSubBtn.isConnected) { delete delSubBtn.dataset.busy; delSubBtn.disabled = false; }
                }
                return;
            }

            const detailBtn = ev.target.closest('.feature-detail');
            if (detailBtn) {
                ev.preventDefault();
                openDetailModal(detailBtn.dataset.subject);
                return;
            }

            const batchBtn = ev.target.closest('[data-batch-act]');
            if (batchBtn && !batchBtn.disabled && batchBtn.dataset.busy !== '1') {
                ev.preventDefault();
                runBatchOperation(batchBtn.getAttribute('data-batch-act'), batchBtn);
                return;
            }
        });

        document.addEventListener('change', ev => {
            const cb = ev.target;
            if (cb.classList && cb.classList.contains('subject-select-cb')) {
                const nm = cb.dataset.subject;
                if (cb.checked) SELECTED_SUBJECTS.add(nm); else SELECTED_SUBJECTS.delete(nm);
                syncBatchSelectionUI();
            } else if (cb.id === 'selectAllSubjects') {
                const visCbs = [...document.querySelectorAll('.subject-row:not(.d-none) .subject-select-cb:not(:disabled)')];
                visCbs.forEach(rowCb => {
                    rowCb.checked = cb.checked;
                    if (cb.checked) SELECTED_SUBJECTS.add(rowCb.dataset.subject);
                    else SELECTED_SUBJECTS.delete(rowCb.dataset.subject);
                });
                cb.indeterminate = false;
                syncBatchSelectionUI();
            }
        });

        const clearSelBtn = document.getElementById('clearBatchSelBtn');
        if (clearSelBtn) clearSelBtn.addEventListener('click', () => {
            SELECTED_SUBJECTS.clear();
            document.querySelectorAll('.subject-select-cb').forEach(c => { c.checked = false; });
            syncBatchSelectionUI();
        });

        const batchMod = document.getElementById('batchModality');
        const batchCh = document.getElementById('batchChannel');
        if (batchMod && batchCh) {
            batchMod.addEventListener('change', () => {
                batchCh.disabled = batchMod.value !== 'signature';
                if (batchMod.value !== 'signature') batchCh.value = '';
            });
        }

        const batchScope = document.getElementById('batchScopeSel');
        const batchScopeBox = document.getElementById('batchScopeDevicesBox');
        if (batchScope && batchScopeBox) {
            renderBatchScopeDevices();
            batchScope.addEventListener('change', () => {
                batchScopeBox.hidden = batchScope.value !== 'devices';
            });
        }

        const exportBtn = document.getElementById('batchExportBtn');
        if (exportBtn) exportBtn.addEventListener('click', () => {
            if (exportBtn.dataset.busy === '1') return;
            runBatchExport(exportBtn);
        });

        const syncNowBtn = document.getElementById('detailSyncNowBtn');
        if (syncNowBtn) {
            syncNowBtn.addEventListener('click', async () => {
                if (syncNowBtn.dataset.busy === '1') return;
                syncNowBtn.dataset.busy = '1';
                syncNowBtn.disabled = true;
                const msgEl = document.getElementById('detailSyncMsg');
                if (msgEl) msgEl.textContent = '正在从云端拉取增量…';
                try {
                    const {status, data} = await fetchJson('/api/features/sync_now', {});
                    if (msgEl) msgEl.textContent = data.message || (data.ok ? `同步完成（新增/更新 ${data.applied ?? data.count ?? '—'} 项）` : ('同步未完成：' + (data.error || '云端不可达')));
                    if (data.ok) {
                        await refreshSubjectsPartial();
                        if (currentDetailSubject) await openDetailModal(currentDetailSubject);
                    }
                } catch (e) {
                    if (msgEl) msgEl.textContent = '同步请求异常：' + ((e && e.message) || String(e));
                } finally {
                    delete syncNowBtn.dataset.busy;
                    syncNowBtn.disabled = false;
                }
            });
        }

        // 弹窗关闭时使未完成的详情请求失效
        const modalEl = detailModal();
        if (modalEl) modalEl.addEventListener('hidden.bs.modal', () => { detailReqSeq += 1; });
        bindDetailBodyDelegation();
        syncBatchSelectionUI();
    }

    // 全局登录标识模式切换（仅内置超管可操作）
    const _loginModeSel = document.getElementById('loginModeSelect');
    if (_loginModeSel) {
        _loginModeSel.addEventListener('change', async () => {
            const msg = document.getElementById('loginModeMsg');
            const mode = _loginModeSel.value;
            if (msg) msg.textContent = '正在切换…';
            try {
                const resp = await fetch('/api/features/identity/mode', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({login_mode: mode}),
                });
                const data = await resp.json();
                if (msg) msg.textContent = data.message || (data.ok ? '已切换' : '切换失败');
                if (!data.ok) alert('切换失败：' + (data.message || '权限不足'));
            } catch (e) {
                if (msg) msg.textContent = '切换异常：' + ((e && e.message) || String(e));
            }
        });
    }

    bindGlobalDelegation();
})();
