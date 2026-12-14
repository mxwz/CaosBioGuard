/* Caos BioGuard · Web Admin 主题系统
 * 4 套主题：obsidian 深空青 / aurora 极光紫 / ember 熔金橙 / daybreak 晨雾白
 * 支持旧版 <select id="themeSelect"> 与新版圆点切换器 #themeDots。
 */
(function () {
    'use strict';

    var KEY = 'caos-theme';
    var THEMES = [
        { key: 'obsidian', label: '深空青 · Obsidian', short: '深空青' },
        { key: 'aurora', label: '极光紫 · Aurora', short: '极光紫' },
        { key: 'ember', label: '熔金橙 · Ember', short: '熔金橙' },
        { key: 'daybreak', label: '晨雾白 · Daybreak', short: '晨雾白' }
    ];

    function exists(key) {
        return THEMES.some(function (t) { return t.key === key; });
    }

    function queryTheme() {
        try {
            var q = new URLSearchParams(window.location.search).get('theme');
            return q && exists(q) ? q : null;
        } catch (e) {
            return null;
        }
    }

    function current() {
        var fromQuery = queryTheme();
        if (fromQuery) {
            try { localStorage.setItem(KEY, fromQuery); } catch (e) { /* ignore */ }
            return fromQuery;
        }
        try {
            var stored = localStorage.getItem(KEY);
            if (stored && exists(stored)) return stored;
        } catch (e) { /* ignore */ }
        var attr = document.documentElement.getAttribute('data-theme');
        return exists(attr) ? attr : 'obsidian';
    }

    function apply(key) {
        var valid = exists(key) ? key : 'obsidian';
        document.documentElement.setAttribute('data-theme', valid);
        try { localStorage.setItem(KEY, valid); } catch (e) { /* ignore */ }

        var sel = document.getElementById('themeSelect');
        if (sel && sel.value !== valid) sel.value = valid;

        document.querySelectorAll('.theme-dot').forEach(function (dot) {
            var dotKey = dot.getAttribute('data-theme-key');
            var on = dotKey === valid;
            dot.setAttribute('aria-pressed', on ? 'true' : 'false');
            var meta = THEMES.filter(function (t) { return t.key === dotKey; })[0];
            dot.title = meta ? meta.label : '';
        });

        window.dispatchEvent(new CustomEvent('caos:theme', { detail: valid }));
    }

    function bind() {
        var sel = document.getElementById('themeSelect');
        if (sel && !sel.dataset.bound) {
            sel.innerHTML = THEMES.map(function (t) {
                return '<option value="' + t.key + '">' + t.label + '</option>';
            }).join('');
            sel.value = current();
            sel.addEventListener('change', function () { apply(sel.value); });
            sel.dataset.bound = '1';
        }

        document.querySelectorAll('.theme-dot').forEach(function (dot) {
            if (dot.dataset.bound) return;
            dot.dataset.bound = '1';
            dot.addEventListener('click', function () {
                apply(dot.getAttribute('data-theme-key'));
            });
        });

        apply(current());
    }

    // 兼容旧调用
    window.CaosTheme = { apply: apply, current: current, themes: THEMES };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bind);
    } else {
        bind();
    }
})();
