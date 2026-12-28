/* Externalized page script (strict script-src CSP compliant). */
(function () {
    const form = document.getElementById('generalForm');
    const box = document.getElementById('debug_mode');
    if (!form || !box) return;
    const initial = form.dataset.debug === '1';
    form.addEventListener('submit', function (ev) {
        if (box.checked === initial) return;
        const turningOn = box.checked;
        const msg = turningOn
            ? '开启开发模式会暴露调试器，且需要重启 Web 服务（页面会断开 3–8 秒）。继续？'
            : '切回生产模式需要重启 Web 服务（页面会断开 3–8 秒）。继续？';
        if (!window.confirm(msg)) {
            ev.preventDefault();
            box.checked = initial;
        }
    });
})();
