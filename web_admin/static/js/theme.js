/* Caos BioGuard · Web Admin 主题系统
 * 2 套主题：amber 琥珀日间（默认，品牌橘猫+盾牌）/ midnight 墨夜夜间
 * 支持旧版 <select id="themeSelect"> 与新版圆点切换器 #themeDots。
 * 旧主题键（obsidian/aurora/ember/daybreak/paper/carbon）自动归一化到 amber / midnight。
 */
(function () {
    'use strict';

    var KEY = 'caos-theme';
    var DEFAULT_THEME = 'amber';
    var THEMES = [
        { key: 'amber', label: '琥珀 · 日间', short: '琥珀' },
        { key: 'midnight', label: '墨夜 · 夜间', short: '墨夜' }
    ];
    var ALIASES = {
        paper: 'amber',
        carbon: 'midnight',
        obsidian: 'amber',
        aurora: 'midnight',
        ember: 'amber',
        daybreak: 'amber'
    };

    function normalize(key) {
        if (!key) return null;
        if (exists(key)) return key;
        if (ALIASES[key]) return ALIASES[key];
        return null;
    }

    function exists(key) {
        return THEMES.some(function (t) { return t.key === key; });
    }

    function queryTheme() {
        try {
            var q = new URLSearchParams(window.location.search).get('theme');
            return normalize(q);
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
            var stored = normalize(localStorage.getItem(KEY));
            if (stored) return stored;
        } catch (e) { /* ignore */ }
        return normalize(document.documentElement.getAttribute('data-theme')) || DEFAULT_THEME;
    }

    function apply(key) {
        var valid = normalize(key) || DEFAULT_THEME;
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
        if (metaTheme) metaTheme.setAttribute('content', valid === 'midnight' ? '#0b1916' : '#efe6d4');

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