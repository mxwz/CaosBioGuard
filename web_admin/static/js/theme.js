/* Caos BioGuard · Web Admin 主题系统
 * 5 套主题：
 *   deepbio  墨绿深空 · 生物识别舱（默认，科幻仪器）
 *   bridge   冷黑舰桥 · 战术 HUD
 *   titanium 钛白冷银 · 光学实验室
 *   amber    琥珀 · 日间（原橘猫品牌日间主题）
 *   midnight 墨夜 · 夜间（原墨夜夜间主题）
 * 前三套标记 data-deck="1" 启用 Biometric Deck 仪器设计系统；后两套完整保留原视觉。
 * 支持新版仪器主题拨盘 [data-theme-picker]、旧圆点 .theme-dot 与旧 <select id="themeSelect">。
 * 旧主题键（obsidian/aurora/ember/daybreak/paper/carbon）自动归一化。
 */
(function () {
    'use strict';

    var KEY = 'caos-theme';
    var MIGRATE_KEY = 'caos-theme-deck-v1';
    var DEFAULT_THEME = 'deepbio';
    var THEMES = [
        {
            key: 'deepbio',
            label: '墨绿深空 · 生物识别舱',
            short: '墨绿深空',
            code: 'BIO-SPHERE',
            bg: '#060e0c',
            deck: true,
            colors: ['#0c1a16', '#3ee6be', '#e5a75a']
        },
        {
            key: 'bridge',
            label: '冷黑舰桥 · 战术 HUD',
            short: '冷黑舰桥',
            code: 'TAC-HUD',
            bg: '#080b10',
            deck: true,
            colors: ['#0f151e', '#5cd6ff', '#f5b942']
        },
        {
            key: 'titanium',
            label: '钛白冷银 · 光学实验室',
            short: '钛白冷银',
            code: 'OPTICS-LAB',
            bg: '#eef1f5',
            deck: true,
            colors: ['#f9fbfd', '#0d8a7b', '#101d2b']
        },
        {
            key: 'amber',
            label: '琥珀 · 日间',
            short: '琥珀',
            code: 'AMBER-CLASSIC',
            bg: '#efe6d4',
            deck: false,
            colors: ['#f7efe1', '#c4601c', '#14544e']
        },
        {
            key: 'midnight',
            label: '墨夜 · 夜间',
            short: '墨夜',
            code: 'MIDNIGHT',
            bg: '#0b1916',
            deck: false,
            colors: ['#142a24', '#eda55a', '#6eb594']
        }
    ];
    var ALIASES = {
        paper: 'amber',
        carbon: 'midnight',
        obsidian: 'amber',
        aurora: 'midnight',
        ember: 'amber',
        daybreak: 'amber'
    };

    function exists(key) {
        return THEMES.some(function (t) { return t.key === key; });
    }

    function normalize(key) {
        if (!key) return null;
        if (exists(key)) return key;
        if (ALIASES[key]) return ALIASES[key];
        return null;
    }

    function metaOf(key) {
        for (var i = 0; i < THEMES.length; i++) {
            if (THEMES[i].key === key) return THEMES[i];
        }
        return THEMES[0];
    }

    function isDeckTheme(key) {
        return !!metaOf(normalize(key) || DEFAULT_THEME).deck;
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
            var migrated = localStorage.getItem(MIGRATE_KEY);
            // 一次性迁移：旧版默认 amber 且未显式改过主题的用户切到新默认 deepbio；
            // 用户之后在拨盘里手动选过主题（migrated === 'user'）则永远尊重其选择。
            if (!migrated) {
                if (!stored || stored === 'amber') {
                    stored = DEFAULT_THEME;
                    localStorage.setItem(MIGRATE_KEY, 'auto');
                }
                localStorage.setItem(KEY, stored || DEFAULT_THEME);
            }
            if (stored) return stored;
        } catch (e) { /* ignore */ }
        return normalize(document.documentElement.getAttribute('data-theme')) || DEFAULT_THEME;
    }

    function syncPicker(valid, meta) {
        document.querySelectorAll('[data-theme-picker]').forEach(function (picker) {
            var curLabel = picker.querySelector('[data-tp-current-label]');
            var curCode = picker.querySelector('[data-tp-current-code]');
            var swatch = picker.querySelector('.deck-tp-swatch');
            if (curLabel) curLabel.textContent = meta.short;
            if (curCode) curCode.textContent = meta.code;
            if (swatch) {
                swatch.style.setProperty('--tp-c1', meta.colors[0]);
                swatch.style.setProperty('--tp-c2', meta.colors[1]);
                swatch.style.setProperty('--tp-c3', meta.colors[2]);
            }
            picker.querySelectorAll('[data-pick-theme]').forEach(function (opt) {
                var on = opt.getAttribute('data-pick-theme') === valid;
                opt.classList.toggle('is-active', on);
                opt.setAttribute('aria-pressed', on ? 'true' : 'false');
            });
        });
    }

    function apply(key, fromUser) {
        var valid = normalize(key) || DEFAULT_THEME;
        var meta = metaOf(valid);
        document.documentElement.setAttribute('data-theme', valid);
        if (meta.deck) document.documentElement.setAttribute('data-deck', '1');
        else document.documentElement.removeAttribute('data-deck');
        var vtOverride = document.getElementById('deckVtOverride');
        if (vtOverride) vtOverride.disabled = !meta.deck;

        try {
            localStorage.setItem(KEY, valid);
            if (fromUser !== false) localStorage.setItem(MIGRATE_KEY, 'user');
        } catch (e) { /* ignore */ }

        var sel = document.getElementById('themeSelect');
        if (sel && sel.value !== valid) sel.value = valid;

        document.querySelectorAll('.theme-dot').forEach(function (dot) {
            var dotKey = dot.getAttribute('data-theme-key');
            var on = dotKey === valid;
            dot.setAttribute('aria-pressed', on ? 'true' : 'false');
            dot.title = metaOf(dotKey).label;
        });

        syncPicker(valid, meta);

        var metaTheme = document.querySelector('meta[name="theme-color"]');
        if (metaTheme) metaTheme.setAttribute('content', meta.bg);

        window.dispatchEvent(new CustomEvent('caos:theme', { detail: valid }));
    }

    function renderPickerList(picker) {
        var list = picker.querySelector('[data-tp-list]');
        if (!list || list.dataset.rendered) return;
        list.innerHTML = THEMES.map(function (t) {
            var bg = t.colors[0], a1 = t.colors[1], a2 = t.colors[2];
            return (
                '<button type="button" class="deck-theme-opt" role="option" data-pick-theme="' + t.key + '" aria-pressed="false">' +
                    '<span class="deck-opt-swatch" aria-hidden="true" style="background: linear-gradient(135deg, ' + bg + ' 0 52%, ' + a1 + ' 52% 82%, ' + a2 + ' 82% 100%); border-color: ' + a1 + '55;"></span>' +
                    '<span class="deck-opt-text">' +
                        '<span class="deck-opt-title">' + t.label + '</span>' +
                        '<span class="deck-opt-code">' + t.code + '</span>' +
                    '</span>' +
                    '<span class="deck-opt-tick" aria-hidden="true"></span>' +
                '</button>'
            );
        }).join('');
        list.dataset.rendered = '1';

        list.querySelectorAll('[data-pick-theme]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                apply(btn.getAttribute('data-pick-theme'), true);
                closePicker(picker, true);
            });
        });
    }

    function closePicker(picker, restoreFocus) {
        picker.classList.remove('is-open');
        var toggle = picker.querySelector('[data-tp-toggle]');
        if (toggle) {
            toggle.setAttribute('aria-expanded', 'false');
            if (restoreFocus) toggle.focus();
        }
        var menu = picker.querySelector('.deck-tp-menu');
        if (menu) menu.setAttribute('aria-hidden', 'true');
    }

    function bindPicker(picker) {
        if (picker.dataset.bound) return;
        picker.dataset.bound = '1';
        renderPickerList(picker);

        var toggle = picker.querySelector('[data-tp-toggle]');
        var menu = picker.querySelector('.deck-tp-menu');
        if (!toggle || !menu) return;

        toggle.addEventListener('click', function (ev) {
            ev.stopPropagation();
            var open = !picker.classList.contains('is-open');
            document.querySelectorAll('[data-theme-picker].is-open').forEach(function (other) {
                if (other !== picker) closePicker(other, false);
            });
            picker.classList.toggle('is-open', open);
            toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
            menu.setAttribute('aria-hidden', open ? 'false' : 'true');
        });

        document.addEventListener('keydown', function (ev) {
            if (ev.key === 'Escape' && picker.classList.contains('is-open')) {
                ev.stopPropagation();
                closePicker(picker, true);
            }
        });

        document.addEventListener('click', function (ev) {
            if (picker.classList.contains('is-open') && !picker.contains(ev.target)) {
                closePicker(picker, false);
            }
        });
    }

    function bind() {
        var sel = document.getElementById('themeSelect');
        if (sel && !sel.dataset.bound) {
            sel.innerHTML = THEMES.map(function (t) {
                return '<option value="' + t.key + '">' + t.label + '</option>';
            }).join('');
            sel.value = current();
            sel.addEventListener('change', function () { apply(sel.value, true); });
            sel.dataset.bound = '1';
        }

        document.querySelectorAll('.theme-dot').forEach(function (dot) {
            if (dot.dataset.bound) return;
            dot.dataset.bound = '1';
            dot.addEventListener('click', function () {
                apply(dot.getAttribute('data-theme-key'), true);
            });
        });

        document.querySelectorAll('[data-theme-picker]').forEach(bindPicker);

        apply(current(), false);
    }

    // 兼容旧调用
    window.CaosTheme = {
        apply: function (key) { apply(key, true); },
        current: current,
        isDeck: isDeckTheme,
        themes: THEMES
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bind);
    } else {
        bind();
    }
})();
