/* Externalized page script (strict script-src CSP compliant). */
document.getElementById('pinResetBtn')?.addEventListener('click', async function () {
    if (!confirm('确认清空端侧管理员 PIN？清空后现场从管理员入口进入时会要求重新设置 4–8 位 PIN。')) {
        return;
    }
    const out = document.getElementById('pinResetResult');
    out.className = 'small text-muted mt-2';
    out.textContent = '正在执行…';
    try {
        const resp = await fetch('/api/local_pin_reset', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: '{}'
        });
        let data = {};
        try { data = await resp.json(); } catch (e) { data = {}; }
        const ok = resp.ok && data.ok;
        out.className = ok ? 'small text-success mt-2' : 'small text-danger mt-2';
        out.textContent = (ok ? '✔ ' : '✖ ') + (data.message || ('HTTP ' + resp.status));
    } catch (e) {
        out.className = 'small text-danger mt-2';
        out.textContent = '请求失败：' + e;
    }
});
