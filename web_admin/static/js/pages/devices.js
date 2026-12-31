/* Externalized page script (strict script-src CSP compliant). */
let currentHardwareDevice = null;
let cameraDemoMode = false;
let cameraBaseStatus = '';
const HARDWARE_LABELS = {
    camera: '摄像头', microphone: '麦克风', speaker: '扬声器 / 音频输出',
    fingerprint: '指纹采集器', ir_camera: 'IR 摄像头', fundus_camera: '眼底相机',
    touch_panel: '触摸屏（不含触控板）', nfc: 'NFC 读卡器（自动感应）'
};
const MODALITY_REQ = {
    face: ['camera', '人脸'], voiceprint: ['microphone', '声纹'], fingerprint: ['fingerprint', '指纹'],
    palmprint: ['ir_camera', '掌纹'], vein: ['ir_camera', '指静脉'], iris: ['ir_camera', '虹膜'],
    retina: ['fundus_camera', '视网膜'], gait: ['camera', '步态'], signature: ['pointer_input', '签名']
};
const MOD_NAMES = {face: '人脸', signature: '签名', voiceprint: '声纹', nfc: 'NFC 门禁卡', fingerprint: '指纹',
                   iris: '虹膜', palmprint: '掌纹', vein: '指静脉', retina: '视网膜', gait: '步态'};

function viewDetails(deviceId) {
    var modal = new bootstrap.Modal(document.getElementById('detailsModal'));
    modal.show();
    
    fetch('/api/device_details/' + encodeURIComponent(deviceId))
        .then(response => response.json())
        .then(data => {
            if(data.success) {
                renderDetails(data.data);
            } else {
                modal.hide();
                alert('加载失败: ' + (data.message || '未知错误'));
            }
        })
        .catch(err => {
            modal.hide();
            alert('加载失败: ' + err);
        });
}

function openSettings(deviceId) {
    document.getElementById('settingDeviceId').value = deviceId;
    fetch('/api/device_settings/' + encodeURIComponent(deviceId))
        .then(response => response.json())
        .then(data => {
            if(data.success) {
                document.getElementById('settingBusinessMode').value = data.business_mode;
                document.getElementById('settingStartupMode').value = data.startup_mode;
                var modal = new bootstrap.Modal(document.getElementById('settingsModal'));
                modal.show();
            } else {
                alert('获取设置失败: ' + (data.message || '未知错误'));
            }
        })
        .catch(err => alert('获取设置失败: ' + err));
}

function saveSettings() {
    var deviceId = document.getElementById('settingDeviceId').value;
    var businessMode = document.getElementById('settingBusinessMode').value;
    var startupMode = document.getElementById('settingStartupMode').value;
    
    fetch('/api/device_settings/' + deviceId, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
        },
        body: JSON.stringify({
            business_mode: businessMode,
            startup_mode: startupMode
        })
    })
    .then(response => response.json())
    .then(data => {
        if(data.success) {
            alert('设置保存成功');
            var modal = bootstrap.Modal.getInstance(document.getElementById('settingsModal'));
            modal.hide();
        } else {
            alert('保存失败: ' + data.message);
        }
    });
}

function detailValue(value) {
    const text = value == null ? '' : String(value).trim();
    return (!text || text === '未上报') ? '-' : text;
}

function renderDetails(d) {
    const fields = {
        'basic': [
            ['设备ID', d.device_id], ['机器码', d.machine_code], ['型号', d.model],
            ['设备类型', d.device_type],
            ['在线状态', d.is_online === true || d.is_online === 1 ? '在线' : '离线'],
            ['审批状态', d.status], ['最近在线', d.last_seen],
            ['序列号', d.serial_number], ['制造商', d.manufacturer], ['生产日期', d.production_date]
        ],
        'network': [
            ['IP地址', d.ip_address], ['MAC地址', d.mac_address], ['接口类型', d.network_interface]
        ],
        'location': [
            ['地理坐标', d.geo_coords], ['部署位置', d.deployment_location], 
            ['站点名称', d.site_name], ['安装地址', d.install_address]
        ],
        'hardware': [
            ['处理器', d.processor_info], ['内存', d.memory_capacity], 
            ['存储', d.storage_info], ['扩展接口', d.expansion_slots]
        ],
        'status': [
            ['固件版本', d.firmware_version], ['电源状态', d.power_status],
            ['传感器', d.sensor_data], ['电池状态', d.battery_status],
            ['最后在线', d.last_seen]
        ],
        'software': [
            ['软件名称', d.software_name], ['版本号', d.software_version], ['UUID', d.software_uuid],
            ['描述', d.software_description], ['供应商', d.software_vendor],
            ['系统兼容性', d.os_compatibility], ['架构', d.arch],
            ['许可证', d.license_type], ['构建时间', d.build_time],
            ['PID', d.pid], ['启动时间', d.start_time], ['运行时长', d.runtime_duration],
            ['运行状态', d.run_status], ['漏洞扫描', d.vuln_scan_result], ['补丁级别', d.patch_level]
        ]
    };
    
    let contentHtml = '';
    for(let tab in fields) {
        let activeClass = tab === 'basic' ? 'show active' : '';
        contentHtml += `<div class="tab-pane fade ${activeClass}" id="${tab}"><table class="table table-bordered">`;
        fields[tab].forEach(item => {
            contentHtml += `<tr><th style="width:30%">${item[0]}</th><td>${escHtml(detailValue(item[1]))}</td></tr>`;
        });
        contentHtml += `</table></div>`;
    }
    contentHtml += cameraHtml();
    contentHtml += `<div class="tab-pane fade" id="fingerprint"><div id="fpDevicePanel"></div></div>`;
    contentHtml += `<div class="tab-pane fade" id="modalhw">
        <div class="text-center text-muted py-4"><i class="fas fa-spinner fa-spin me-2"></i>正在读取硬件信息…</div>
    </div>`;

    document.getElementById('detailsContent').innerHTML = contentHtml;
    currentCameraDevice = d.device_id;
    resetCameraPane();
    if (window.caosFpInitDevice) { window.caosFpInitDevice(d.device_id); }
    loadDeviceHardware(d.device_id);
}

function escHtml(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
}

async function loadDeviceHardware(deviceId) {
    currentHardwareDevice = deviceId;
    const pane = document.getElementById('modalhw');
    if (!pane) return;
    try {
        const resp = await fetch('/api/device_hardware/' + encodeURIComponent(deviceId));
        const data = await resp.json();
        if (!data.ok) throw new Error(data.message || '读取失败');
        const hw = data.hardware || {};
        const probeAll = data.probe || {};
        const probe = probeAll.hardware || {};
        const modProbe = probeAll.modalities || {};
        let rows = '';
        Object.keys(HARDWARE_LABELS).forEach(key => {
            const p = probe[key];
            let status = '<span class="text-muted small">远程设备，需在设备端自检</span>';
            if (data.local) {
                status = p && p.ok
                    ? `<span class="badge text-bg-success">检测到</span> <span class="text-muted small">${escHtml(p.detail || '')}</span>`
                    : `<span class="badge text-bg-warning">未检测到</span> <span class="text-muted small">${escHtml((p && p.detail) || '')}</span>`;
            }
            const checkCell = data.local ? ''
                : `<td class="text-center"><input class="form-check-input hw-check" type="checkbox" value="${key}" ${hw[key] ? 'checked' : ''}></td>`;
            rows += `<tr>
                <td>${HARDWARE_LABELS[key]}</td>
                ${checkCell}
                <td>${status}</td>
            </tr>`;
        });
        const modOrder = ['face', 'signature', 'voiceprint', 'nfc', 'fingerprint', 'iris', 'palmprint', 'vein', 'retina', 'gait'];
        const modKeys = data.local && modProbe && Object.keys(modProbe).length
            ? modOrder.filter(k => modProbe[k])
            : Object.keys(MODALITY_REQ);
        let modRows = modKeys.map(key => {
            const live = modProbe[key];
            if (data.local && live) {
                const ok = !!live.ok;
                return `<tr><td>${MOD_NAMES[key] || key}</td><td>${escHtml(live.hardware_label || '')}</td>
                    <td>${ok ? '<span class="badge text-bg-success">硬件具备</span>' : '<span class="badge text-bg-secondary">硬件未具备</span>'}
                    <span class="text-muted small ms-1">${escHtml(live.detail || '')}</span></td></tr>`;
            }
            const [hwKey, label] = MODALITY_REQ[key];
            let ok, detail;
            if (data.local && live) {
                ok = !!live.ok;
                detail = live.detail || (ok ? '采集硬件可用' : '采集硬件不可用');
            } else {
                ok = !!hw[hwKey];
                detail = ok ? '已登记 ' + HARDWARE_LABELS[hwKey] : '未登记 ' + HARDWARE_LABELS[hwKey];
            }
            return `<tr><td>${label}</td><td>${HARDWARE_LABELS[hwKey] || hwKey}</td>
                <td>${ok ? '<span class="badge text-bg-success">硬件具备</span>' : '<span class="badge text-bg-secondary">硬件未具备</span>'}
                <span class="text-muted small ms-1">${escHtml(detail)}</span></td></tr>`;
        }).join('');
        let profileHtml = '';
        if (data.local && data.profile) {
            const pf = data.profile;
            profileHtml = `<div class="alert alert-light border small mt-3 mb-0">
                <strong>本机：</strong>${escHtml(pf.system)} ${escHtml(pf.release)} · ${escHtml(pf.machine)}
                · ${pf.cpu_count} 核 · ${pf.memory_gb || '—'} GB<br>
                存储：${escHtml(pf.storage_info || '未识别到')}${pf.expansion_slots ? ' · ' + escHtml(pf.expansion_slots) : ''}<br>
                摄像头：${escHtml((pf.camera || []).slice(0, 4).join('、') || '未识别到')}<br>
                录音输入：${escHtml((pf.microphone || []).slice(0, 4).join('、') || '未识别到')}
            </div>`;
        }
        const tests = data.local ? `<div class="mt-3">
            <button class="btn btn-sm btn-outline-primary" data-ca-click="testDeviceCamera">测试拍照</button>
            <button class="btn btn-sm btn-outline-primary ms-2" data-ca-click="testDeviceMic">测试录音</button>
            <button class="btn btn-sm btn-outline-info ms-2" data-ca-click="testDeviceSpeaker">测试扬声器（本机外放）</button>
            <div class="small text-muted mt-1">测试录音验证麦克风输入；测试扬声器由本机音箱/HDMI 播放双音，需到现场听是否发声。</div>
            <div id="hwTestResult" class="mt-2"></div>
        </div>` : '';
        pane.innerHTML = `<div class="d-flex justify-content-between align-items-center mb-2">
                <strong>采集硬件与模态</strong>
                <span class="badge ${data.local ? 'text-bg-success' : 'text-bg-secondary'}">${data.local ? '本机直连' : '远程设备'}</span>
            </div>
            <div class="small text-muted mb-2">${data.local
                ? '本机硬件由系统实时探测，不需要手工登记；状态来自当前驱动与设备节点。'
                : '云端无法直接探测远程设备。勾选表示现场确实安装了该硬件，仅用于判断模态能否采集，不会远程启动设备；保存后作为该设备的硬件清单。'}</div>
            <table class="table table-sm align-middle"><thead><tr><th>硬件</th>${data.local ? '' : '<th class="text-center" style="width:90px">现场已装</th>'}<th>状态</th></tr></thead><tbody>${rows}</tbody></table>
            ${data.local ? '' : '<button class="btn btn-sm btn-primary" data-ca-click="saveDeviceHardware">保存硬件清单</button>'}
            <h6 class="mt-4">模态采集条件</h6>
            <table class="table table-sm align-middle"><thead><tr><th>模态</th><th>依赖硬件</th><th>状态</th></tr></thead><tbody>${modRows}</tbody></table>
            ${tests}${profileHtml}`;
    } catch (e) {
        pane.innerHTML = `<div class="alert alert-warning mb-0">硬件信息读取失败：${escHtml(e.message)}</div>`;
    }
}

async function saveDeviceHardware() {
    const hardware = {};
    document.querySelectorAll('#modalhw .hw-check').forEach(cb => { hardware[cb.value] = cb.checked ? 1 : 0; });
    const resp = await fetch('/api/features/device_hardware', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({device_id: currentHardwareDevice, hardware})
    });
    const data = await resp.json();
    if (data.ok) alert('硬件清单已保存'); else alert(data.message || '保存失败');
}

async function testDeviceCamera(btn) {
    const box = document.getElementById('hwTestResult');
    btn.disabled = true;
    box.innerHTML = '<span class="text-muted">抓拍中…</span>';
    try {
        const resp = await fetch('/api/hardware/test/camera', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
        if (!resp.ok) {
            const data = await resp.json().catch(() => ({}));
            throw new Error(data.message || '抓拍失败');
        }
        const url = URL.createObjectURL(await resp.blob());
        box.innerHTML = `<img src="${url}" class="img-fluid rounded border" style="max-height:240px">`;
    } catch (e) {
        box.innerHTML = `<div class="alert alert-warning mb-0">${escHtml(e.message)}</div>`;
    } finally { btn.disabled = false; }
}

async function testDeviceSpeaker(btn) {
    const box = document.getElementById('hwTestResult');
    btn.disabled = true;
    box.innerHTML = '<span class="text-muted">正在本机扬声器播放测试音…</span>';
    try {
        const resp = await fetch('/api/hardware/test/speaker', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
        const data = await resp.json().catch(() => ({}));
        const r = (data && data.data) || {};
        box.innerHTML = `<div class="alert ${r.ok ? 'alert-success' : 'alert-warning'} py-2 small mb-0">${escHtml(r.detail || data.message || '')}</div>`;
    } catch (e) {
        box.innerHTML = `<div class="alert alert-warning py-2 small mb-0">${escHtml(e.message)}</div>`;
    } finally { btn.disabled = false; }
}

async function testDeviceMic(btn) {
    const box = document.getElementById('hwTestResult');
    btn.disabled = true;
    box.innerHTML = '<span class="text-muted">录音 2 秒…</span>';
    try {
        const resp = await fetch('/api/hardware/test/microphone', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{"seconds":2}'});
        if (!resp.ok) {
            const data = await resp.json().catch(() => ({}));
            throw new Error(data.message || '录音失败');
        }
        const url = URL.createObjectURL(await resp.blob());
        box.innerHTML = `<audio controls autoplay src="${url}" class="w-100"></audio>`;
    } catch (e) {
        box.innerHTML = `<div class="alert alert-warning mb-0">${escHtml(e.message)}</div>`;
    } finally { btn.disabled = false; }
}

// ---------------------------------------------------------------- 摄像头（只读）
var currentCameraDevice = '';
var cameraPollSeq = 0;
var cameraTimer = null;

function resetCameraPane() {
    stopCameraPoll();
    var sel = document.getElementById('cameraSelect');
    if (sel) { sel.innerHTML = '<option value="">未检测</option>'; }
    var res = document.getElementById('cameraResolution');
    if (res) { res.value = '1280x720'; }
    var shot = document.getElementById('cameraShot');
    if (shot) { shot.style.display = 'none'; shot.src = ''; }
    var ph = document.getElementById('cameraPlaceholder');
    if (ph) { ph.style.display = 'block'; ph.textContent = '点「检测机位」后选择一台查看快照'; }
    var st = document.getElementById('cameraStatus');
    if (st) { st.textContent = '未检测'; }
}

function cameraHtml() {
    return `<div class="tab-pane fade" id="camera">
        <div class="d-flex flex-wrap align-items-center gap-2 mb-2">
            <button class="btn btn-sm btn-outline-primary" data-ca-click="detectCamerasFalse">检测机位</button>
            <button class="btn btn-sm btn-outline-secondary" data-ca-click="detectCamerasTrue">重新检测</button>
            <select id="cameraSelect" class="form-select form-select-sm" style="max-width:320px" data-ca-change="onCameraPick">
                <option value="">未检测</option>
            </select>
            <select id="cameraResolution" class="form-select form-select-sm" style="max-width:170px" title="采集分辨率（越低越省 CPU）">
                <option value="1280x720">1280×720（默认）</option>
                <option value="960x540">960×540</option>
                <option value="640x480">640×480</option>
            </select>
            <span id="cameraStatus" class="small text-muted">未检测</span>
        </div>
        <div class="d-flex flex-wrap align-items-center gap-2 mb-2">
            <button class="btn btn-sm btn-warning" data-ca-click="applyCamera">应用机位 / 分辨率（会短暂中断识别）</button>
            <span class="small text-muted">切换后该设备摄像头线程重启，识别中断约 1–2 秒</span>
        </div>
        <div class="rounded p-2 text-center" style="background:#0f172a;min-height:240px">
            <img id="cameraShot" style="max-width:100%;max-height:260px;display:none">
            <div id="cameraPlaceholder" class="small text-muted py-5">点「检测机位」后选择一台查看快照</div>
        </div>
        <div class="form-text mt-2">
            远程预览是 1–2 fps 的低帧率快照，只用于核对该设备接的是哪台摄像头；
            分辨率默认 1280×720，可选更低档位（降低采集/预览开销；实测 CPU 主要耗在识别推理）。
            「应用」会让边缘端热重启采集（识别中断约 1–2 秒），机位和分辨率一起下发。
            切换要求云端与端侧界面都在线：端侧界面没运行时直接拒绝，配置不会改动；
            配置由端侧进程落盘，云端后台不直接写。
        </div>
    </div>`;
}

function detectCameras(refresh) {
    if (!currentCameraDevice) { return; }
    var st = document.getElementById('cameraStatus');
    var sel = document.getElementById('cameraSelect');
    if (st) { st.textContent = '检测中…（边缘端逐台试帧，约需数秒）'; }
    fetch('/api/device_cameras/' + currentCameraDevice + (refresh ? '?refresh=1' : ''))
        .then(r => r.json())
        .then(data => {
            if (!data.ok) {
                if (st) { st.textContent = data.message || '检测失败'; }
                return;
            }
            var active = data.active || {};
            var activeKey = (active.backend || 'usb') + ':' + (active.index || 0);
            cameraDemoMode = !!data.demo;
            sel.innerHTML = '';
            (data.cameras || []).forEach(function (c) {
                var key = c.backend + ':' + c.index;
                var stateTag = c.active ? (cameraDemoMode ? ' · 当前目标' : ' · 使用中') : '';
                var label = c.label + stateTag + (c.inferred ? '（由端侧指定）' : '');
                var opt = new Option(label, key);
                opt.dataset.key = key;
                sel.add(opt);
            });
            var transport = data.ipc ? '本机直连端侧 IPC'
                                     : '端侧界面未在线（只能只读预览，应用会被拒绝）';
            var modeNote = cameraDemoMode ? ' · 端侧演示兜底中（已自动后台重试，也可点应用立即重连）' : '';
            var resText = data.resolution ? (' · ' + data.resolution.width + '×' + data.resolution.height) : '';
            if (data.probing) {
                cameraBaseStatus = '仍在探测中，稍后点「重新检测」可刷新结果 · ' + transport + modeNote;
            } else {
                cameraBaseStatus = '检测到 ' + (data.cameras || []).length + ' 台 · 当前机位 '
                                  + activeKey + resText + ' · ' + transport + modeNote;
            }
            st.textContent = cameraBaseStatus;
            var pick = sel.querySelector('option[data-key="' + activeKey + '"]');
            if (pick) { pick.selected = true; }
            syncResolutionSelect(data.resolution, data.resolutions);
            onCameraPick();
        })
        .catch(function (err) {
            if (st) { st.textContent = '不可达：' + err; }
        });
}

function syncResolutionSelect(resolution, resolutions) {
    var sel = document.getElementById('cameraResolution');
    if (!sel) { return; }
    var list = resolutions && resolutions.length ? resolutions :
        [{width: 1280, height: 720}, {width: 960, height: 540}, {width: 640, height: 480}];
    var current = sel.value;
    sel.innerHTML = list.map(function (r) {
        var label = r.width + '×' + r.height + (r.width === 1280 && r.height === 720 ? '（默认）' : '');
        return '<option value="' + r.width + 'x' + r.height + '">' + label + '</option>';
    }).join('');
    var res = resolution || {};
    var want = (res.width || 1280) + 'x' + (res.height || 720);
    if (sel.querySelector('option[value="' + want + '"]')) {
        sel.value = want;
    } else if (sel.querySelector('option[value="' + current + '"]')) {
        sel.value = current;
    }
}

function onCameraPick() {
    stopCameraPoll();
    var sel = document.getElementById('cameraSelect');
    var key = sel ? sel.value : '';
    var shot = document.getElementById('cameraShot');
    var ph = document.getElementById('cameraPlaceholder');
    if (!key || !currentCameraDevice) { return; }
    if (ph) { ph.style.display = 'none'; }
    if (shot) { shot.style.display = 'block'; }
    var seq = cameraPollSeq;
    // 串行轮询：等上一张图加载完成（或失败/超时取消）后再排下一帧，杜绝请求叠加堆积服务端线程。
    function tick() {
        if (seq !== cameraPollSeq || !currentCameraDevice) { return; }
        if (document.hidden) {
            cameraTimer = setTimeout(tick, 3000);  // 后台标签页降频探测且不发图请求
            return;
        }
        pollSnapshot(key, seq, function () {
            if (seq !== cameraPollSeq) { return; }
            cameraTimer = setTimeout(tick, 900);
        });
    }
    tick();
}

function pollSnapshot(key, seq, done) {
    var shot = document.getElementById('cameraShot');
    if (!shot || !currentCameraDevice) { if (done && seq === cameraPollSeq) { done(); } return; }
    var finished = false;
    var watchdog = null;
    function finish() {
        if (finished) { return; }
        finished = true;
        if (watchdog) { clearTimeout(watchdog); watchdog = null; }
        // 上下文切换后旧工作不得再驱动新状态或排下一帧
        if (done && seq === cameraPollSeq) { done(); }
    }
    shot.onload = function () {
        if (seq !== cameraPollSeq) { finish(); return; }
        var stOk = document.getElementById('cameraStatus');
        // 之前若短暂失败显示过错误，恢复出图后自动把状态栏恢复为正常说明
        if (stOk && cameraBaseStatus && stOk.textContent !== cameraBaseStatus
                && stOk.textContent.indexOf('正在') !== 0
                && stOk.textContent.indexOf('应用') === -1) {
            stOk.textContent = cameraBaseStatus;
        }
        finish();
    };
    shot.onerror = function () {
        if (seq !== cameraPollSeq) { finish(); return; }
        var st = document.getElementById('cameraStatus');
        if (st) {
            st.textContent = cameraDemoMode
                ? '端侧演示兜底中，暂时未取到实时帧（后台正在自动重试，也可点「应用机位 / 分辨率」立即重连）'
                : '这台机位当前没有画面（端侧界面未运行或设备被占用）';
        }
        finish();
    };
    // 服务端 urlopen 超时 5s，浏览器端 15s 看门狗兜底取消仍挂起的加载后再排下一帧。
    watchdog = setTimeout(function () {
        if (seq !== cameraPollSeq) { finish(); return; }
        shot.onload = null;
        shot.onerror = null;
        shot.src = '';
        finish();
    }, 15000);
    shot.src = '/api/device_camera_snapshot/' + currentCameraDevice +
               '?key=' + encodeURIComponent(key) + '&t=' + Date.now();
}

function stopCameraPoll() {
    cameraPollSeq++;
    if (cameraTimer) { clearTimeout(cameraTimer); cameraTimer = null; }
    var shot = document.getElementById('cameraShot');
    if (shot) { shot.onload = null; shot.onerror = null; }
}

window.addEventListener('pagehide', function () { stopCameraPoll(); });

function applyCamera() {
    var sel = document.getElementById('cameraSelect');
    var key = sel ? sel.value : '';
    var st = document.getElementById('cameraStatus');
    if (!key || !currentCameraDevice) {
        if (st) { st.textContent = '先检测并选择一台机位'; }
        return;
    }
    var parts = key.split(':');
    var backend = parts[0] || 'usb';
    var index = parseInt(parts[1] || '0', 10);
    var resSel = document.getElementById('cameraResolution');
    var resParts = (resSel ? resSel.value : '1280x720').split('x');
    var width = parseInt(resParts[0], 10) || 1280;
    var height = parseInt(resParts[1], 10) || 720;
    var target = key + ' · ' + width + '×' + height;
    if (!confirm('应用会让该设备摄像头重启（识别中断约 1–2 秒），确认应用 ' + target + ' ？')) { return; }
    if (st) { st.textContent = '正在下发应用指令…'; }
    fetch('/api/device_camera_apply/' + currentCameraDevice, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({backend: backend, index: index, width: width, height: height})
    })
        .then(r => r.json())
        .then(function (data) {
            if (data.ok) {
                var how = '本机直连（端侧已回报执）';
                st.textContent = '已应用：' + (data.message || target) + ' · ' + how;
                stopCameraPoll();
                detectCameras(false);
            } else {
                st.textContent = '应用被拒绝：' + (data.message || '端侧界面不在线');
            }
        })
        .catch(function (err) { if (st) { st.textContent = '应用请求失败：' + err; } });
}

document.addEventListener('DOMContentLoaded', function () {
    var modal = document.getElementById('detailsModal');
    if (modal) {
        modal.addEventListener('hidden.bs.modal', stopCameraPoll);
        modal.addEventListener('shown.bs.modal', function () {
            if (document.querySelector('#detailsContent #camera')) { /* pane 已渲染 */ }
        });
    }
});
