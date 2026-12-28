/* Externalized page script (strict script-src CSP compliant). */
    // 低频自动刷新，并保留滚动位置，避免阅读日志时被频繁打断
    var consoleEl = document.querySelector('.log-console');
    if (consoleEl) {
        var saved = sessionStorage.getItem('caos-log-scroll');
        if (saved !== null) consoleEl.scrollTop = parseInt(saved, 10) || 0;
        consoleEl.addEventListener('scroll', function () {
            try { sessionStorage.setItem('caos-log-scroll', String(consoleEl.scrollTop)); } catch (e) {}
        });
    }
    setTimeout(function () {
        if (!document.querySelector('.modal.show')) {
            location.reload();
        }
    }, 30000);

    function confirmClear() {
        if (confirm('确定要清空所有系统日志吗？')) {
            return confirm('此操作不可撤销，请再次确认是否继续？');
        }
        return false;
    }
