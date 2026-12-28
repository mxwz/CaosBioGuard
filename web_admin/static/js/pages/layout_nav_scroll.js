/* Externalized page script (strict script-src CSP compliant). */
        // 侧栏滚动位置：放在侧栏之后立即恢复，赶在首屏绘制之前，避免每次切页菜单跳回顶部
        (function () {
            try {
                var el = document.getElementById('sidebarNav');
                var y = sessionStorage.getItem('caos-nav-scroll');
                if (el && y) el.scrollTop = parseInt(y, 10) || 0;
            } catch (e) { /* ignore */ }
        })();
    
