/* Caos BioGuard · Web Admin 主题系统
 * 2 套主题：paper 暖纸日间 / carbon 石墨夜间
 * 支持旧版 <select id="themeSelect"> 与新版圆点切换器 #themeDots。
 * 旧主题键（obsidian/aurora/ember/daybreak）自动回落到 paper。
 */
(function () {
    'use strict';

    var KEY = 'caos-theme';
    var DEFAULT_THEME = 'paper';
    var THEMES = [
        { key: 'paper', label: '暖纸 · 日间', short: '暖纸' },
        { key: 'carbon', label: '石墨 · 夜间', short: '石墨' }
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
        return exists(attr) ? attr : DEFAULT_THEME;
    }

    function apply(key) {
        var valid = exists(key) ? key : DEFAULT_THEME;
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

        var metaTheme = document.querySelector('meta[name="theme-color"]');
        if (metaTheme) metaTheme.setAttribute('content', valid === 'carbon' ? '#151715' : '#f2efe7');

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