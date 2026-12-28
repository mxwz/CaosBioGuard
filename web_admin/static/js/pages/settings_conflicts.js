/* Externalized page script (strict script-src CSP compliant). */
const KIND_LABEL = {
    'both_modified': '双方都修改',
    'local_added_remote_missing': '本地新增 / 云端不存在',
    'delete_vs_edit': '云端删除 / 本地修改'
};

function esc(value) {
    return String(value === null || value === undefined ? '' : value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function renderRow(key, local, remote) {
    const lv = JSON.stringify(local[key] ?? '');
    const rv = JSON.stringify(remote[key] ?? '');
    const diff = lv !== rv ? ' class="table-warning"' : '';
    return `<tr${diff}><td class="text-muted">${esc(key)}</td>
        <td><code>${esc(lv || '—')}</code></td>
        <td><code>${esc(rv || '—')}</code></td></tr>`;
}

async function loadConflicts() {
    const resp = await fetch('/api/sync/conflicts?status=pending');
    const box = document.getElementById('conflict_list');
    if (!resp.ok) { box.textContent = '需要登录后查看'; return; }
    const data = await resp.json();
    const rows = data.data || [];
    if (!rows.length) { box.innerHTML = '<div class="text-success">没有待处理冲突</div>'; return; }
    box.innerHTML = rows.map(item => {
        const local = item.local_payload || {};
        const remote = item.remote_payload || {};
        const keys = Array.from(new Set([...Object.keys(local), ...Object.keys(remote)]));
        const name = (item.object_key || '').split('\u0000')[0];
        const device = (item.object_key || '').split('\u0000')[1] || '';
        return `<div class="card mb-3">
            <div class="card-header d-flex justify-content-between">
                <span><strong>${esc(name)}</strong>
                    <span class="text-muted ms-2">${esc(device)}</span>
                    <span class="badge bg-warning text-dark ms-2">${esc(KIND_LABEL[item.kind] || item.kind)}</span></span>
                <span class="text-muted small">${new Date(item.created_at * 1000).toLocaleString()}</span>
            </div>
            <div class="card-body">
                <table class="table table-sm mb-3">
                    <thead><tr><th style="width:22%">字段</th><th>本地版本</th><th>云端版本</th></tr></thead>
                    <tbody>${keys.map(k => renderRow(k, local, remote)).join('')}</tbody>
                </table>
                <button class="btn btn-sm btn-outline-primary" data-ca-click="resolveKeepLocal" data-p0="${item.id}">保留本地（下发边缘执行）</button>
                <button class="btn btn-sm btn-outline-secondary ms-2" data-ca-click="resolveUseRemote" data-p0="${item.id}">采用云端（下发边缘执行）</button>
                <div class="form-text mt-2" id="msg_${item.id}"></div>
            </div>
        </div>`;
    }).join('');
}

async function resolveConflict(id, resolution) {
    const resp = await fetch(`/api/sync/conflicts/${id}/resolve`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({resolution})
    });
    const data = await resp.json();
    const box = document.getElementById(`msg_${id}`);
    if (resp.ok && data.status === 'queued') {
        box.textContent = '已下发命令，等待边缘执行；执行成功后此条才会消失。';
        return;
    }
    if (resp.ok) { loadConflicts(); }
    else if (box) { box.textContent = data.message || '操作失败'; }
}
loadConflicts();
