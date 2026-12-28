/* Caos BioGuard · Biometric Deck 仪器交互层
 * 仅在 html[data-deck="1"]（deepbio / bridge / titanium）时启用视觉画布与导轨联动；
 * 切回 amber / midnight 时完整停止 RAF 循环并清理动态状态。
 */
(function () {
    'use strict';

    var THEME_COLORS = {
        deepbio: {
            c1: '62, 230, 190',
            c2: '229, 167, 90',
            sig: '62, 230, 190',
            accentHex: '#3ee6be',
            reticle: 'rgba(62, 230, 190, 0.13)',
            ringDim: 'rgba(62, 230, 190, 0.08)',
            label: 'rgba(150, 220, 198, 0.42)'
        },
        bridge: {
            c1: '92, 214, 255',
            c2: '245, 185, 66',
            sig: '92, 214, 255',
            accentHex: '#5cd6ff',
            reticle: 'rgba(92, 214, 255, 0.14)',
            ringDim: 'rgba(92, 214, 255, 0.08)',
            label: 'rgba(165, 214, 245, 0.45)'
        },
        titanium: {
            c1: '13, 138, 123',
            c2: '194, 109, 29',
            sig: '13, 138, 123',
            accentHex: '#0d8a7b',
            reticle: 'rgba(20, 110, 105, 0.22)',
            ringDim: 'rgba(20, 110, 105, 0.12)',
            label: 'rgba(90, 215, 205, 0.55)'
        }
    };

    var mqReduced = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : { matches: false };
    var mqDesktop = window.matchMedia ? window.matchMedia('(min-width: 993px)') : { matches: true };

    function isDeck() {
        return document.documentElement.getAttribute('data-deck') === '1';
    }

    function themeKey() {
        var t = document.documentElement.getAttribute('data-theme') || 'deepbio';
        return THEME_COLORS[t] ? t : 'deepbio';
    }

    function setSessionFlag(key, val) {
        try { sessionStorage.setItem(key, val); } catch (e) { /* ignore */ }
    }

    function getSessionFlag(key) {
        try { return sessionStorage.getItem(key); } catch (e) { return null; }
    }

    /* ---------- 1. Deck 导轨坞默认态与记忆 ---------- */
    function syncRailOnDeck() {
        if (!isDeck() || !document.getElementById('sidebarMenu')) return;
        if (!mqDesktop.matches) return;
        var pref = getSessionFlag('caos-deck-rail-open');
        // 首次进入 Deck 默认使用 76px 模块导轨坞；用户展开后本标签页内保持展开
        if (pref === null) {
            pref = '0';
            setSessionFlag('caos-deck-rail-open', '0');
        }
        var wantCollapsed = pref !== '1';
        if (document.body.classList.contains('rail-collapsed') !== wantCollapsed) {
            if (window.CaosNav && typeof window.CaosNav.setRail === 'function') {
                window.CaosNav.setRail(wantCollapsed);
            } else {
                document.body.classList.toggle('rail-collapsed', wantCollapsed);
            }
        }
        syncRailToggleLabel();
    }

    function syncRailToggleLabel() {
        var btn = document.getElementById('sidebarToggleRail');
        if (!btn) return;
        var collapsed = document.body.classList.contains('rail-collapsed');
        btn.setAttribute('aria-label', collapsed ? '展开模块标签' : '收起为导轨坞');
        btn.title = collapsed ? '展开模块标签' : '收起为导轨坞';
        var icon = btn.querySelector('i');
        if (icon) {
            icon.className = collapsed ? 'fas fa-chevron-right' : 'fas fa-chevron-left';
        }
    }

    function bindRailSync() {
        var btn = document.getElementById('sidebarToggle');
        if (btn && !btn.dataset.deckBound) {
            btn.dataset.deckBound = '1';
            btn.addEventListener('click', function () {
                setTimeout(function () {
                    if (!isDeck()) return;
                    var expanded = !document.body.classList.contains('rail-collapsed');
                    setSessionFlag('caos-deck-rail-open', expanded ? '1' : '0');
                    syncRailToggleLabel();
                }, 0);
            });
        }
        var railBtn = document.getElementById('sidebarToggleRail');
        if (railBtn && !railBtn.dataset.deckBound) {
            railBtn.dataset.deckBound = '1';
            railBtn.addEventListener('click', function () {
                setTimeout(function () {
                    var expanded = !document.body.classList.contains('rail-collapsed');
                    if (isDeck()) setSessionFlag('caos-deck-rail-open', expanded ? '1' : '0');
                    syncRailToggleLabel();
                }, 0);
            });
        }
        document.addEventListener('click', function (ev) {
            var groupToggle = ev.target && ev.target.closest && ev.target.closest('#sidebarNav [data-bs-toggle="collapse"]');
            if (groupToggle && isDeck()) {
                setTimeout(function () {
                    if (!document.body.classList.contains('rail-collapsed')) {
                        setSessionFlag('caos-deck-rail-open', '1');
                        syncRailToggleLabel();
                    }
                }, 0);
            }
        });
    }

    /* ---------- 2. 底层环境画布：波形遥测 + 同心刻度环（非粒子蛛网） ---------- */
    function initBgCanvas() {
        var canvas = document.getElementById('deckBgCanvas');
        if (!canvas || !canvas.getContext) return;
        var ctx = canvas.getContext('2d');
        var w = 0, h = 0, dpr = 1;
        var rafId = null;
        var lastFrame = 0;
        var t = 0;

        function resize() {
            dpr = Math.min(window.devicePixelRatio || 1, 1.5);
            w = window.innerWidth || 1280;
            h = window.innerHeight || 800;
            canvas.width = Math.round(w * dpr);
            canvas.height = Math.round(h * dpr);
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            drawFrame(t);
        }

        function drawTicksRing(cx, cy, r, rot, col, alpha) {
            ctx.save();
            ctx.translate(cx, cy);
            ctx.rotate(rot);
            ctx.strokeStyle = 'rgba(' + col + ', ' + alpha + ')';
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.arc(0, 0, r, 0, Math.PI * 2);
            ctx.stroke();
            for (var i = 0; i < 72; i++) {
                var a = (i / 72) * Math.PI * 2;
                var len = i % 6 === 0 ? 9 : 4;
                var c = Math.cos(a), s = Math.sin(a);
                ctx.beginPath();
                ctx.moveTo(c * (r - len), s * (r - len));
                ctx.lineTo(c * (r + 2), s * (r + 2));
                ctx.stroke();
            }
            ctx.restore();
        }

        function drawWave(yBase, amp, freq, phase, col, alpha) {
            ctx.beginPath();
            for (var x = 0; x <= w; x += 6) {
                var n = x / Math.max(w, 1);
                var env = 0.35 + 0.65 * Math.sin(n * Math.PI);
                var y = yBase
                    + Math.sin(n * freq + phase) * amp * env
                    + Math.sin(n * freq * 2.7 - phase * 1.4) * amp * 0.35 * env
                    + Math.cos(n * freq * 0.6 + phase * 0.5) * amp * 0.5;
                if (x === 0) ctx.moveTo(x, y);
                else ctx.lineTo(x, y);
            }
            ctx.strokeStyle = 'rgba(' + col + ', ' + alpha + ')';
            ctx.lineWidth = 1;
            ctx.stroke();
        }

        function drawFrame(sec) {
            if (!w || !h) return;
            var pal = THEME_COLORS[themeKey()];
            ctx.clearRect(0, 0, w, h);

            // 右上与左下同心刻度环（仪器表盘蚀刻感）
            drawTicksRing(w - 40, 40, Math.min(w, h) * 0.24, sec * 0.05, pal.c1, themeKey() === 'titanium' ? 0.10 : 0.08);
            drawTicksRing(w - 40, 40, Math.min(w, h) * 0.17, -sec * 0.04, pal.c2, 0.07);
            drawTicksRing(110, h - 30, Math.min(w, h) * 0.19, sec * 0.035, pal.c1, 0.055);

            // 底部与中部极淡生物遥测波形
            drawWave(h * 0.82, 26, 16, sec * 0.35, pal.c1, 0.065);
            drawWave(h * 0.85, 18, 24, -sec * 0.25 + 1.7, pal.c2, 0.045);
            drawWave(h * 0.28, 20, 19, sec * 0.22 + 3.1, pal.c1, 0.038);
        }

        function loop(now) {
            rafId = null;
            if (!isDeck() || document.hidden) return;
            if (!mqReduced.matches) {
                if (now - lastFrame >= 41) { // 约 24fps，足够平滑且低功耗
                    t += Math.min((now - lastFrame) / 1000, 0.1);
                    lastFrame = now;
                    drawFrame(t);
                }
                rafId = requestAnimationFrame(loop);
            }
        }

        function sync() {
            if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
            if (!isDeck()) { ctx.clearRect(0, 0, w, h); return; }
            if (document.hidden) return;
            drawFrame(t);
            if (!mqReduced.matches) {
                lastFrame = performance.now();
                rafId = requestAnimationFrame(loop);
            }
        }

        var resizeTimer = null;
        window.addEventListener('resize', function () {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(resize, 120);
        });
        document.addEventListener('visibilitychange', sync);
        window.addEventListener('caos:theme', function () { setTimeout(sync, 0); });
        if (mqReduced.addEventListener) mqReduced.addEventListener('change', sync);

        resize();
        sync();
    }

    /* ---------- 3. 鼠标视差微光（仅精细指针 + 非减少动态） ---------- */
    function initSpotlight() {
        var finePointer = window.matchMedia && window.matchMedia('(pointer: fine)').matches;
        if (!finePointer) return;
        var pending = false, lastX = 0, lastY = 0;
        window.addEventListener('pointermove', function (ev) {
            if (!isDeck() || mqReduced.matches) return;
            lastX = ev.clientX;
            lastY = ev.clientY;
            if (!pending) {
                pending = true;
                requestAnimationFrame(function () {
                    pending = false;
                    document.documentElement.style.setProperty('--mx', Math.round(lastX) + 'px');
                    document.documentElement.style.setProperty('--my', Math.round(lastY) + 'px');
                });
            }
        }, { passive: true });
    }

    /* ---------- 4. 登录页左侧生物信号视场（真实签名轨迹镜像 + 书写速度波形） ---------- */
    function initLoginSignalField() {
        var canvas = document.getElementById('loginSignalCanvas');
        var modeEl = document.getElementById('deckSignalMode');
        var shell = document.getElementById('loginShell');
        if (!canvas || !shell || !canvas.getContext) return;

        var ctx = canvas.getContext('2d');
        var w = 0, h = 0, dpr = 1;
        var rafId = null;
        var lastTime = 0;
        var t = 0;
        var lastMode = '';
        // 书写速度历史环形缓冲（速度轨迹，单位映射到示波器纵轴）
        var speedBuf = new Array(180);
        for (var i = 0; i < speedBuf.length; i++) speedBuf[i] = 0;

        function resize() {
            var box = canvas.parentElement.getBoundingClientRect();
            dpr = Math.min(window.devicePixelRatio || 1, 2);
            w = Math.max(10, box.width);
            h = Math.max(10, box.height);
            canvas.width = Math.round(w * dpr);
            canvas.height = Math.round(h * dpr);
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            draw(t);
        }

        var processedPts = 0, speedHead = 0;

        function pushSpeed(v) {
            speedBuf[speedHead % speedBuf.length] = Math.min(1, v / 2600);
            speedHead++;
        }

        function computeLiveMetrics(pad) {
            var total = 0;
            if (pad && Array.isArray(pad.strokes)) {
                pad.strokes.forEach(function (st) { total += (st ? st.length : 0); });
                if (total < processedPts) {
                    processedPts = 0;
                    for (var z = 0; z < speedBuf.length; z++) speedBuf[z] = 0;
                }
                var seen = 0;
                for (var s = 0; s < pad.strokes.length; s++) {
                    var st = pad.strokes[s];
                    if (!st) continue;
                    for (var k = 0; k < st.length; k++, seen++) {
                        if (seen < processedPts) continue;
                        if (k > 0) {
                            var dx = st[k].x - st[k - 1].x;
                            var dy = st[k].y - st[k - 1].y;
                            var dt = Math.max((st[k].t || 0) - (st[k - 1].t || 0), 0.004);
                            var v = Math.sqrt(dx * dx + dy * dy) / dt; // 逻辑单位/秒
                            pushSpeed(v);
                        } else if (s > 0) {
                            pushSpeed(0); // 提笔落点间隔形成基线回落
                        }
                    }
                }
            } else {
                processedPts = 0;
            }
            processedPts = total;
            return { totalPts: total };
        }

        var prevSigStamp = '';
        function drawReticle(cx, cy, baseR, pal, sec) {
            ctx.save();
            ctx.translate(cx, cy);

            // 外环细刻度
            for (var i = 0; i < 120; i++) {
                var a = (i / 120) * Math.PI * 2;
                var major = i % 10 === 0, mid = i % 5 === 0;
                var len = major ? 14 : (mid ? 8 : 4);
                var c = Math.cos(a), s = Math.sin(a);
                ctx.strokeStyle = major ? pal.reticle : pal.ringDim;
                ctx.lineWidth = 1;
                ctx.beginPath();
                ctx.moveTo(c * (baseR - len), s * (baseR - len));
                ctx.lineTo(c * (baseR + 3), s * (baseR + 3));
                ctx.stroke();
            }

            // 同心细环
            [baseR, baseR * 0.78, baseR * 0.56, baseR * 0.32].forEach(function (r, idx) {
                ctx.beginPath();
                ctx.strokeStyle = idx === 0 ? pal.reticle : pal.ringDim;
                ctx.lineWidth = 1;
                ctx.arc(0, 0, r, 0, Math.PI * 2);
                ctx.stroke();
            });

            // 反向慢转弧段（传感器寻址弧）
            ctx.strokeStyle = 'rgba(' + pal.sig + ', 0.38)';
            ctx.lineWidth = 1.4;
            ctx.beginPath();
            ctx.arc(0, 0, baseR * 0.9, sec * 0.28, sec * 0.28 + Math.PI * 0.42);
            ctx.stroke();
            ctx.beginPath();
            ctx.arc(0, 0, baseR * 0.66, -sec * 0.19 + 1.2, -sec * 0.19 + 1.2 + Math.PI * 0.28);
            ctx.stroke();

            // 十字基准线与准星刻度
            ctx.strokeStyle = pal.ringDim;
            ctx.beginPath();
            ctx.moveTo(-baseR - 28, 0); ctx.lineTo(-baseR * 0.34, 0);
            ctx.moveTo(baseR * 0.34, 0); ctx.lineTo(baseR + 28, 0);
            ctx.moveTo(0, -baseR - 28); ctx.lineTo(0, -baseR * 0.34);
            ctx.moveTo(0, baseR * 0.34); ctx.lineTo(0, baseR + 28);
            ctx.stroke();

            // 环形坐标读数
            ctx.fillStyle = pal.label;
            ctx.font = '9px "JetBrains Mono", "Consolas", monospace';
            ctx.textAlign = 'center';
            ctx.fillText('000', 0, -baseR - 18);
            ctx.fillText('090', baseR + 20, 3);
            ctx.fillText('180', 0, baseR + 22);
            ctx.fillText('270', -baseR - 20, 3);
            ctx.restore();
        }

        function draw(nowSec) {
            if (!w || !h) return;
            var pal = THEME_COLORS[themeKey()];
            if (themeKey() === 'titanium') {
                pal = {
                    c1: '45, 212, 191',
                    c2: '245, 180, 90',
                    sig: '45, 212, 191',
                    accentHex: '#2dd4bf',
                    reticle: 'rgba(45, 212, 191, 0.26)',
                    ringDim: 'rgba(45, 212, 191, 0.11)',
                    label: 'rgba(120, 235, 220, 0.6)'
                };
            }
            var shellMode = shell.getAttribute('data-mode') || 'password';
            var modeLabel = 'AUTH.KEY';
            if (shellMode === 'bio') {
                var activeBioBtn = document.querySelector('.bio-mode.is-active');
                var bioKey = activeBioBtn ? activeBioBtn.getAttribute('data-mode') : 'face';
                modeLabel = bioKey === 'signature' ? 'BIO.SIGN' : (bioKey === 'voiceprint' ? 'BIO.VOICE' : 'BIO.FACE');
            } else if (shellMode === 'face') {
                modeLabel = 'BIO.FACE';
            } else if (shellMode === 'voiceprint') {
                modeLabel = 'BIO.VOICE';
            } else if (shellMode === 'signature') {
                modeLabel = 'BIO.SIGN';
            }
            if (modeEl && modeEl.textContent !== modeLabel) modeEl.textContent = modeLabel;

            ctx.clearRect(0, 0, w, h);

            var cx = w * 0.5, cy = h * 0.35;
            var baseR = Math.max(70, Math.min(w * 0.32, h * 0.21, 205));
            drawReticle(cx, cy, baseR, pal, nowSec);

            // 细网格参考十字坐标
            ctx.save();
            ctx.strokeStyle = pal.ringDim;
            ctx.lineWidth = 1;
            for (var gx = 40; gx < w - 20; gx += 80) {
                ctx.beginPath();
                ctx.moveTo(gx, cy - 6);
                ctx.lineTo(gx, cy + 6);
                ctx.stroke();
            }
            ctx.restore();

            // 中心信号区（密码 / 人脸 / 声纹 波形 + 频谱）
            ctx.save();
            ctx.translate(cx, cy);
            if (modeLabel === 'BIO.FACE') {
                // 光阑瞳孔环与轮廓线
                var breathe = 1 + Math.sin(nowSec * 1.6) * 0.05;
                ctx.strokeStyle = 'rgba(' + pal.sig + ', 0.45)';
                ctx.lineWidth = 1.5;
                ctx.beginPath();
                ctx.ellipse(0, 0, baseR * 0.95 * breathe, baseR * 0.56 * breathe, 0, 0, Math.PI * 2);
                ctx.stroke();
                ctx.strokeStyle = 'rgba(' + pal.sig + ', 0.28)';
                ctx.beginPath();
                ctx.ellipse(0, 0, baseR * 0.42, baseR * 0.42 * breathe, 0, 0, Math.PI * 2);
                ctx.stroke();
                ctx.beginPath();
                ctx.arc(0, 0, baseR * 0.18, 0, Math.PI * 2);
                ctx.stroke();
            } else if (modeLabel === 'BIO.VOICE') {
                // 声纹径向频谱柱
                var bars = 72;
                for (var b = 0; b < bars; b++) {
                    var ba = (b / bars) * Math.PI * 2 + nowSec * 0.12;
                    var amp = Math.abs(Math.sin(nowSec * 4.3 + b * 0.37) * Math.cos(nowSec * 2.7 - b * 0.21));
                    var bl = 6 + amp * baseR * 0.22;
                    var r0 = baseR * 0.33;
                    ctx.strokeStyle = 'rgba(' + pal.sig + ', ' + (0.2 + amp * 0.42) + ')';
                    ctx.lineWidth = 2;
                    ctx.beginPath();
                    ctx.moveTo(Math.cos(ba) * r0, Math.sin(ba) * r0);
                    ctx.lineTo(Math.cos(ba) * (r0 + bl), Math.sin(ba) * (r0 + bl));
                    ctx.stroke();
                }
            }

            ctx.restore();

            // 横向遥测载波（细弦线，仅在空间充裕的非签名态轻量点缀）
            var waveY = cy + baseR + 30;
            if (waveY < h - 240 && modeLabel !== 'BIO.SIGN') {
                ctx.beginPath();
                for (var x = 0; x <= w; x += 4) {
                    var env = Math.sin((x / w) * Math.PI);
                    var wy = waveY + Math.sin(x * 0.026 - nowSec * 2.4) * 5 * env
                        + Math.sin(x * 0.071 + nowSec * 1.7) * 2 * env;
                    if (x === 0) ctx.moveTo(x, wy); else ctx.lineTo(x, wy);
                }
                ctx.strokeStyle = 'rgba(' + pal.sig + ', 0.16)';
                ctx.lineWidth = 1;
                ctx.stroke();
            }

            // 签名模式：把真实签名笔迹镜像到左侧光学传感器视场，并把书写速度画成速度谱
            if (modeLabel === 'BIO.SIGN') {
                var pad = window.loginSignaturePad;
                var sig = computeLiveMetrics(pad);
                var speedHasInk = sig.totalPts > 0;

                // 签名轨迹镜像映射（1000x400 逻辑框 -> 准星内框，完整收在外环内不压刻度）
                var mapW = Math.min(w * 0.46, baseR * 1.80);
                var mapH = mapW * (400 / 1000);
                var ox = cx - mapW / 2, oy = cy - mapH / 2;

                // 传感器采样框（紧贴镜像框的四角框，非米字格——米字格在右侧真实签名纸上）
                var padBox = 11;
                var bx0 = ox - padBox, bx1 = ox + mapW + padBox;
                var by0 = oy - padBox, by1 = oy + mapH + padBox;
                ctx.strokeStyle = 'rgba(' + pal.sig + ', 0.32)';
                ctx.lineWidth = 1.2;
                var cornerL = 14;
                ctx.beginPath();
                [[bx0, by0, 1, 1], [bx1, by0, -1, 1], [bx0, by1, 1, -1], [bx1, by1, -1, -1]].forEach(function (c) {
                    ctx.moveTo(c[0] + c[2] * cornerL, c[1]);
                    ctx.lineTo(c[0], c[1]);
                    ctx.lineTo(c[0], c[1] + c[3] * cornerL);
                });
                ctx.stroke();

                if (sig.totalPts) {
                    ctx.save();
                    ctx.strokeStyle = 'rgba(' + pal.sig + ', 0.85)';
                    ctx.lineWidth = 2.2;
                    ctx.lineCap = 'round';
                    ctx.lineJoin = 'round';
                    ctx.shadowColor = 'rgba(' + pal.sig + ', 0.5)';
                    ctx.shadowBlur = 10;
                    if (pad && Array.isArray(pad.strokes)) {
                        pad.strokes.forEach(function (stroke) {
                            if (!stroke || !stroke.length) return;
                            ctx.beginPath();
                            stroke.forEach(function (p, idx) {
                                var px = ox + (p.x / 1000) * mapW;
                                var py = oy + (p.y / 400) * mapH;
                                if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
                            });
                            ctx.stroke();
                        });
                        var lastStroke = pad.strokes[pad.strokes.length - 1];
                        if (lastStroke && lastStroke.length) {
                            var lp = lastStroke[lastStroke.length - 1];
                            var lx = ox + (lp.x / 1000) * mapW;
                            var ly = oy + (lp.y / 400) * mapH;
                            ctx.shadowBlur = 14;
                            ctx.fillStyle = pal.accentHex;
                            ctx.beginPath();
                            ctx.arc(lx, ly, pad._drawing ? 3.8 : 2.4, 0, Math.PI * 2);
                            ctx.fill();
                        }
                    }
                    ctx.restore();
                }

                // 书写速度谱（velocity spectrum）：64 柱细谱图，墨迹存在期间保留本次节奏包络供校对观察
                var vx0 = Math.round(cx - mapW * 0.52), vx1 = Math.round(cx + mapW * 0.52);
                var vyBase = Math.min(h - 205, cy + baseR + 86), vHeight = 36;
                ctx.strokeStyle = pal.ringDim;
                ctx.lineWidth = 1;
                ctx.beginPath();
                ctx.moveTo(vx0, vyBase + 0.5); ctx.lineTo(vx1, vyBase + 0.5);
                ctx.stroke();

                var barsN = 64;
                var slotW = (vx1 - vx0) / barsN;
                var srcN = speedBuf.length;
                var win = Math.max(1, Math.min(srcN, speedHead));
                for (var bIdx = 0; bIdx < barsN; bIdx++) {
                    // 取最近写入的 win 个速度样本，左旧右新均匀分布到 64 根柱
                    var offset = Math.floor((bIdx + 0.5) / barsN * win);
                    var srcIdx = (((speedHead - win + offset) % srcN) + srcN) % srcN;
                    var sv = speedBuf[srcIdx] || 0;
                    if (sv < 0.012) continue;
                    var bh = Math.max(2, sv * vHeight);
                    var bx = vx0 + bIdx * slotW;
                    ctx.fillStyle = 'rgba(' + pal.c2 + ', ' + (0.38 + Math.min(sv, 1) * 0.5).toFixed(3) + ')';
                    ctx.fillRect(bx, vyBase - bh, Math.max(1.5, slotW - 1.8), bh);
                }

                ctx.fillStyle = pal.label;
                ctx.font = '9px "JetBrains Mono", "Consolas", monospace';
                ctx.textAlign = 'left';
                ctx.fillText('VEL.SPECTRUM // RHYTHM', vx0, vyBase - vHeight - 9);
                ctx.textAlign = 'right';
                ctx.fillText('Δt', vx1, vyBase - vHeight - 9);
            }

            // 无墨迹时才缓慢回落速度缓冲，避免覆盖本次签名的节奏包络
            if (!speedHasInk) {
                for (var j = 0; j < speedBuf.length; j++) speedBuf[j] *= 0.92;
            }
            lastMode = modeLabel;
        }

        function loop(now) {
            rafId = null;
            if (!isDeck() || document.hidden) return;
            var dt = Math.min((now - lastTime) / 1000, 0.06);
            lastTime = now;
            if (!mqReduced.matches) t += dt;
            draw(t);
            if (!mqReduced.matches) {
                // 30fps 足够流畅且省电
                setTimeout(function () {
                    if (!rafId && isDeck() && !document.hidden && !mqReduced.matches) {
                        rafId = requestAnimationFrame(loop);
                    }
                }, 22);
            }
        }

        function sync() {
            if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
            if (!isDeck() || document.hidden) return;
            draw(t);
            if (!mqReduced.matches) {
                lastTime = performance.now();
                rafId = requestAnimationFrame(loop);
            }
        }

        // 签名落笔变化时即便在减少动态模式下也即时重绘一帧
        document.addEventListener('pointerup', function () {
            setTimeout(function () { if (isDeck()) draw(t); }, 20);
        });
        document.addEventListener('click', function (ev) {
            if (ev.target && ev.target.closest && ev.target.closest('.bio-mode, #loginTab .seg-item, #signatureClear')) {
                setTimeout(function () { if (isDeck()) draw(t); }, 30);
            }
        });
        var ro = window.ResizeObserver ? new ResizeObserver(function () { resize(); }) : null;
        if (ro && canvas.parentElement) ro.observe(canvas.parentElement);
        window.addEventListener('resize', resize);
        document.addEventListener('visibilitychange', sync);
        window.addEventListener('caos:theme', function () { setTimeout(function () { resize(); sync(); }, 20); });
        if (mqReduced.addEventListener) mqReduced.addEventListener('change', sync);

        resize();
        sync();
    }

    /* ---------- 5. 入场编排（一次完成，animation fill 为 backwards 不留持续 transform） ---------- */
    function markContentEntrance() {
        var inner = document.querySelector('.content-inner');
        if (!inner || inner.dataset.deckStaggered) return;
        inner.dataset.deckStaggered = '1';
        var count = 0;
        Array.prototype.slice.call(inner.children).forEach(function (el) {
            if (el.classList.contains('flash-stack') || el.classList.contains('modal') || el.classList.contains('alert')) return;
            el.style.setProperty('--deck-i', String(Math.min(count, 7)));
            el.classList.add('deck-enter');
            count++;
        });
        requestAnimationFrame(function () {
            document.body.classList.add('deck-ready');
        });
    }

    /* ---------- 4.5 收起导轨浮动铭牌（挂载 body + position:fixed，不被 sidebar overflow 裁切） ---------- */
    function initRailTooltip() {
        var nav = document.getElementById('sidebarNav');
        if (!nav || document.getElementById('deckRailTip')) return;
        var tip = document.createElement('div');
        tip.id = 'deckRailTip';
        tip.className = 'deck-rail-tip';
        tip.setAttribute('role', 'tooltip');
        tip.setAttribute('aria-hidden', 'true');
        document.body.appendChild(tip);
        var activeEl = null;

        function hideTip() {
            activeEl = null;
            tip.classList.remove('is-visible');
            tip.setAttribute('aria-hidden', 'true');
        }

        function showFor(el) {
            if (!el || !isDeck() || !mqDesktop.matches ||
                !document.body.classList.contains('rail-collapsed') ||
                document.body.classList.contains('nav-open')) {
                hideTip();
                return;
            }
            var label = el.getAttribute('data-deck-label') || el.getAttribute('aria-label') || '';
            if (!label) {
                var sp = el.querySelector('span:not(.nav-ico)');
                label = sp ? sp.textContent.trim() : '';
            }
            if (!label) { hideTip(); return; }
            var rect = el.getBoundingClientRect();
            if (rect.width < 2 || rect.bottom < 0 || rect.top > window.innerHeight) { hideTip(); return; }
            tip.textContent = label;
            tip.setAttribute('aria-hidden', 'false');
            activeEl = el;
            // 先量宽度再定 x，防止右侧贴边越界
            tip.style.visibility = 'hidden';
            tip.classList.add('is-visible');
            var tw = tip.offsetWidth || 120;
            var x = Math.round(rect.right + 12);
            if (x + tw > window.innerWidth - 8) x = Math.max(8, Math.round(rect.right - tw - 8));
            var y = Math.round(Math.min(Math.max(rect.top + rect.height / 2, 44), window.innerHeight - 44));
            tip.style.transform = 'translate3d(' + x + 'px,' + y + 'px,0) translateY(-50%)';
            tip.style.visibility = '';
        }

        nav.addEventListener('mouseover', function (ev) {
            var item = ev.target && ev.target.closest && ev.target.closest('#sidebarNav .nav-item');
            if (item && item !== activeEl) showFor(item);
        });
        nav.addEventListener('mouseleave', hideTip);
        nav.addEventListener('focusin', function (ev) {
            var item = ev.target && ev.target.closest && ev.target.closest('#sidebarNav .nav-item');
            if (item) showFor(item); else hideTip();
        });
        nav.addEventListener('focusout', function (ev) {
            if (!ev.relatedTarget || !nav.contains(ev.relatedTarget)) hideTip();
        });
        nav.addEventListener('scroll', hideTip, { passive: true });
        nav.addEventListener('click', hideTip);
        window.addEventListener('scroll', hideTip, { passive: true });
        window.addEventListener('resize', hideTip);
        window.addEventListener('blur', hideTip);
        document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') hideTip(); });
        window.addEventListener('caos:theme', function () { setTimeout(hideTip, 0); });
    }

    /* ---------- 启动 ---------- */
    function boot() {
        if (isDeck()) markContentEntrance();
        syncRailOnDeck();
        bindRailSync();
        initRailTooltip();
        initBgCanvas();
        initSpotlight();
        initLoginSignalField();
        window.addEventListener('caos:theme', function () {
            syncRailOnDeck();
        });
        if (mqDesktop.addEventListener) {
            mqDesktop.addEventListener('change', function () { if (isDeck()) syncRailOnDeck(); });
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
})();
