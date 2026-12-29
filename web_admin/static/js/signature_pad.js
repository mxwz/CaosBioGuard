/* Caos BioGuard 电子资料式米字签名组件
 * 暴露 window.CaosSignaturePad（单签名板）与 window.CaosSignatureWizard（分通道 1~3 次校准向导）。
 * 无外部依赖，Pointer Events 统一鼠标/触摸屏/触控笔，逻辑坐标固定 1000×400。
 */
(function () {
    'use strict';

    var LOGICAL_W = 1000;
    var LOGICAL_H = 400;
    var CHANNEL_LIST = ['mouse', 'touchpad', 'touch', 'pen'];
    var CHANNEL_LABELS = {
        mouse: '鼠标',
        touchpad: '触控板',
        touch: '触摸屏（手指）',
        pen: '触控笔 / 手写笔'
    };
    var CHANNEL_SHORT = { mouse: '鼠标', touchpad: '触控板', touch: '触摸屏', pen: '触控笔' };
    var CHANNEL_INSTRUCTIONS = {
        mouse: '当前为鼠标通道：请只用鼠标在米字框内书写（笔记本触控板请切到「触控板」单独录入）。自动忽略手指触摸与触控笔。',
        touchpad: '当前为触控板通道：请只用笔记本触控板书写（浏览器会把触控板识别为鼠标指针，本通道自动按触控板归档）。请勿用外接鼠标或手指代替。',
        touch: '请只用手指在触摸屏上签名。本通道会自动忽略鼠标点击与掌触污染，并在浏览器支持时采集触点接触面积。',
        pen: '请用屏幕触控笔或手写压感笔签名（数位板压感笔同样兼容，非必需）。本通道会自动忽略手指与鼠标事件。'
    };

    function canonicalInputType(raw) {
        var s = String(raw || '').toLowerCase().trim();
        if (s === 'touchpad' || s === 'trackpad') return 'touchpad';
        if (s === 'mouse') return 'mouse';
        if (s === 'touch' || s === 'finger' || s === 'touchscreen') return 'touch';
        if (s === 'pen' || s === 'stylus' || s === 'digitizer' || s === 'tablet') return 'pen';
        return s ? '' : 'mouse';
    }

    // 手机/平板等以触屏为主指针的设备（coarse pointer 且无 hover 能力）；触屏笔记本主指针仍是鼠标（hover:hover），不在此列。
    function isCoarseTouchDevice() {
        try {
            if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
            var ua = (typeof navigator !== 'undefined' && navigator.userAgent) || '';
            var uaMobile = /Android|iPhone|iPad|iPod|Mobile|HarmonyOS/i.test(ua);
            var hasTouch = typeof navigator !== 'undefined' && (navigator.maxTouchPoints || 0) > 0;
            var coarse = window.matchMedia('(pointer: coarse)').matches;
            var noHover = window.matchMedia('(hover: none)').matches;
            return !!((hasTouch && coarse && noHover) || (uaMobile && (hasTouch || coarse)));
        } catch (e) {
            return false;
        }
    }

    // 'auto' 默认通道：手机/平板触屏默认 touch（手指直接画，不被鼠标通道拦截），桌面/笔记本默认 mouse。
    function defaultChannelForDevice() {
        return isCoarseTouchDevice() ? 'touch' : 'mouse';
    }

    function resolveChannelOption(raw) {
        if (raw === 'auto') return defaultChannelForDevice();
        return (raw && CHANNEL_LABELS[raw]) ? raw : null;
    }

    // 通道对应的浏览器物理指针类型：触控板硬件在 Pointer Events 中上报为 mouse，
    // 所以触控板通道放行物理 mouse 指针但归档到 touchpad 通道；鼠标通道同样接收物理 mouse。
    function physicalTypesForChannel(ch) {
        if (ch === 'mouse' || ch === 'touchpad') return ['mouse'];
        if (ch === 'touch') return ['touch'];
        if (ch === 'pen') return ['pen'];
        return ['mouse', 'touch', 'pen'];
    }

    // 校准摘要色调统一映射：只有真正通过绿灯线的才显示 ok（绿）；warning/低一致性黄灯/提示再补样本。
    function summaryTone(sum) {
        if (!sum) return 'info';
        if (sum.warning || sum.level === 'warning') return 'warn';
        if (sum.can_finish) {
            if (sum.recommended_more && sum.level !== 'provisional_single') return 'warn';
            return 'ok';
        }
        return (sum.level === 'inconsistent' || sum.level === 'need_samples') ? 'warn' : 'info';
    }

    function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function button(cls, text, title) {
        var b = el('button', cls, text);
        b.type = 'button';
        if (title) b.title = title;
        return b;
    }

    function calcStats(values) {
        if (!values || !values.length) return { min: 0, max: 0, std: 0, mean: 0 };
        var min = values[0], max = values[0], sum = 0;
        for (var i = 0; i < values.length; i++) {
            var v = values[i];
            if (v < min) min = v;
            if (v > max) max = v;
            sum += v;
        }
        var mean = sum / values.length, sq = 0;
        for (var j = 0; j < values.length; j++) sq += (values[j] - mean) * (values[j] - mean);
        return { min: min, max: max, std: Math.sqrt(sq / values.length), mean: mean };
    }

    function drawStrokesOnCanvas(ctx, strokes, width, height, color, lineWidthCss, dpr) {
        ctx.save();
        ctx.lineCap = 'round';
        ctx.lineJoin = 'round';
        ctx.strokeStyle = color || '#1e293b';
        ctx.fillStyle = ctx.strokeStyle;
        var sx = width / LOGICAL_W, sy = height / LOGICAL_H;
        var lw = lineWidthCss * (dpr || 1);
        ctx.lineWidth = lw;
        for (var s = 0; s < strokes.length; s++) {
            var pts = strokes[s];
            if (!pts || !pts.length) continue;
            if (pts.length === 1) {
                ctx.beginPath();
                ctx.arc(pts[0].x * sx, pts[0].y * sy, lw * 0.5, 0, Math.PI * 2);
                ctx.fill();
                continue;
            }
            ctx.beginPath();
            ctx.moveTo(pts[0].x * sx, pts[0].y * sy);
            for (var i = 1; i < pts.length; i++) {
                ctx.lineTo(pts[i].x * sx, pts[i].y * sy);
            }
            ctx.stroke();
        }
        ctx.restore();
    }

    /* ====================================================================
     * CaosSignaturePad —— 单层米字签名板
     * options:
     *   allowed_channel: 'auto'（默认按设备：手机/平板触屏=touch，桌面=mouse）| 'mouse' | 'touchpad' | 'touch' | 'pen' | null
     *   channel_selector: 是否在签名框上方渲染 鼠标/触控板/触摸屏/触控笔 切换按钮（默认 false）
     *   toolbar: 是否渲染撤销/清除/辅助线工具条（默认 true）
     *   on_event(type, detail): 'change' | 'reject' | 'channel'
     * ==================================================================== */
    function CaosSignaturePad(container, options) {
        if (!container) throw new Error('CaosSignaturePad 需要容器元素');
        this.container = typeof container === 'string' ? document.querySelector(container) : container;
        this.options = options || {};
        this.allowed_channel = resolveChannelOption(this.options.allowed_channel);
        this.channel_selector = !!this.options.channel_selector;
        if (this.channel_selector && !this.allowed_channel) this.allowed_channel = defaultChannelForDevice();
        this.guide_visible = true;
        this.strokes = [];           // 每点 {x, y, t, stroke, pressure?, r?}
        this.stroke_ids = [];        // 与 strokes 对齐的原始连续笔序号
        this._next_stroke = 0;
        this._t0 = null;
        this.lock_channel = this.allowed_channel || null;
        this.lock_pointer_type = null;  // 当前笔迹锁定的物理指针类型（mouse/touch/pen）
        this._active_pointer = null;
        this._drawing = false;
        this._tip_pos = null;   // 屏幕笔尖定位环位置（逻辑坐标），不写入导出图
        this._destroyed = false;
        this.reference_traces = null;
        this._on_reject_cooldown = 0;

        this._buildDom();
        this._bindEvents();
        this._resize();
        this._renderAll();
    }

    CaosSignaturePad.prototype._buildDom = function () {
        var root = el('div', 'caos-sig-wrap');
        if (this.channel_selector) {
            var chBar = el('div', 'caos-sig-ch-switch');
            chBar.setAttribute('role', 'group');
            chBar.setAttribute('aria-label', '签名输入方式切换');
            this.chButtons = {};
            for (var ci = 0; ci < CHANNEL_LIST.length; ci++) {
                var ck0 = CHANNEL_LIST[ci];
                var cb = button('caos-sig-ch-btn', CHANNEL_SHORT[ck0], CHANNEL_INSTRUCTIONS[ck0]);
                cb.setAttribute('data-channel', ck0);
                cb.setAttribute('aria-pressed', 'false');
                chBar.appendChild(cb);
                this.chButtons[ck0] = cb;
            }
            root.appendChild(chBar);
            this.chSwitchEl = chBar;
            this.chHintEl = el('div', 'caos-sig-ch-hint', '');
            root.appendChild(this.chHintEl);
            this._renderChannelSwitch();
        }
        var stage = el('div', 'caos-sig-stage');
        stage.setAttribute('role', 'application');
        stage.setAttribute('aria-label', '米字格手写签名区域');
        this.guideCanvas = el('canvas', 'caos-sig-guide');
        this.refCanvas = el('canvas', 'caos-sig-ref');
        this.inkCanvas = el('canvas', 'caos-sig-ink');
        stage.appendChild(this.guideCanvas);
        stage.appendChild(this.refCanvas);
        stage.appendChild(this.inkCanvas);
        root.appendChild(stage);
        this.stage = stage;
        this.inkCanvas.setAttribute('aria-label', '手写签名输入区：可用鼠标、手指或触控笔直接书写');

        if (this.options.toolbar !== false) {
            var bar = el('div', 'caos-sig-toolbar');
            bar.setAttribute('role', 'group');
            bar.setAttribute('aria-label', '签名板辅助操作');
            this.undoBtn = button('btn btn-sm btn-outline-secondary', '撤销上一笔');
            this.clearBtn = button('btn btn-sm btn-outline-secondary', '清除');
            this.guideBtn = button('btn btn-sm btn-outline-secondary', '辅助线：开');
            this.guideBtn.setAttribute('aria-pressed', 'true');
            bar.appendChild(this.undoBtn);
            bar.appendChild(this.clearBtn);
            bar.appendChild(this.guideBtn);
            root.appendChild(bar);
        }
        this.container.innerHTML = '';
        this.container.appendChild(root);
        this.rootEl = root;
    };

    CaosSignaturePad.prototype._bindEvents = function () {
        var self = this;
        if (this.chSwitchEl) {
            this.chSwitchEl.addEventListener('click', function (ev) {
                var node = ev.target;
                while (node && node !== self.chSwitchEl && !(node.getAttribute && node.getAttribute('data-channel'))) {
                    node = node.parentNode;
                }
                if (!node || node === self.chSwitchEl) return;
                var ch = node.getAttribute('data-channel');
                if (ch && CHANNEL_LABELS[ch]) self.set_allowed_channel(ch);
            });
        }
        if (this.undoBtn) {
            this.undoBtn.addEventListener('click', function () { self.undo(); });
            this.clearBtn.addEventListener('click', function () { self.clear(); });
            this.guideBtn.addEventListener('click', function () {
                self.set_guide_visible(!self.guide_visible);
            });
        }

        this.inkCanvas.addEventListener('pointerdown', function (ev) { self._onDown(ev); });
        this.inkCanvas.addEventListener('pointermove', function (ev) { self._onMove(ev); });
        this.inkCanvas.addEventListener('pointerup', function (ev) { self._onUp(ev); });
        this.inkCanvas.addEventListener('pointerleave', function () {
            self._tip_pos = null;
            self._renderInk();
        });
        this.inkCanvas.addEventListener('pointercancel', function (ev) { self._onUp(ev, true); });
        this.inkCanvas.addEventListener('contextmenu', function (ev) { ev.preventDefault(); });

        if (typeof window.ResizeObserver === 'function') {
            this._ro = new window.ResizeObserver(function () {
                if (!self._destroyed) self._resize();
            });
            this._ro.observe(this.stage);
        }
    };

    CaosSignaturePad.prototype._emit = function (type, detail) {
        if (typeof this.options.on_event === 'function') {
            try { this.options.on_event(type, detail || {}); } catch (e) { /* 回调异常不影响书写 */ }
        }
    };

    CaosSignaturePad.prototype._reject = function (reason, detected) {
        var now = Date.now();
        if (now - this._on_reject_cooldown < 450) return;
        this._on_reject_cooldown = now;
        this._emit('reject', { message: reason, detected: detected || '' });
    };

    CaosSignaturePad.prototype._resize = function () {
        var rect = this.stage.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) return;
        var dpr = window.devicePixelRatio || 1;
        this._dpr = dpr;
        var canvases = [this.guideCanvas, this.refCanvas, this.inkCanvas];
        for (var i = 0; i < canvases.length; i++) {
            var c = canvases[i];
            var w = Math.max(2, Math.round(rect.width * dpr));
            var h = Math.max(2, Math.round(rect.height * dpr));
            if (c.width !== w || c.height !== h) {
                c.width = w;
                c.height = h;
            }
        }
        this._renderAll();
    };

    CaosSignaturePad.prototype._drawGuide = function () {
        var c = this.guideCanvas, ctx = c.getContext('2d');
        var w = c.width, h = c.height, dpr = this._dpr || 1;
        ctx.clearRect(0, 0, w, h);
        ctx.fillStyle = '#fbf8f1';
        ctx.fillRect(0, 0, w, h);
        var pad = 10 * dpr;
        var x0 = pad, y0 = pad, x1 = w - pad, y1 = h - pad;
        if (this.guide_visible) {
            ctx.strokeStyle = 'rgba(196, 96, 72, 0.50)';
            ctx.lineWidth = 1.3 * dpr;
            ctx.strokeRect(x0, y0, x1 - x0, y1 - y0);
            ctx.save();
            ctx.strokeStyle = 'rgba(196, 96, 72, 0.34)';
            ctx.setLineDash([6 * dpr, 5 * dpr]);
            ctx.lineWidth = 1.1 * dpr;
            ctx.beginPath();
            ctx.moveTo(x0, (y0 + y1) / 2); ctx.lineTo(x1, (y0 + y1) / 2);
            ctx.moveTo((x0 + x1) / 2, y0); ctx.lineTo((x0 + x1) / 2, y1);
            ctx.moveTo(x0, y0); ctx.lineTo(x1, y1);
            ctx.moveTo(x1, y0); ctx.lineTo(x0, y1);
            ctx.stroke();
            ctx.restore();
        } else {
            ctx.strokeStyle = 'rgba(196, 96, 72, 0.32)';
            ctx.lineWidth = 1 * dpr;
            ctx.strokeRect(x0, y0, x1 - x0, y1 - y0);
        }
    };

    CaosSignaturePad.prototype._drawReference = function () {
        var c = this.refCanvas, ctx = c.getContext('2d');
        var w = c.width, h = c.height, dpr = this._dpr || 1;
        ctx.clearRect(0, 0, w, h);
        if (!this.reference_traces || !this.reference_traces.length) return;

        // 若有当前笔迹则对齐当前外接框中心叠影；否则居中展示参考基准
        var cx0 = 500, cy0 = 200, bw = 700, bh = 280;
        if (this.strokes.length) {
            var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
            this.strokes.forEach(function (s) {
                s.forEach(function (p) {
                    if (p.x < minX) minX = p.x;
                    if (p.y < minY) minY = p.y;
                    if (p.x > maxX) maxX = p.x;
                    if (p.y > maxY) maxY = p.y;
                });
            });
            if (isFinite(minX) && maxX > minX + 20) {
                cx0 = (minX + maxX) / 2;
                cy0 = (minY + maxY) / 2;
                bw = maxX - minX;
                bh = Math.max(maxY - minY, 40);
            }
        }
        var rx0 = Infinity, ry0 = Infinity, rx1 = -Infinity, ry1 = -Infinity;
        this.reference_traces.forEach(function (poly) {
            (poly || []).forEach(function (p) {
                if (p[0] < rx0) rx0 = p[0];
                if (p[0] > rx1) rx1 = p[0];
                if (p[1] < ry0) ry0 = p[1];
                if (p[1] > ry1) ry1 = p[1];
            });
        });
        if (!isFinite(rx0) || rx1 <= rx0) return;
        var rw = rx1 - rx0, rh = Math.max(ry1 - ry0, 1e-4);
        var unit = Math.min(bw / Math.max(rw, 1e-4), bh / Math.max(rh, 1e-4));
        ctx.save();
        ctx.strokeStyle = 'rgba(71, 85, 105, 0.44)';
        ctx.lineWidth = 1.8 * dpr;
        ctx.setLineDash([4 * dpr, 3 * dpr]);
        ctx.lineCap = 'round';
        ctx.lineJoin = 'round';
        for (var t = 0; t < this.reference_traces.length; t++) {
            var poly = this.reference_traces[t];
            if (!poly || poly.length < 2) continue;
            ctx.beginPath();
            ctx.moveTo((cx0 + (poly[0][0] - (rx0 + rw / 2)) * unit) / LOGICAL_W * w,
                       (cy0 + (poly[0][1] - (ry0 + rh / 2)) * unit) / LOGICAL_H * h);
            for (var i = 1; i < poly.length; i++) {
                ctx.lineTo((cx0 + (poly[i][0] - (rx0 + rw / 2)) * unit) / LOGICAL_W * w,
                           (cy0 + (poly[i][1] - (ry0 + rh / 2)) * unit) / LOGICAL_H * h);
            }
            ctx.stroke();
        }
        ctx.restore();
    };

    CaosSignaturePad.prototype._renderInk = function () {
        var c = this.inkCanvas, ctx = c.getContext('2d');
        ctx.clearRect(0, 0, c.width, c.height);
        // 深墨蓝黑 + 3.2px 线宽：比原 2.4px 浅墨线醒目，又不至于纯黑粗重遮死米字辅助格
        drawStrokesOnCanvas(ctx, this.strokes, c.width, c.height, '#0d2142', 3.2, this._dpr || 1);
        if (this._tip_pos) {
            var dpr = this._dpr || 1;
            var px = this._tip_pos.x * (c.width / LOGICAL_W);
            var py = this._tip_pos.y * (c.height / LOGICAL_H);
            ctx.save();
            ctx.beginPath();
            ctx.arc(px, py, 7.5 * dpr, 0, Math.PI * 2);
            ctx.strokeStyle = 'rgba(255, 255, 255, 0.92)';
            ctx.lineWidth = 3.4 * dpr;
            ctx.stroke();
            ctx.beginPath();
            ctx.arc(px, py, 7.5 * dpr, 0, Math.PI * 2);
            ctx.strokeStyle = 'rgba(37, 99, 235, 0.88)';
            ctx.lineWidth = 1.8 * dpr;
            ctx.stroke();
            ctx.beginPath();
            ctx.arc(px, py, 2.0 * dpr, 0, Math.PI * 2);
            ctx.fillStyle = '#0d2142';
            ctx.fill();
            ctx.restore();
        }
    };

    CaosSignaturePad.prototype._renderAll = function () {
        this._drawGuide();
        this._drawReference();
        this._renderInk();
    };

    CaosSignaturePad.prototype._logicalPoint = function (ev) {
        var rect = this.stage.getBoundingClientRect();
        var x = (ev.clientX - rect.left) / Math.max(rect.width, 1) * LOGICAL_W;
        var y = (ev.clientY - rect.top) / Math.max(rect.height, 1) * LOGICAL_H;
        return {
            x: Math.min(LOGICAL_W, Math.max(0, x)),
            y: Math.min(LOGICAL_H, Math.max(0, y))
        };
    };

    CaosSignaturePad.prototype._allowedForPointer = function (pt) {
        if (this.allowed_channel) {
            var allowedPhys = physicalTypesForChannel(this.allowed_channel);
            if (allowedPhys.indexOf(pt) === -1) {
                if (this.allowed_channel === 'touchpad') {
                    return '当前为「触控板」通道：请只用笔记本触控板书写（触控板在浏览器中上报为鼠标指针，' +
                        '本通道自动拦截手指与触控笔，但外接鼠标与触控板同为 mouse 事件无法硬件区分，请勿混用鼠标）';
                }
                return '当前通道限定使用「' + CHANNEL_SHORT[this.allowed_channel] +
                    '」，检测到「' + (CHANNEL_SHORT[pt] || pt) + '」，已忽略本次落笔';
            }
            return '';
        }
        // 未固定通道（自动模式）按物理指针类型防混写（防掌触污染）
        if (this.lock_pointer_type && this.lock_pointer_type !== pt) {
            return '本次签名已开始用「' + CHANNEL_SHORT[this.lock_channel || pt] +
                '」书写，请勿混入「' + (CHANNEL_SHORT[pt] || pt) + '」（防掌触污染）；可点「清除」后换方式';
        }
        return '';
    };

    CaosSignaturePad.prototype._logicalRadius = function (ev, pt) {
        if (pt !== 'touch') return 0;
        // W3C PointerEvent 标准是 width/height（接触椭圆直径，CSS 像素）；部分 Touch 接口用 radiusX/radiusY
        var wCss = Number(ev.width || 0), hCss = Number(ev.height || 0);
        var avg = 0;
        if (wCss > 0 && hCss > 0) {
            avg = (wCss + hCss) / 4;  // 两个直径各折半后再平均
        } else if (wCss > 0 || hCss > 0) {
            avg = Math.max(wCss, hCss) / 2;
        } else {
            var rx = Number(ev.radiusX || 0), ry = Number(ev.radiusY || 0);
            avg = (rx > 0 && ry > 0) ? (rx + ry) / 2 : Math.max(rx, ry);
        }
        if (!(avg > 0) || !isFinite(avg)) return 0;
        var w = this.stage.getBoundingClientRect().width;
        return avg * (LOGICAL_W / Math.max(w, 1));
    };

    CaosSignaturePad.prototype._renderChannelSwitch = function () {
        if (!this.channel_selector || !this.chButtons) return;
        var activeCh = this.allowed_channel || 'mouse';
        for (var i = 0; i < CHANNEL_LIST.length; i++) {
            var ck = CHANNEL_LIST[i];
            var b = this.chButtons[ck];
            if (!b) continue;
            var on = ck === activeCh;
            b.className = on ? 'caos-sig-ch-btn is-active' : 'caos-sig-ch-btn';
            b.setAttribute('aria-pressed', on ? 'true' : 'false');
        }
        if (this.chHintEl) this.chHintEl.textContent = CHANNEL_INSTRUCTIONS[activeCh] || '';
    };

    CaosSignaturePad.prototype._onDown = function (ev) {
        if (this._destroyed) return;
        if (ev.pointerType === 'mouse' && ev.button !== 0) return;
        var pt = canonicalInputType(ev.pointerType || 'mouse') || 'mouse';
        var reason = this._allowedForPointer(pt);
        if (reason) {
            ev.preventDefault();
            this._reject(reason, pt);
            return;
        }
        if (this._drawing && this._active_pointer !== null && ev.pointerId !== this._active_pointer) {
            // 已有手指在写时忽略第二根手指
            ev.preventDefault();
            return;
        }
        ev.preventDefault();
        if (!this.lock_channel) this.lock_channel = this.allowed_channel || pt;
        if (this.lock_pointer_type === null) this.lock_pointer_type = pt;
        if (this._t0 === null) this._t0 = ev.timeStamp;
        this._drawing = true;
        this._active_pointer = ev.pointerId;
        try { this.inkCanvas.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
        this._emit('channel', { input_type: this.lock_channel, pointer_type: pt });

        var lp = this._logicalPoint(ev);
        this._tip_pos = { x: lp.x, y: lp.y };
        var item = {
            x: lp.x, y: lp.y,
            t: Math.max(0, (ev.timeStamp - this._t0) / 1000),
            stroke: this._next_stroke
        };
        if (pt === 'pen') item.pressure = Math.min(1, Math.max(0, ev.pressure || 0));
        var r0 = this._logicalRadius(ev, pt);
        if (r0 > 0) item.r = Math.round(r0 * 10) / 10;
        var stroke = [item];
        this.strokes.push(stroke);
        this.stroke_ids.push(pt);
        this._renderInk();
        this._drawReference();
    };

    CaosSignaturePad.prototype._onMove = function (ev) {
        if (!this._drawing || ev.pointerId !== this._active_pointer || this._active_pointer === null) {
            if (ev.pointerType === 'mouse') {
                var hoverLp = this._logicalPoint(ev);
                this._tip_pos = { x: hoverLp.x, y: hoverLp.y };
                this._renderInk();
            }
            return;
        }
        ev.preventDefault();
        var list = (typeof ev.getCoalescedEvents === 'function') ? ev.getCoalescedEvents() : null;
        if (!list || !list.length) list = [ev];
        var stroke = this.strokes[this.strokes.length - 1];
        if (!stroke) return;
        var pt = canonicalInputType(ev.pointerType || 'mouse') || 'mouse';
        if (this.lock_pointer_type && pt !== this.lock_pointer_type) return;
        for (var i = 0; i < list.length; i++) {
            var ce = list[i];
            var lp = this._logicalPoint(ce);
            var t = Math.max(0, (ce.timeStamp - this._t0) / 1000);
            var prev = stroke[stroke.length - 1];
            if (prev && Math.hypot(lp.x - prev.x, lp.y - prev.y) < 1.2 && (t - prev.t) < 0.008) {
                continue;  // 合并几乎重合的抖动点，减少冗余噪声
            }
            if (prev && t <= prev.t) t = prev.t + 0.0005;
            var item = { x: lp.x, y: lp.y, t: t, stroke: this._next_stroke };
            if (pt === 'pen') item.pressure = Math.min(1, Math.max(0, ce.pressure || 0));
            var rr = this._logicalRadius(ce, pt);
            if (rr > 0) item.r = Math.round(rr * 10) / 10;
            stroke.push(item);
        }
        this._renderInk();
        this._drawReference();
    };

    CaosSignaturePad.prototype._onUp = function (ev, cancelled) {
        if (this._active_pointer === null || (ev && ev.pointerId !== this._active_pointer)) return;
        if (ev) {
            try {
                if (this.inkCanvas.hasPointerCapture(ev.pointerId)) {
                    this.inkCanvas.releasePointerCapture(ev.pointerId);
                }
            } catch (e) { /* ignore */ }
        }
        var stroke = this.strokes[this.strokes.length - 1];
        if (stroke && stroke.length < 2) {
            this.strokes.pop();
            this.stroke_ids.pop();
        } else if (!cancelled || stroke) {
            this._next_stroke += 1;
        }
        this._drawing = false;
        this._active_pointer = null;
        if (ev && ev.pointerType === 'mouse') {
            var upLp = this._logicalPoint(ev);
            this._tip_pos = { x: upLp.x, y: upLp.y };
        }
        if (!this.strokes.length) {
            this._t0 = null;
            this.lock_pointer_type = null;
            if (!this.allowed_channel) this.lock_channel = null;
        }
        this._renderAll();
        this._emit('change', { point_count: this.point_count(), stroke_count: this.strokes.length });
    };

    CaosSignaturePad.prototype.undo = function () {
        if (!this.strokes.length) return false;
        this.strokes.pop();
        this.stroke_ids.pop();
        this._drawing = false;
        this._active_pointer = null;
        if (!this.strokes.length) {
            this._t0 = null;
            this.lock_pointer_type = null;
            if (!this.allowed_channel) this.lock_channel = null;
        }
        this._renderAll();
        this._emit('change', { point_count: this.point_count(), stroke_count: this.strokes.length, reason: 'undo' });
        return true;
    };

    CaosSignaturePad.prototype.clear = function () {
        this.strokes = [];
        this.stroke_ids = [];
        this._next_stroke = 0;
        this._drawing = false;
        this._active_pointer = null;
        this._t0 = null;
        this.lock_channel = this.allowed_channel || null;
        this.lock_pointer_type = null;
        this.reference_traces = null;
        this._renderAll();
        this._emit('change', { point_count: 0, stroke_count: 0, reason: 'clear' });
    };

    CaosSignaturePad.prototype.set_guide_visible = function (visible) {
        this.guide_visible = !!visible;
        if (this.guideBtn) {
            this.guideBtn.textContent = this.guide_visible ? '辅助线：开' : '辅助线：关';
            this.guideBtn.setAttribute('aria-pressed', this.guide_visible ? 'true' : 'false');
        }
        this._drawGuide();
    };

    CaosSignaturePad.prototype.set_allowed_channel = function (channel) {
        var ch = resolveChannelOption(channel);
        this.allowed_channel = ch;
        this.lock_channel = ch || null;
        this.lock_pointer_type = null;
        this.clear();
        this._renderChannelSwitch();
        this._emit('channel', { input_type: ch || '', switched: true });
    };

    CaosSignaturePad.prototype.clear_ink = function (keepReference) {
        var savedRef = keepReference ? this.reference_traces : null;
        this.clear();
        this.reference_traces = savedRef;
        this._renderAll();
    };

    CaosSignaturePad.prototype.set_reference_traces = function (traces) {
        this.reference_traces = Array.isArray(traces) ? traces : null;
        this._drawReference();
    };

    CaosSignaturePad.prototype.clear_reference = function () {
        this.reference_traces = null;
        this._drawReference();
    };

    CaosSignaturePad.prototype.get_ink_strokes = function () {
        return this.strokes.map(function (s) { return s.slice(); });
    };

    CaosSignaturePad.prototype.toCleanImageDataURL = function () {
        var c = document.createElement('canvas');
        c.width = LOGICAL_W;
        c.height = LOGICAL_H;
        var ctx = c.getContext('2d');
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(0, 0, c.width, c.height);
        drawStrokesOnCanvas(ctx, this.strokes, c.width, c.height, '#111111', 4.2, 1);
        return c.toDataURL('image/png');
    };

    CaosSignaturePad.prototype.local_check = function () {
        var pts = [];
        var tMin = Infinity, tMax = -Infinity;
        var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
        for (var s = 0; s < this.strokes.length; s++) {
            var st = this.strokes[s];
            for (var i = 0; i < st.length; i++) {
                var p = st[i];
                pts.push(p);
                if (p.t < tMin) tMin = p.t;
                if (p.t > tMax) tMax = p.t;
                if (p.x < minX) minX = p.x;
                if (p.x > maxX) maxX = p.x;
                if (p.y < minY) minY = p.y;
                if (p.y > maxY) maxY = p.y;
            }
        }
        var n = pts.length;
        var duration = isFinite(tMax) ? (tMax - tMin) : 0;
        if (!n) return { ok: false, message: '请先在米字框内手写完整签名', points: 0 };
        if (n < 20) return { ok: false, message: '有效笔迹点过少，请不要只画极短一笔', points: n };
        if (duration < 0.22) return { ok: false, message: '书写时间过短，请按平时写字的节奏完整签名', points: n, duration: duration };
        if (this.strokes.length <= 1 && n < 35) {
            return { ok: false, message: '只检测到一笔短划，请签下完整姓名', points: n };
        }
        var spanX = maxX - minX;
        if (spanX < 120) {
            return { ok: false, message: '签名横向展开太小，请在米字框内舒展地写下完整姓名', points: n };
        }
        return {
            ok: true, message: '本地自检通过', points: n, duration: duration,
            strokes: this.strokes.length
        };
    };

    CaosSignaturePad.prototype.get_payload = function () {
        var flat = [];
        var pressureVals = [];
        var strokeNo = 0;
        var channel = this.lock_channel || '';
        for (var s = 0; s < this.strokes.length; s++) {
            var st = this.strokes[s];
            if (st.length < 2) continue;
            var stride = st.length > 1800 ? Math.ceil(st.length / 1800) : 1;
            for (var i = 0; i < st.length; i += stride) {
                var p = st[i];
                var item = { x: Math.round(p.x * 100) / 100, y: Math.round(p.y * 100) / 100,
                             t: Math.round(p.t * 10000) / 10000, stroke: strokeNo };
                if (channel) item.input_type = channel;
                if (typeof p.pressure === 'number') {
                    item.pressure = Math.round(p.pressure * 1000) / 1000;
                    pressureVals.push(item.pressure);
                }
                if (typeof p.r === 'number' && p.r > 0) item.r = Math.round(p.r * 10) / 10;
                flat.push(item);
            }
            var lastP = st[st.length - 1];
            var lastOut = flat[flat.length - 1];
            if (lastP && lastOut && (lastOut.x !== lastP.x || lastOut.y !== lastP.y)) {
                var tail = { x: Math.round(lastP.x * 100) / 100, y: Math.round(lastP.y * 100) / 100,
                             t: Math.round(lastP.t * 10000) / 10000, stroke: strokeNo };
                if (channel) tail.input_type = channel;
                if (typeof lastP.pressure === 'number') {
                    tail.pressure = Math.round(lastP.pressure * 1000) / 1000;
                    pressureVals.push(tail.pressure);
                }
                if (typeof lastP.r === 'number' && lastP.r > 0) tail.r = Math.round(lastP.r * 10) / 10;
                flat.push(tail);
            }
            strokeNo += 1;
        }
        if (!channel) {
            for (var j = 0; j < flat.length; j++) {
                if (flat[j].input_type) { channel = flat[j].input_type; break; }
            }
        }
        var pst = calcStats(pressureVals);
        var hasPressure = pressureVals.length >= 20 && (pst.max - pst.min) >= 0.05 && pst.std >= 0.015;
        return {
            strokes: flat,
            input_type: channel || this.allowed_channel || 'mouse',
            t_unit: 's',
            canvas_w: LOGICAL_W,
            canvas_h: LOGICAL_H,
            has_pressure: hasPressure
        };
    };

    CaosSignaturePad.prototype.point_count = function () {
        var n = 0;
        this.strokes.forEach(function (s) { n += s.length; });
        return n;
    };

    CaosSignaturePad.prototype.destroy = function () {
        this._destroyed = true;
        if (this._ro) { try { this._ro.disconnect(); } catch (e) { /* ignore */ } this._ro = null; }
        if (this.rootEl && this.rootEl.parentNode) this.rootEl.parentNode.removeChild(this.rootEl);
    };

    /* ====================================================================
     * CaosSignatureWizard —— 分通道 1~3 次校准向导
     * ==================================================================== */
    function CaosSignatureWizard(container, options) {
        this.container = typeof container === 'string' ? document.querySelector(container) : container;
        this.options = options || {};
        this.calibrate_url = this.options.calibrate_url || '/api/biometrics/signature/calibrate';
        this.policy = this.options.default_policy || 'smart';
        var hasTouch = (typeof navigator !== 'undefined' && (navigator.maxTouchPoints || 0) > 0);
        var coarseTouch = isCoarseTouchDevice();
        this.channels = {
            mouse: { enabled: !coarseTouch, samples: [], summary: null, pending: false },
            touchpad: { enabled: false, samples: [], summary: null, pending: false },
            touch: { enabled: coarseTouch || hasTouch, samples: [], summary: null, pending: false },
            pen: { enabled: false, samples: [], summary: null, pending: false }
        };
        if (Array.isArray(this.options.initial_channels) && this.options.initial_channels.length) {
            var initSet = {};
            this.options.initial_channels.forEach(function (k) { initSet[k] = true; });
            CHANNEL_LIST.forEach(function (k) { this.channels[k].enabled = !!initSet[k]; }, this);
        }
        this.active_channel = this._firstEnabled();
        this._policy_epoch = 0;
        this._channel_epoch = {};
        this._busy_channels = {};
        this._needs_new_stroke = {};
        for (var ci = 0; ci < CHANNEL_LIST.length; ci++) {
            var ck0 = CHANNEL_LIST[ci];
            this._channel_epoch[ck0] = 0;
            this._busy_channels[ck0] = false;
            this._needs_new_stroke[ck0] = false;
        }
        this._policy_pending = false;
        this._destroyed = false;

        this._buildDom();
        this._bindDocPenDetect();
        this._renderTabs();
        this._mountPad();
        this._renderSamples();
        this._renderOverall();
    }

    CaosSignatureWizard.prototype._firstEnabled = function () {
        var self = this;
        var keys = CHANNEL_LIST.filter(function (k) { return self.channels[k].enabled; });
        return keys[0] || 'mouse';
    };

    CaosSignatureWizard.prototype._enabledKeys = function () {
        var self = this;
        return CHANNEL_LIST.filter(function (k) { return self.channels[k].enabled; });
    };

    CaosSignatureWizard.prototype._buildDom = function () {
        var root = el('div', 'caos-wiz');
        var head = el('div', 'caos-wiz-head');
        var title = el('div', 'fw-semibold', '分通道签名录入');
        title.style.fontSize = '.9rem';
        var sub = el('div', 'text-muted small', '鼠标与触控板独立建模、互不混样；勾选常用的方式分别校准（每种目标 3 次，智能策略达标可提前完成）');
        sub.style.fontSize = '.78rem';
        head.appendChild(title);
        head.appendChild(sub);
        root.appendChild(head);

        var chRow = el('div', 'caos-wiz-channels');
        chRow.setAttribute('role', 'group');
        chRow.setAttribute('aria-label', '选择要校准的输入方式');
        var labelsMeta = [
            { k: 'mouse', label: '鼠标', tag: '外接/主控鼠标' },
            { k: 'touchpad', label: '触控板', tag: '笔记本触控板，手动勾选' },
            { k: 'touch', label: '触摸屏', tag: (navigator.maxTouchPoints || 0) > 0 ? '检测到触屏' : '可手动勾选' },
            { k: 'pen', label: '触控笔 / 手写笔', tag: '可勾选或用笔触发' }
        ];
        this.chCheckboxes = {};
        var self = this;
        labelsMeta.forEach(function (m) {
            var lab = el('label', 'form-check form-check-inline mb-0');
            var cb = el('input', 'form-check-input');
            cb.type = 'checkbox';
            cb.checked = self.channels[m.k].enabled;
            cb.setAttribute('data-channel', m.k);
            cb.addEventListener('change', function () { self._onChannelToggle(m.k, cb.checked); });
            var span = el('span', 'form-check-label');
            span.appendChild(document.createTextNode(m.label + ' '));
            var small = el('small', 'text-muted', '(' + m.tag + ')');
            span.appendChild(small);
            lab.appendChild(cb);
            lab.appendChild(span);
            chRow.appendChild(lab);
            self.chCheckboxes[m.k] = cb;
        });
        root.appendChild(chRow);

        var polWrap = el('div', 'caos-wiz-policy-wrap');
        var polLabel = el('label', null, '校准策略');
        var polSel = el('select', 'form-select form-select-sm');
        polSel.style.maxWidth = '100%';
        polSel.style.minWidth = '0';
        polSel.style.flex = '1 1 480px';
        polLabel.htmlFor = 'caos-sig-pol-' + Math.random().toString(36).slice(2, 8);
        polSel.id = polLabel.htmlFor;
        var o1 = el('option', null, '智能校准（推荐）：高质量 1 次可先完成，2 次一致免第 3 次，目标 3 次');
        o1.value = 'smart';
        var o2 = el('option', null, '严格三次：每种勾选的方式必须录满 3 次且一致性达标');
        o2.value = 'strict';
        polSel.appendChild(o1);
        polSel.appendChild(o2);
        polSel.value = this.policy;
        polSel.title = polSel.options[polSel.selectedIndex].textContent;
        polSel.addEventListener('change', function () {
            polSel.title = polSel.options[polSel.selectedIndex].textContent;
            self._onPolicyChange(polSel.value);
        });
        polWrap.appendChild(polLabel);
        polWrap.appendChild(polSel);
        root.appendChild(polWrap);
        this.policySelect = polSel;

        this.tabsEl = el('div', 'caos-wiz-tabs');
        this.tabsEl.setAttribute('role', 'tablist');
        this.tabsEl.setAttribute('aria-label', '输入方式切换');
        root.appendChild(this.tabsEl);

        this.instructionEl = el('div', 'caos-wiz-instruction');
        root.appendChild(this.instructionEl);

        this.padHost = el('div');
        root.appendChild(this.padHost);

        var actBar = el('div', 'caos-sig-toolbar');
        this.collectBtn = button('btn btn-sm btn-primary', '采集本次并校准', '将当前签名提交到校准服务核对通道与一致性');
        this.clearLocalBtn = button('btn btn-sm btn-outline-secondary', '清除重写');
        var spacer = el('span', 'spacer');
        this.nextBtn = button('btn btn-sm btn-outline-primary', '下一种方式 →');
        actBar.appendChild(this.collectBtn);
        actBar.appendChild(this.clearLocalBtn);
        actBar.appendChild(spacer);
        actBar.appendChild(this.nextBtn);
        root.appendChild(actBar);

        this.collectBtn.addEventListener('click', function () { self.collectCurrent(); });
        this.clearLocalBtn.addEventListener('click', function () {
            self._needs_new_stroke[self.active_channel] = false;
            self._renderCollectButton();
            self.pad && self.pad.clear();
        });
        this.nextBtn.addEventListener('click', function () { self.focusNextChannel(); });

        this.bannerEl = el('div', 'caos-wiz-banner is-info');
        this.bannerEl.setAttribute('role', 'status');
        this.bannerEl.setAttribute('aria-live', 'polite');
        this.bannerEl.textContent = isCoarseTouchDevice()
            ? '当前为触屏设备，默认使用「触摸屏」通道，请直接用一根手指书写；如需用鼠标/触控板请勾选上方对应项分开采集。'
            : '先用鼠标签下第 1 次；如需用触控板登录请勾选「触控板」分开采集。系统会告诉你能否提前完成。';
        root.appendChild(this.bannerEl);

        this.samplesEl = el('div', 'caos-wiz-samples');
        root.appendChild(this.samplesEl);

        var foot = el('div', 'caos-wiz-footer');
        this.overallEl = el('span', 'text-muted');
        foot.appendChild(this.overallEl);
        root.appendChild(foot);

        this.container.innerHTML = '';
        this.container.appendChild(root);
        this.rootEl = root;
    };

    CaosSignatureWizard.prototype._bindDocPenDetect = function () {
        var self = this;
        this._docPointerHandler = function (ev) {
            if (self._destroyed || ev.pointerType !== 'pen') return;
            if (!self.channels.pen.enabled) {
                self.channels.pen.enabled = true;
                if (self.chCheckboxes.pen) self.chCheckboxes.pen.checked = true;
                self._renderTabs();
                self._renderOverall();
                self._setBanner('检测到触控笔（pen）输入，已自动勾选「触控笔 / 手写笔」通道。可点击上方「触控笔」标签切换过去校准。', 'ok');
            }
        };
        document.addEventListener('pointerdown', this._docPointerHandler, true);
    };

    CaosSignatureWizard.prototype._onChannelToggle = function (ck, enabled) {
        this.channels[ck].enabled = enabled;
        if (!enabled && this.active_channel === ck) {
            this.active_channel = this._firstEnabled();
            if (this.pad) this.pad.set_allowed_channel(this.active_channel);
        }
        if (enabled && this._enabledKeys().length === 1) {
            this.active_channel = ck;
            if (this.pad) this.pad.set_allowed_channel(ck);
        }
        this._renderTabs();
        this._renderSamples();
        this._renderInstruction();
        this._renderCollectButton();
        this._renderOverall();
    };

    CaosSignatureWizard.prototype._onPolicyChange = function (policy) {
        var next = policy === 'strict' ? 'strict' : 'smart';
        if (next === this.policy) return;
        this.policy = next;
        this._policy_epoch += 1;
        var epoch = this._policy_epoch;
        this._policy_pending = true;
        this._renderOverall();
        this._setBanner('正在按新的「' + (next === 'strict' ? '严格三次' : '智能') + '」策略重新评估已采集样本…', 'info');

        var self = this;
        var keys = this._enabledKeys();
        var chain = Promise.resolve();
        keys.forEach(function (ck) {
            chain = chain.then(function () {
                var list = self.channels[ck].samples;
                if (!list.length) {
                    self.channels[ck].summary = null;
                    return;
                }
                return self._postSummary(ck, list.map(function (x) { return x.payload; }))
                    .then(function (sum) {
                        if (self._destroyed || self._policy_epoch !== epoch) return;
                        self.channels[ck].summary = sum;
                    });
            });
        });
        chain.catch(function (err) {
            if (self._destroyed || self._policy_epoch !== epoch) return;
            self._setBanner('策略切换后重新校准失败：' + err.message + '。请增删一次样本触发重新评估。', 'error');
        }).finally(function () {
            if (self._destroyed || self._policy_epoch !== epoch) return;
            self._policy_pending = false;
            self._renderTabs();
            self._renderSamples();
            self._renderOverall();
        });
    };

    CaosSignatureWizard.prototype._postSummary = function (ck, payloads, policyOverride) {
        var self = this;
        var body = {
            channel: ck,
            existing: payloads.slice(0, -1),
            candidate: payloads[payloads.length - 1],
            policy: policyOverride || this.policy
        };
        return fetch(this.calibrate_url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        }).then(function (res) {
            return res.json().catch(function () { return null; }).then(function (data) {
                if (!res.ok || !data) {
                    throw new Error((data && (data.error || data.message)) || ('HTTP ' + res.status));
                }
                return data.channel_summary || null;
            });
        });
    };

    CaosSignatureWizard.prototype._renderTabs = function () {
        var self = this;
        this.tabsEl.innerHTML = '';
        var keys = this._enabledKeys();
        if (keys.indexOf(this.active_channel) === -1) this.active_channel = keys[0] || 'mouse';
        keys.forEach(function (ck) {
            var ch = self.channels[ck];
            var summary = ch.summary;
            var cls = 'caos-wiz-tab';
            if (ck === self.active_channel) cls += ' is-active';
            if (summary && summary.can_finish && !summary.recommended_more) cls += ' is-ready';
            else if (summary && summary.can_finish) cls += ' is-advised';
            var b = button(cls, '', '切换到' + CHANNEL_LABELS[ck] + '通道');
            b.setAttribute('role', 'tab');
            b.setAttribute('aria-selected', ck === self.active_channel ? 'true' : 'false');
            b.appendChild(el('span', null, CHANNEL_SHORT[ck]));
            b.appendChild(el('span', 'pill', ch.samples.length + '/3'));
            b.addEventListener('click', function () { self.switchChannel(ck); });
            self.tabsEl.appendChild(b);
        });
    };

    CaosSignatureWizard.prototype._renderInstruction = function () {
        this.instructionEl.textContent = CHANNEL_INSTRUCTIONS[this.active_channel] || '';
    };

    CaosSignatureWizard.prototype._mountPad = function () {
        var self = this;
        if (this.pad) { this.pad.destroy(); this.pad = null; }
        this._renderInstruction();
        this.pad = new CaosSignaturePad(this.padHost, {
            allowed_channel: this.active_channel,
            toolbar: true,
            on_event: function (type, detail) {
                if (self._destroyed) return;
                if (type === 'reject') {
                    self._setBanner(detail.message || '输入方式不匹配', 'warn');
                } else if (type === 'change') {
                    if (detail.point_count !== 0 || detail.reason === 'clear') {
                        self._needs_new_stroke[self.active_channel] = false;
                    }
                    self._renderCollectButton();
                }
            }
        });
        this._renderCollectButton();
    };

    CaosSignatureWizard.prototype.switchChannel = function (ck) {
        if (!this.channels[ck] || !this.channels[ck].enabled) return;
        this.active_channel = ck;
        this._renderTabs();
        this._mountPad();
        this._renderSamples();
        var sum = this.channels[ck].summary;
        if (sum) {
            this._setBanner(sum.message, summaryTone(sum));
        } else {
            this._setBanner('已切换到「' + CHANNEL_LABELS[ck] + '」，请在该通道签名后点击「采集本次并校准」。', 'info');
        }
    };

    CaosSignatureWizard.prototype.focusNextChannel = function () {
        var keys = this._enabledKeys();
        var idx = keys.indexOf(this.active_channel);
        for (var step = 1; step <= keys.length; step++) {
            var ck = keys[(idx + step) % keys.length];
            if (!this.channels[ck].summary || !this.channels[ck].summary.can_finish) {
                this.switchChannel(ck);
                return;
            }
        }
        if (keys.length > 1) {
            this.switchChannel(keys[(idx + 1) % keys.length]);
        }
    };

    CaosSignatureWizard.prototype._setBanner = function (text, tone) {
        if (!this.bannerEl) return;
        this.bannerEl.textContent = text || '';
        this.bannerEl.className = 'caos-wiz-banner is-' + (tone || 'info');
    };

    CaosSignatureWizard.prototype._renderCollectButton = function () {
        if (!this.collectBtn) return;
        var ch = this.active_channel;
        var busy = !!this._busy_channels[ch];
        var needNew = !!this._needs_new_stroke[ch];
        this.collectBtn.disabled = busy || needNew;
        this.collectBtn.textContent = busy ? '正在校准…' : '采集本次并校准';
        this.collectBtn.title = needNew ? '上一次样本未通过，请先点「清除重写」或在框内补写后再采集' : '';
    };

    CaosSignatureWizard.prototype.collectCurrent = function () {
        var self = this;
        var ck = this.active_channel;
        if (this._destroyed || this._busy_channels[ck]) return;
        if (!this.channels[ck].enabled) return;
        var existingCount = this.channels[ck].samples.length;
        if (existingCount >= 3) {
            this._setBanner(CHANNEL_LABELS[ck] + '已满 3 次基准，如需替换请点击样本卡右上角删除其中一次。', 'warn');
            return;
        }
        if (this._needs_new_stroke[ck]) {
            this._setBanner('请先点「清除重写」或在当前签名上补充笔画后再提交新样本。', 'warn');
            return;
        }
        var local = this.pad.local_check();
        if (!local.ok) {
            this._setBanner(local.message, 'warn');
            return;
        }

        var payload = this.pad.get_payload();
        // 同步消费本次准入资格，防止快速双击产生并发重复请求
        this._busy_channels[ck] = true;
        var chEpoch = ++this._channel_epoch[ck];
        var polEpoch = this._policy_epoch;
        var existing = this.channels[ck].samples.map(function (s) { return s.payload; });
        this._renderCollectButton();

        fetch(this.calibrate_url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ channel: ck, existing: existing, candidate: payload, policy: this.policy })
        }).then(function (res) {
            return res.json().catch(function () { return null; }).then(function (data) {
                if (self._destroyed || self._channel_epoch[ck] !== chEpoch || self._policy_epoch !== polEpoch) {
                    return;  // 迟到结果归属旧上下文，丢弃不落地
                }
                if (!res.ok || !data) {
                    throw new Error((data && (data.error || data.message)) || ('校准请求失败（HTTP ' + res.status + '）'));
                }
                if (!data.candidate_ok) {
                    self._needs_new_stroke[ck] = true;
                    var msgs = (data.issues || []).join('；');
                    self._setBanner('本次未计入「' + CHANNEL_SHORT[ck] + '」通道：' + (msgs || '请按平时习惯重写') +
                        '。请点「清除重写」后重新签。', 'error');
                    return;
                }
                var thumb = renderThumbnail(dataStrokesForThumb(payload.strokes));
                self.channels[ck].samples.push({
                    payload: payload,
                    quality: (data.candidate && data.candidate.quality) || 0,
                    thumb: thumb
                });
                self.channels[ck].summary = data.channel_summary;
                self._needs_new_stroke[ck] = false;
                self.pad.clear();
                self._renderTabs();
                self._renderSamples();
                self._renderOverall();
                var tone = summaryTone(data.channel_summary);
                var extra = (data.channel_summary && data.channel_summary.tips && data.channel_summary.tips.length)
                    ? (' 小提示：' + data.channel_summary.tips.join('；')) : '';
                self._setBanner(data.channel_summary.message + extra, tone);
                self._notifyChange();
            }).catch(function (err) {
                if (self._destroyed || self._channel_epoch[ck] !== chEpoch || self._policy_epoch !== polEpoch) return;
                self._setBanner('校准服务暂时不可用：' + (err && err.message ? err.message : err) + '。样本未写入，可直接重试。', 'error');
            }).finally(function () {
                self._busy_channels[ck] = false;
                if (!self._destroyed) self._renderCollectButton();
            });
        }).catch(function (err) {
            self._busy_channels[ck] = false;
            if (!self._destroyed) {
                self._renderCollectButton();
                self._setBanner('网络异常：' + (err && err.message ? err.message : err), 'error');
            }
        });
    };

    function dataStrokesForThumb(flatPoints) {
        var groups = [];
        var lastId = null;
        (flatPoints || []).forEach(function (p) {
            if (p.stroke !== lastId) {
                groups.push([]);
                lastId = p.stroke;
            }
            groups[groups.length - 1].push({ x: p.x, y: p.y });
        });
        return groups;
    }

    function renderThumbnail(strokes) {
        var c = document.createElement('canvas');
        c.width = 250;
        c.height = 100;
        var ctx = c.getContext('2d');
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(0, 0, 250, 100);
        drawStrokesOnCanvas(ctx, strokes, 250, 100, '#1b2432', 1.5, 1);
        return c.toDataURL('image/png');
    }

    CaosSignatureWizard.prototype._removeSample = function (ck, idx) {
        var self = this;
        var ch = this.channels[ck];
        if (idx < 0 || idx >= ch.samples.length) return;
        ch.samples.splice(idx, 1);
        var epoch = ++this._channel_epoch[ck];
        var polEpoch = this._policy_epoch;
        this._needs_new_stroke[ck] = false;
        if (!ch.samples.length) {
            ch.summary = null;
            ch.pending = false;
            this._renderTabs();
            this._renderSamples();
            this._renderOverall();
            this._setBanner('已清空「' + CHANNEL_LABELS[ck] + '」样本，可重新采集。', 'info');
            return;
        }
        ch.pending = true;
        ch.summary = { can_finish: false, recommended_more: true, message: '正在重新计算删除后的样本一致性…' };
        this._renderTabs();
        this._renderSamples();
        this._renderOverall();
        var payloads = ch.samples.map(function (s) { return s.payload; });
        this._postSummary(ck, payloads).then(function (sum) {
            if (self._destroyed || self._channel_epoch[ck] !== epoch || self._policy_epoch !== polEpoch) return;
            ch.pending = false;
            ch.summary = sum;
            self._renderTabs();
            self._renderSamples();
            self._renderOverall();
            self._setBanner('已删除并重新评估：' + (sum ? sum.message : ''), summaryTone(sum));
        }).catch(function (err) {
            if (self._destroyed || self._channel_epoch[ck] !== epoch || self._policy_epoch !== polEpoch) return;
            ch.pending = false;
            ch.summary = { can_finish: false, recommended_more: true, message: '重新评估失败：' + err.message };
            self._renderTabs();
            self._renderSamples();
            self._renderOverall();
        });
    };

    CaosSignatureWizard.prototype._renderSamples = function () {
        var self = this;
        var ck = this.active_channel;
        var ch = this.channels[ck];
        this.samplesEl.innerHTML = '';
        if (!ch.samples.length) {
            var empty = el('div', 'caos-wiz-empty', '当前「' + CHANNEL_LABELS[ck] + '」还没有样本，目标 3 次。');
            empty.style.gridColumn = '1 / -1';
            this.samplesEl.appendChild(empty);
            return;
        }
        ch.samples.forEach(function (s, idx) {
            var isOutlier = !!(ch.summary && typeof ch.summary.outlier_index === 'number'
                && ch.summary.outlier_index === idx);
            var card = el('div', isOutlier ? 'caos-wiz-sample is-outlier' : 'caos-wiz-sample');
            var top = el('div', 'row-top');
            top.appendChild(el('strong', null, '第 ' + (idx + 1) + ' 次'));
            var delBtn = button('btn btn-sm btn-link text-danger p-0', '删除');
            delBtn.style.fontSize = '.76rem';
            delBtn.addEventListener('click', function () { self._removeSample(ck, idx); });
            top.appendChild(delBtn);
            card.appendChild(top);
            if (s.thumb) {
                var img = el('img');
                img.alt = CHANNEL_SHORT[ck] + '第 ' + (idx + 1) + ' 次签名预览';
                img.src = s.thumb;
                card.appendChild(img);
            }
            card.appendChild(el('div', 'text-muted', '质量 ' + Number(s.quality || 0).toFixed(2)));
            if (ch.summary && ch.summary.min_pairwise != null && ch.samples.length > 1) {
                card.appendChild(el('div', 'text-muted', '最低两两 ' + Number(ch.summary.min_pairwise).toFixed(2)));
            }
            if (isOutlier) {
                var tag = el('div', 'caos-wiz-outlier-tip', '与其他样本偏差较大，建议删除');
                card.appendChild(tag);
            }
            self.samplesEl.appendChild(card);
        });
    };

    CaosSignatureWizard.prototype.canSubmit = function () {
        if (this._policy_pending) return { ok: false, message: '正在按新策略重新评估已采集样本，请稍候' };
        var keys = this._enabledKeys();
        if (!keys.length) return { ok: false, message: '请至少勾选一种输入方式（鼠标、触控板、触摸屏或触控笔）' };
        var warnChannels = [];
        for (var i = 0; i < keys.length; i++) {
            var ck = keys[i];
            var ch = this.channels[ck];
            if (ch.pending || this._busy_channels[ck]) {
                return { ok: false, message: '「' + CHANNEL_LABELS[ck] + '」样本正在校验，请稍候' };
            }
            if (!ch.samples.length || !ch.summary || !ch.summary.can_finish) {
                var detail = ch.summary && ch.summary.message ? ch.summary.message : ('已采 ' + ch.samples.length + ' 次');
                return { ok: false, message: '「' + CHANNEL_LABELS[ck] + '」尚未满足校准条件：' + detail };
            }
            if (ch.summary.warning || ch.summary.level === 'warning') warnChannels.push(CHANNEL_SHORT[ck]);
        }
        if (warnChannels.length) {
            return {
                ok: true, warn: true,
                message: '「' + warnChannels.join('、') + '」为一致性警告档（可提交但登录容错小，建议先修正）'
            };
        }
        return { ok: true, warn: false, message: '所有已勾选通道均满足校准要求' };
    };

    CaosSignatureWizard.prototype._renderOverall = function () {
        if (!this.overallEl) return;
        var check = this.canSubmit();
        if (check.ok) {
            this.overallEl.textContent = (check.warn ? '⚠ ' : '✓ ') +
                check.message + (check.warn ? '' : '，可以提交保存');
            this.overallEl.className = check.warn ? 'text-warning fw-semibold' : 'text-muted';
        } else {
            this.overallEl.textContent = check.message;
            this.overallEl.className = 'text-muted';
        }
        this._renderCollectButton();
    };

    CaosSignatureWizard.prototype._notifyChange = function () {
        if (typeof this.options.on_change === 'function') {
            try { this.options.on_change(this.canSubmit(), this.build_bundle()); } catch (e) { /* ignore */ }
        }
    };

    CaosSignatureWizard.prototype.build_bundle = function () {
        var self = this;
        var out = {};
        this._enabledKeys().forEach(function (ck) {
            if (self.channels[ck].samples.length) {
                out[ck] = self.channels[ck].samples.map(function (s) { return s.payload; });
            }
        });
        return { version: 1, policy: this.policy, channels: out };
    };

    CaosSignatureWizard.prototype.destroy = function () {
        this._destroyed = true;
        this._policy_epoch += 1;
        for (var di = 0; di < CHANNEL_LIST.length; di++) {
            var k = CHANNEL_LIST[di];
            if (typeof this._channel_epoch[k] === 'number') this._channel_epoch[k] += 1;
        }
        if (this._docPointerHandler) {
            document.removeEventListener('pointerdown', this._docPointerHandler, true);
            this._docPointerHandler = null;
        }
        if (this.pad) { this.pad.destroy(); this.pad = null; }
        if (this.rootEl && this.rootEl.parentNode) this.rootEl.parentNode.removeChild(this.rootEl);
    };

    window.CaosSignaturePad = CaosSignaturePad;
    window.CaosSignatureWizard = CaosSignatureWizard;
    window.CaosSignatureDefaultChannel = {
        isCoarse: isCoarseTouchDevice,
        channel: defaultChannelForDevice,
        resolve: resolveChannelOption,
    };
    window.CaosSignatureChannels = CHANNEL_SHORT;})();
