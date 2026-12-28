/* Externalized page script (strict script-src CSP compliant). */
async function loadLocalCamera(refresh) {
    const st = document.getElementById('localCameraStatus');
    const sel = document.getElementById('localCameraResolution');
    const btn = document.getElementById('localCameraApplyBtn');
    if (st) st.textContent = refresh ? '检测中…（端侧逐台试帧，约需数秒）' : '正在读取…';
    try {
        const resp = await fetch('/api/local_cameras' + (refresh ? '?refresh=1' : ''));
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
            if (st) st.textContent = '读取失败：' + (data.message || resp.status);
            return;
        }
        window.localCameraState = data;
        const res = data.resolution || {};
        const want = (res.width || 1280) + 'x' + (res.height || 720);
        if (sel) {
            if (data.resolutions && data.resolutions.length) {
                sel.innerHTML = data.resolutions.map(function (r) {
                    const label = r.width + '×' + r.height + (r.width === 1280 && r.height === 720 ? '（默认）' : '');
                    return '<option value="' + r.width + 'x' + r.height + '">' + label + '</option>';
                }).join('');
            }
            if (sel.querySelector('option[value="' + want + '"]')) sel.value = want;
        }
        const active = data.active || {};
        const activeText = (active.backend || 'usb') + ':' + (active.index || 0);
        const transport = data.ipc ? '端侧界面在线' : '端侧界面未在线（应用会被拒绝）';
        if (st) {
            st.textContent = '当前机位 ' + activeText + ' · ' + want
                + ' · ' + transport + (data.demo ? ' · 演示模式（内置动画）' : '');
        }
        if (btn) btn.disabled = !!data.demo;
    } catch (err) {
        if (st) st.textContent = '读取失败：' + err;
    }
}

async function applyLocalCameraResolution() {
    const st = document.getElementById('localCameraStatus');
    const sel = document.getElementById('localCameraResolution');
    const state = window.localCameraState;
    if (!state) { await loadLocalCamera(false); return; }
    const active = state.active || {};
    const parts = (sel ? sel.value : '1280x720').split('x');
    const width = parseInt(parts[0], 10) || 1280;
    const height = parseInt(parts[1], 10) || 720;
    if (!confirm('应用会让摄像头采集重启（识别中断约 1–2 秒），确认改为 ' + width + '×' + height + ' ？')) return;
    if (st) st.textContent = '正在下发…';
    try {
        const resp = await fetch('/api/local_camera_apply', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({backend: active.backend, index: active.index,
                                  width: width, height: height})
        });
        const data = await resp.json();
        if (st) st.textContent = data.ok ? ('已应用：' + (data.message || ''))
                                         : ('应用被拒绝：' + (data.message || resp.status));
        if (data.ok) loadLocalCamera(false);
    } catch (err) {
        if (st) st.textContent = '应用失败：' + err;
    }
}

loadLocalCamera(false);
