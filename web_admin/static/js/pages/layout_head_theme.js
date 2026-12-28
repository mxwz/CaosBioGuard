/* Externalized page script (strict script-src CSP compliant). */
        (function () {
            try {
                var valid = { deepbio: 1, bridge: 1, titanium: 1, amber: 1, midnight: 1 };
                var alias = { paper: 'amber', carbon: 'midnight', obsidian: 'amber', aurora: 'midnight', ember: 'amber', daybreak: 'amber' };
                var q = new URLSearchParams(location.search).get('theme');
                var t = q || localStorage.getItem('caos-theme');
                if (!valid[t]) { t = alias[t]; }
                if (!valid[t]) { t = null; }
                if (!q) {
                    try {
                        var migrated = localStorage.getItem('caos-theme-deck-v1');
                        if (!migrated && (!t || t === 'amber')) {
                            t = 'deepbio';
                            localStorage.setItem('caos-theme-deck-v1', 'auto');
                            localStorage.setItem('caos-theme', t);
                        } else if (!migrated) {
                            localStorage.setItem('caos-theme-deck-v1', 'auto');
                        }
                    } catch (e2) {}
                }
                if (!t) { t = 'deepbio'; }
                if (q) { try { localStorage.setItem('caos-theme', t); } catch (e3) {} }
                document.documentElement.setAttribute('data-theme', t);
                if (t === 'deepbio' || t === 'bridge' || t === 'titanium') {
                    document.documentElement.setAttribute('data-deck', '1');
                }
            } catch (e) {
                document.documentElement.setAttribute('data-theme', 'deepbio');
                document.documentElement.setAttribute('data-deck', '1');
            }
        })();
    
