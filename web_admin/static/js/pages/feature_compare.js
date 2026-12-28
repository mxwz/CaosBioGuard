/* Externalized page script (strict script-src CSP compliant). */
const ACCEPT = {voiceprint: 'audio/wav,audio/x-wav', gait: 'video/mp4,video/*', signature: 'image/*'};
const modalitySel = document.getElementById('modality');

function syncInputs() {
    const face = modalitySel.value === 'face';
    document.getElementById('faceInputs').classList.toggle('d-none', !face);
    document.getElementById('probeInputs').classList.toggle('d-none', face);
    const probe = document.getElementById('probeFile');
    probe.accept = ACCEPT[modalitySel.value] || 'image/*';
}
modalitySel.addEventListener('change', syncInputs);
syncInputs();

function show(html) { document.getElementById('resultBox').innerHTML = html; }

document.getElementById('runCompare').addEventListener('click', async () => {
    const modality = modalitySel.value;
    const device = document.getElementById('deviceId').value.trim();
    const btn = document.getElementById('runCompare');
    btn.disabled = true;
    show('<span class="text-muted">比对中…</span>');
    try {
        if (modality === 'face') {
            const a = document.getElementById('faceA').files[0];
            const b = document.getElementById('faceB').files[0];
            if (!a || !b) throw new Error('请选择两张图片');
            const form = new FormData();
            form.append('image1', a); form.append('image2', b);
            const resp = await fetch('/api/face_compare', {method: 'POST', body: form});
            const data = await resp.json();
            if (!data.success) throw new Error(data.message || '比对失败');
            const sim = (data.similarity ?? data.score ?? 0);
            show(`<div class="display-6">${(sim * 100).toFixed(1)}%</div>
                  <div class="mt-2">${data.match || data.is_match ? '<span class="badge text-bg-success">判定为同一人</span>' : '<span class="badge text-bg-secondary">不是同一人</span>'}</div>
                  <pre class="small text-muted mt-3 mb-0">${JSON.stringify(data, null, 2)}</pre>`);
        } else {
            const file = document.getElementById('probeFile').files[0];
            if (!file) throw new Error('请选择探针样本');
            const form = new FormData();
            form.append('modality', modality);
            form.append('file', file);
            if (device) form.append('device_id', device);
            const th = document.getElementById('threshold').value;
            if (th) form.append('threshold', th);
            const resp = await fetch('/api/biometrics/verify', {method: 'POST', body: form});
            const data = await resp.json();
            if (data.status !== 'ok') throw new Error(data.error || '比对失败');
            const d = data.data || {};
            const matched = d.passed ?? d.matched;
            show(`${matched ? '<span class="badge text-bg-success">命中</span>' : '<span class="badge text-bg-secondary">未命中</span>'}
                  <div class="display-6 mt-2">${((d.score ?? 0) * 100).toFixed(1)}%</div>
                  <div class="mt-1">主体：<strong>${d.subject || '—'}</strong> · 阈值 ${d.threshold ?? '—'}</div>
                  <pre class="small text-muted mt-3 mb-0">${JSON.stringify(d, null, 2)}</pre>`);
        }
    } catch (e) {
        show(`<div class="alert alert-danger mb-0">${e.message}</div>`);
    } finally {
        btn.disabled = false;
    }
});
