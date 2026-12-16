/* Caos BioGuard · Web Admin 交互层
 * 负责：侧边栏折叠 / 移动端抽屉 / 折叠菜单记忆 / 顶栏时钟 / 数字滚动 / 环形进度。
 * 不依赖 jQuery，加载于布局末尾。
 */
(function () {
    'use strict';

    var body = document.body;
    var RAIL_KEY = 'caos-rail-collapsed';
    var COOKIE_MAX_AGE = 31536000;
    var mqMobile = window.matchMedia('(max-width: 992px)');
    var reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    // 折叠状态与二级菜单开合写 Cookie：服务端下次渲染直接带上类名/aria，
    // 整页切换时不会出现「先收起、再被 JS 展开」的闪动。
    function readCookie(name) {
        try {
            var parts = document.cookie ? document.cookie.split('; ') : [];
            for (var i = 0; i < parts.length; i++) {
                var idx = parts[i].indexOf('=');
                if (idx > 0 && parts[i].slice(0, idx) === name) {
                    return decodeURIComponent(parts[i].slice(idx + 1));
                }
            }
        } catch (e) { /* ignore */ }
        return null;
    }

    function writeCookie(name, value) {
        try {
            document.cookie = name + '=' + encodeURIComponent(String(value)) +
                '; path=/; max-age=' + COOKIE_MAX_AGE + '; SameSite=Lax';
        } catch (e) { /* ignore */ }
    }

    // ---------- 弹窗统一直挂到 body ----------
    // 页面入场动画、卡片 transform 等都会给祖先造出层叠上下文，
    // 让 position:fixed 的 .modal 被 body 上的 .modal-backdrop 盖住，看起来“点不动”。
    // 把 .modal 提出来是最稳的做法，和 Bootstrap 文档里“弹窗放 body 末尾”一致。
    document.querySelectorAll('.modal').forEach(function (modal) {
        if (modal.parentElement !== body) {
            body.appendChild(modal);
        }
    });

    function isMobile() {
        return mqMobile.matches;
    }

    function setRail(collapsed) {
        var next = !!collapsed && !isMobile();
        body.classList.toggle('rail-collapsed', next);
        try { localStorage.setItem(RAIL_KEY, next ? '1' : '0'); } catch (e) { /* ignore */ }
        writeCookie('caos_rail', next ? '1' : '0');
    }

    // 供 layout 里的行内按钮调用
    window.CaosNav = { setRail: setRail };

    // ---------- 恢复折叠状态 ----------
    // 正常情况下服务端已按 Cookie 渲染好 body.rail-collapsed；
    // 这里只负责把旧版只存在 localStorage 的状态迁移成 Cookie，避免首屏二次变形。
    try {
        if (readCookie('caos_rail') === null && localStorage.getItem(RAIL_KEY) === '1' && !isMobile()) {
            body.classList.add('rail-collapsed');
            writeCookie('caos_rail', '1');
        }
    } catch (e) { /* ignore */ }

    // ---------- 侧边栏开合 ----------
    var toggleBtn = document.getElementById('sidebarToggle');
    if (toggleBtn) {
        toggleBtn.addEventListener('click', function () {
            if (isMobile()) {
                body.classList.toggle('nav-open');
            } else {
                setRail(!body.classList.contains('rail-collapsed'));
            }
        });
    }

    var closeBtn = document.getElementById('sidebarClose');
    if (closeBtn) {
        closeBtn.addEventListener('click', function () { body.classList.remove('nav-open'); });
    }

    var scrim = document.getElementById('sidebarScrim');
    if (scrim) {
        scrim.addEventListener('click', function () { body.classList.remove('nav-open'); });
    }

    document.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape') body.classList.remove('nav-open');
    });

    // 移动端点击导航后收起抽屉
    document.querySelectorAll('.sidebar a[href]').forEach(function (link) {
        link.addEventListener('click', function () {
            if (isMobile() && !link.matches('[data-bs-toggle]')) {
                body.classList.remove('nav-open');
            }
        });
    });

    // 折叠态下点击分组 → 先展开导轨
    document.querySelectorAll('.sidebar [data-bs-toggle="collapse"]').forEach(function (link) {
        link.addEventListener('click', function () {
            if (!isMobile() && body.classList.contains('rail-collapsed')) {
                setRail(false);
            }
        });
    });

    // ---------- 折叠菜单记忆 ----------
    document.querySelectorAll('.sidebar .collapse[data-persist-key]').forEach(function (pane) {
        var persist = pane.getAttribute('data-persist-key');
        var key = 'caos-collapse-' + persist;
        var cookie = 'caos_sub_' + persist;
        var trigger = document.querySelector('.sidebar [data-bs-target="#' + pane.id + '"], .sidebar [href="#' + pane.id + '"]');
        try {
            // 服务端已按 Cookie 渲染 show / aria-expanded；Cookie 为空时才从旧版 localStorage 迁移一次
            if (readCookie(cookie) === null && localStorage.getItem(key) === '1') {
                writeCookie(cookie, '1');
                if (!pane.classList.contains('show')) {
                    pane.classList.add('show');
                    if (trigger) trigger.setAttribute('aria-expanded', 'true');
                }
            }
        } catch (e) { /* ignore */ }

        if (!window.bootstrap || !window.bootstrap.Collapse) return;

        pane.addEventListener('shown.bs.collapse', function () {
            try { localStorage.setItem(key, '1'); } catch (e) { /* ignore */ }
            writeCookie(cookie, '1');
        });
        pane.addEventListener('hidden.bs.collapse', function () {
            try { localStorage.setItem(key, '0'); } catch (e) { /* ignore */ }
            writeCookie(cookie, '0');
        });
    });

    // ---------- 侧栏滚动位置 ----------
    // 菜单是整页跳转，浏览器会把侧栏滚动条重置到顶部；记进 sessionStorage，
    // layout 中紧跟侧栏的内联脚本会在首屏绘制前恢复。
    var navPane = document.getElementById('sidebarNav');
    if (navPane) {
        var saveNavScroll = function () {
            try { sessionStorage.setItem('caos-nav-scroll', String(Math.round(navPane.scrollTop))); } catch (e) { /* ignore */ }
        };
        navPane.addEventListener('scroll', saveNavScroll, { passive: true });
        window.addEventListener('pagehide', saveNavScroll);
    }

    // ---------- 顶栏时钟 ----------
    var timeEl = document.getElementById('tbTime');
    var dateEl = document.getElementById('tbDate');
    if (timeEl || dateEl) {
        var WEEK = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
        var tick = function () {
            var now = new Date();
            var hh = String(now.getHours()).padStart(2, '0');
            var mm = String(now.getMinutes()).padStart(2, '0');
            var ss = String(now.getSeconds()).padStart(2, '0');
            if (timeEl) timeEl.textContent = hh + ':' + mm + ':' + ss;
            if (dateEl) dateEl.textContent = (now.getMonth() + 1) + '月' + now.getDate() + '日 · ' + WEEK[now.getDay()];
        };
        tick();
        setInterval(tick, 1000);
    }

    // ---------- 问候语 ----------
    var greetEl = document.getElementById('dashGreeting');
    if (greetEl) {
        var hour = new Date().getHours();
        greetEl.textContent = hour < 6 ? '夜深了' : hour < 12 ? '早上好' : hour < 18 ? '下午好' : '晚上好';
    }

    // ---------- 数字滚动 ----------
    document.querySelectorAll('.js-count').forEach(function (el) {
        var raw = el.getAttribute('data-value');
        var target = Number(raw);
        if (!isFinite(target) || reduceMotion) {
            if (isFinite(target)) el.textContent = target.toLocaleString('zh-CN');
            return;
        }
        var start = null;
        var duration = 1100;
        var step = function (ts) {
            if (start === null) start = ts;
            var p = Math.min(1, (ts - start) / duration);
            var eased = 1 - Math.pow(1 - p, 3);
            el.textContent = Math.round(target * eased).toLocaleString('zh-CN');
            if (p < 1) window.requestAnimationFrame(step);
        };
        el.textContent = '0';
        window.requestAnimationFrame(step);
    });

    // ---------- 环形进度 ----------
    var rings = document.querySelectorAll('.ring[data-value]');
    if (rings.length) {
        window.setTimeout(function () {
            rings.forEach(function (ring) {
                var v = Number(ring.getAttribute('data-value'));
                if (!isFinite(v)) return;
                ring.style.setProperty('--ring-p', String(Math.max(0, Math.min(100, v))));
            });
        }, reduceMotion ? 0 : 120);
    }

    // ---------- 清理日志里的 ANSI 转义 ----------
    document.querySelectorAll('.log-msg').forEach(function (el) {
        el.textContent = el.textContent
            .replace(/\u001b\[[0-9;?]*[ -\/]*[@-~]/g, '')
            .replace(/\[[0-9;]*m/g, '');
    });

    // ---------- 文件选择控件 ----------
    function enhanceFileFields() {
        document.querySelectorAll('input[type="file"]').forEach(function (input) {
            if (input.dataset.caosFile || !input.parentNode) return;
            // 模板里 hidden / d-none 的文件框由自定义按钮触发，不能再套一层可见的“选择文件”
            if (input.hidden || input.classList.contains('d-none')) return;
            var computed = window.getComputedStyle ? window.getComputedStyle(input) : null;
            if (computed && (computed.display === 'none' || computed.visibility === 'hidden')) return;
            input.dataset.caosFile = '1';

            var field = document.createElement('div');
            field.className = 'file-field';

            var btn = document.createElement('span');
            btn.className = 'file-field-btn';
            btn.innerHTML = '<i class="fas fa-folder-open"></i><span>选择文件</span>';

            var name = document.createElement('span');
            name.className = 'file-field-name';
            name.textContent = '未选择文件';

            input.parentNode.insertBefore(field, input);
            field.appendChild(btn);
            field.appendChild(name);
            field.appendChild(input);
            input.classList.add('file-field-input');

            input.addEventListener('change', function () {
                var files = input.files;
                if (files && files.length) {
                    name.textContent = files.length > 1 ? (files.length + ' 个文件') : files[0].name;
                    name.classList.add('has-file');
                } else {
                    name.textContent = '未选择文件';
                    name.classList.remove('has-file');
                }
            });
        });
    }

    enhanceFileFields();

    if (window.MutationObserver) {
        var fileObserver = new MutationObserver(function () { enhanceFileFields(); });
        fileObserver.observe(document.body, { childList: true, subtree: true });
    }
})();
