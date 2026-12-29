/* Externalized page script (strict script-src CSP compliant). */
    document.addEventListener('DOMContentLoaded', function () {
        function setStatus(el, text, type) {
            if (!el) return;
            el.textContent = text;
            el.classList.remove('is-error', 'is-ok');
            if (type === 'error') el.classList.add('is-error');
            if (type === 'ok') el.classList.add('is-ok');
        }

        // ---------- 提交态：采集区盖玻璃 + 双环 + 分阶段文案 ----------
        var busyTimers = {};
        function showBusy(el, title, sub, slowText) {
            if (!el) return;
            var titleEl = el.querySelector('.bio-busy-title');
            var subEl = el.querySelector('.bio-busy-sub');
            if (titleEl && title) titleEl.textContent = title;
            if (subEl && sub) subEl.textContent = sub;
            el.hidden = false;
            void el.offsetWidth;            // 先让浏览器落到 0 透明度，过渡才生效
            el.classList.add('is-on');
            // 提交期间锁住顶部“密码/多模态”与子模态切换，避免中途改模式
            var shell = document.getElementById('loginShell');
            if (shell) shell.classList.add('is-submitting');
            clearTimeout(busyTimers[el.id]);
            if (slowText) {
                busyTimers[el.id] = setTimeout(function () {
                    if (subEl) subEl.textContent = slowText;
                }, 4000);
            }
        }
        function resetBusy() {
            ['faceBusy', 'voiceBusy', 'signatureBusy'].forEach(function (id) {
                var el = document.getElementById(id);
                if (!el) return;
                clearTimeout(busyTimers[id]);
                el.classList.remove('is-on');
                el.hidden = true;
            });
            var pwdBtn = document.getElementById('passwordSubmit');
            if (pwdBtn) {
                pwdBtn.classList.remove('is-loading');
                pwdBtn.disabled = false;
                pwdBtn.innerHTML = '<span>登 录</span><i class="fas fa-arrow-right"></i>';
            }
            var shell = document.getElementById('loginShell');
            if (shell) shell.classList.remove('is-submitting');
            var pForm = document.getElementById('passwordForm');
            if (pForm) delete pForm.dataset.busy;   // 允许后退回来后重新提交
        }
        // 从 bfcache 返回（浏览器后退）时，把遮罩和按钮状态一起还原
        window.addEventListener('pageshow', function (event) {
            if (!event.persisted) return;
            resetBusy();
            var startEl = document.getElementById('startCameraBtn');
            var captureEl = document.getElementById('captureBtn');
            var videoEl = document.getElementById('videoElement');
            var frameEl = document.getElementById('bioFrame');
            if (videoEl) videoEl.srcObject = null;
            if (frameEl) frameEl.classList.remove('live');
            if (startEl) startEl.style.display = '';
            if (captureEl) captureEl.disabled = true;
        });

        // ---------- 密码可见性 ----------
        var eyeBtn = document.getElementById('passwordEye');
        var pwdInput = document.getElementById('password');
        if (eyeBtn && pwdInput) {
            eyeBtn.addEventListener('click', function () {
                var show = pwdInput.type === 'password';
                pwdInput.type = show ? 'text' : 'password';
                eyeBtn.innerHTML = '<i class="fas ' + (show ? 'fa-eye-slash' : 'fa-eye') + '"></i>';
                eyeBtn.setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
                pwdInput.focus();
            });
        }

        // ---------- 密码登录：提交后按钮转圈，避免“点了没反应”的错觉 ----------
        var passwordForm = document.getElementById('passwordForm');
        var passwordSubmit = document.getElementById('passwordSubmit');
        if (passwordForm && passwordSubmit) {
            passwordForm.addEventListener('submit', function (event) {
                if (passwordForm.dataset.busy === '1') {
                    event.preventDefault();     // 重复点击不再发第二次请求
                    return;
                }
                passwordForm.dataset.busy = '1';
                passwordSubmit.classList.add('is-loading');
                passwordSubmit.setAttribute('aria-busy', 'true');
                passwordSubmit.innerHTML = '<i class="btn-spin" aria-hidden="true"></i><span>验证中…</span>';
                var shell = document.getElementById('loginShell');
                if (shell) shell.classList.add('is-submitting');
            });
        }

        // ---------- 人脸登录 ----------
        var video = document.getElementById('videoElement');
        var startBtn = document.getElementById('startCameraBtn');
        var captureBtn = document.getElementById('captureBtn');
        var bioFrame = document.getElementById('bioFrame');
        var faceStatus = document.getElementById('faceStatus');
        var imageDataInput = document.getElementById('imageData');
        var faceForm = document.getElementById('faceForm');
        var faceBusy = document.getElementById('faceBusy');
        var stream = null;

        if (video && startBtn && captureBtn && faceStatus && imageDataInput && faceForm) {
            startBtn.addEventListener('click', async function () {
                try {
                    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                        throw new Error('当前环境不支持访问摄像头。请使用 localhost 或 https 协议访问。');
                    }
                    stream = await navigator.mediaDevices.getUserMedia({ video: true });
                    video.srcObject = stream;
                    startBtn.style.display = 'none';
                    captureBtn.disabled = false;
                    if (bioFrame) bioFrame.classList.add('live');
                    setStatus(faceStatus, '请正对摄像头，点击识别', 'ok');
                } catch (err) {
                    console.error('Error accessing camera:', err);
                    setStatus(faceStatus, '无法访问摄像头: ' + err.message, 'error');
                }
            });

            captureBtn.addEventListener('click', function () {
                if (!stream) return;
                setStatus(faceStatus, '正在识别…');
                captureBtn.disabled = true;
                startBtn.disabled = true;
                var canvas = document.createElement('canvas');
                canvas.width = video.videoWidth;
                canvas.height = video.videoHeight;
                var ctx = canvas.getContext('2d');
                ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
                imageDataInput.value = canvas.toDataURL('image/jpeg');

                // 提交后到服务端返回之间页面是静止的，这里给出可见的进行中状态
                showBusy(faceBusy, '正在比对面部特征', '首次识别需要加载模型，通常 1–3 秒',
                         '仍在比对，请不要关闭或刷新页面');
                // 先释放摄像头，避免遮罩盖着一帧冻结画面、也防止设备被占住
                if (stream) {
                    stream.getTracks().forEach(function (track) { track.stop(); });
                    stream = null;
                }
                video.srcObject = null;
                if (bioFrame) bioFrame.classList.remove('live');
                faceForm.submit();
            });

            // 离开人脸子模式或收起多模态面板时，记得关摄像头
            window.addEventListener('bio:stop-camera', function () {
                if (!stream) return;
                stream.getTracks().forEach(function (track) { track.stop(); });
                stream = null;
                video.srcObject = null;
                startBtn.style.display = '';
                captureBtn.disabled = true;
                if (bioFrame) bioFrame.classList.remove('live');
                setStatus(faceStatus, '摄像头已关闭');
            });
        }

        // ---------- 声纹登录：浏览器采集 PCM，前端编码 WAV ----------
        var recordBtn = document.getElementById('voiceRecordBtn');
        var voiceStatus = document.getElementById('voiceStatus');
        var voiceData = document.getElementById('voiceData');
        var voiceForm = document.getElementById('voiceForm');
        var voiceBusy = document.getElementById('voiceBusy');
        var voiceWave = document.getElementById('voiceWave');
        if (recordBtn && voiceStatus && voiceData && voiceForm) {
            var mediaStream = null, audioCtx = null, source = null, processor = null;
            var chunks = [], recording = false, stopTimer = null, sampleRate = 44100;

            var mergeChunks = function () {
                var total = chunks.reduce(function (n, c) { return n + c.length; }, 0);
                var merged = new Float32Array(total);
                var offset = 0;
                chunks.forEach(function (c) { merged.set(c, offset); offset += c.length; });
                return merged;
            };
            var writeString = function (view, offset, text) {
                for (var i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
            };
            var encodeWav = function (samples, rate) {
                var buffer = new ArrayBuffer(44 + samples.length * 2);
                var view = new DataView(buffer);
                writeString(view, 0, 'RIFF');
                view.setUint32(4, 36 + samples.length * 2, true);
                writeString(view, 8, 'WAVE');
                writeString(view, 12, 'fmt ');
                view.setUint32(16, 16, true);
                view.setUint16(20, 1, true);
                view.setUint16(22, 1, true);
                view.setUint32(24, rate, true);
                view.setUint32(28, rate * 2, true);
                view.setUint16(32, 2, true);
                view.setUint16(34, 16, true);
                writeString(view, 36, 'data');
                view.setUint32(40, samples.length * 2, true);
                var offset = 44;
                for (var i = 0; i < samples.length; i++, offset += 2) {
                    var s = Math.max(-1, Math.min(1, samples[i]));
                    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
                }
                return new Uint8Array(buffer);
            };
            var stopRecording = function () {
                if (!recording) return;
                recording = false;
                clearTimeout(stopTimer);
                recordBtn.innerHTML = '<i class="fas fa-microphone"></i>开始录音';
                recordBtn.classList.remove('is-recording');
                if (voiceWave) voiceWave.classList.remove('live');
                try { processor.disconnect(); source.disconnect(); } catch (e) { /* ignore */ }
                if (mediaStream) mediaStream.getTracks().forEach(function (t) { t.stop(); });
                if (audioCtx) audioCtx.close();
                var samples = mergeChunks();
                if (samples.length < sampleRate * 0.8) {
                    setStatus(voiceStatus, '录音太短，请重试（至少 1 秒）', 'error');
                    return;
                }
                var wav = encodeWav(samples, sampleRate);
                var binary = '';
                wav.forEach(function (b) { binary += String.fromCharCode(b); });
                voiceData.value = 'data:audio/wav;base64,' + btoa(binary);
                setStatus(voiceStatus, '录音完成，正在验证声纹…', 'ok');
                showBusy(voiceBusy, '正在校验声纹', '正在比对声纹模板，请稍候',
                         '仍在处理，请不要关闭或刷新页面');
                recordBtn.disabled = true;
                voiceForm.submit();
            };
            recordBtn.addEventListener('click', async function () {
                if (recording) { stopRecording(); return; }
                try {
                    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
                    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
                    sampleRate = audioCtx.sampleRate;
                    source = audioCtx.createMediaStreamSource(mediaStream);
                    processor = audioCtx.createScriptProcessor(4096, 1, 1);
                    chunks = [];
                    processor.onaudioprocess = function (e) {
                        if (recording) chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
                    };
                    source.connect(processor);
                    processor.connect(audioCtx.destination);
                    recording = true;
                    recordBtn.innerHTML = '<i class="fas fa-stop"></i>停止并验证';
                    recordBtn.classList.add('is-recording');
                    if (voiceWave) voiceWave.classList.add('live');
                    setStatus(voiceStatus, '正在录音，请朗读示例文本…（最长 8 秒）', 'ok');
                    stopTimer = setTimeout(stopRecording, 8000);
                } catch (err) {
                    setStatus(voiceStatus, '无法访问麦克风: ' + err.message, 'error');
                }
            });
        }

        // ---------- 签名登录：米字框鼠标/触摸屏/触控笔直接手写 ----------
        var sigHost = document.getElementById('loginSignaturePadHost');
        var clearBtn = document.getElementById('signatureClear');
        var guideToggle = document.getElementById('signatureGuideToggle');
        var submitBtn = document.getElementById('signatureSubmit');
        var signatureStatus = document.getElementById('signatureStatus');
        var signatureData = document.getElementById('signatureData');
        var signatureStrokes = document.getElementById('signatureStrokes');
        var signatureInputType = document.getElementById('signatureInputType');
        var signatureTUnit = document.getElementById('signatureTUnit');
        var signatureForm = document.getElementById('signatureForm');
        var signatureBusy = document.getElementById('signatureBusy');
        var loginSigPad = null;
        if (sigHost && window.CaosSignaturePad) {
            loginSigPad = new window.CaosSignaturePad(sigHost, {
                allowed_channel: 'mouse',
                channel_selector: true,
                toolbar: false,
                on_event: function (type, detail) {
                    if (type === 'reject') {
                        setStatus(signatureStatus, detail.message, 'error');
                    } else if (type === 'channel' && detail.switched) {
                        var hints = {
                            mouse: '已选择「鼠标」：请用鼠标在米字框内签名（若用触控板请先切到「触控板」）',
                            touchpad: '已选择「触控板」：请用笔记本触控板签名，不要混用外接鼠标',
                            touch: '已选择「触摸屏」：请用手指在屏幕上直接签名',
                            pen: '已选择「触控笔」：请用手写笔/触控笔在屏幕上签名'
                        };
                        setStatus(signatureStatus, hints[detail.input_type] || '先手写签名，再提交', '');
                    } else if (type === 'change' && signatureStatus) {
                        if (detail.point_count === 0) setStatus(signatureStatus, '先手写签名，再提交');
                        else setStatus(signatureStatus, '已书写 ' + detail.stroke_count + ' 笔，可提交签名');
                    }
                }
            });
            window.loginSignaturePad = loginSigPad;
        }
        if (clearBtn && loginSigPad) {
            clearBtn.addEventListener('click', function () {
                loginSigPad.clear();
                setStatus(signatureStatus, '已清除，请重新手写签名');
            });
        }
        if (guideToggle && loginSigPad) {
            guideToggle.addEventListener('click', function () {
                var next = !loginSigPad.guide_visible;
                loginSigPad.set_guide_visible(next);
                guideToggle.textContent = next ? '辅助线：开' : '辅助线：关';
                guideToggle.setAttribute('aria-pressed', next ? 'true' : 'false');
            });
        }
        if (submitBtn && loginSigPad && signatureForm && signatureData) {
            submitBtn.addEventListener('click', function () {
                if (signatureForm.dataset.busy === '1') return;
                var chk = loginSigPad.local_check();
                if (!chk.ok) {
                    setStatus(signatureStatus, chk.message, 'error');
                    return;
                }
                var payload = loginSigPad.get_payload();
                signatureData.value = loginSigPad.toCleanImageDataURL();
                if (signatureStrokes) signatureStrokes.value = JSON.stringify(payload.strokes);
                if (signatureInputType) signatureInputType.value = payload.input_type;
                if (signatureTUnit) signatureTUnit.value = payload.t_unit || 's';
                signatureForm.dataset.busy = '1';
                setStatus(signatureStatus, '正在验证签名…', 'ok');
                showBusy(signatureBusy, '正在比对签名', '正在比对字形、笔序与书写节奏，请稍候',
                         '仍在比对，请不要关闭或刷新页面');
                submitBtn.disabled = true;
                if (clearBtn) clearBtn.disabled = true;
                signatureForm.submit();
            });
        }
        window.addEventListener('pageshow', function () {
            if (signatureForm) delete signatureForm.dataset.busy;
            if (submitBtn) submitBtn.disabled = false;
            if (clearBtn) clearBtn.disabled = false;
        });

        // ---------- 多模态：可用性（已注册 + 本机硬件）与子模态切换 ----------
        var loginShell = document.getElementById('loginShell');
        var loginTab = document.getElementById('loginTab');
        var bioTab = document.getElementById('bio-tab');
        var bioModes = document.getElementById('bioModes');
        var bioHint = document.getElementById('bioHint');
        var modeButtons = bioModes
            ? Array.prototype.slice.call(bioModes.querySelectorAll('.bio-mode'))
            : [];
        var captureBlocks = {};
        Array.prototype.forEach.call(document.querySelectorAll('.bio-capture'), function (el) {
            captureBlocks[el.getAttribute('data-capture')] = el;
        });
        var BIO_COPY = {
            face: {
                icon: 'fa-face-smile',
                eyebrow: '人脸核验',
                title: '看向镜头<br><em>三秒完成核验</em>',
                sub: '保持正脸、摘下口罩，光线均匀时识别最快。',
                steps: ['开启摄像头', '正对取景框', '点击识别']
            },
            voiceprint: {
                icon: 'fa-wave-square',
                eyebrow: '声纹核验',
                title: '朗读一句口令<br><em>声纹即钥匙</em>',
                sub: '按提示朗读五个数字，系统会在 8 秒内完成声纹特征比对。',
                steps: ['开始录音', '朗读口令', '自动提交']
            },
            signature: {
                icon: 'fa-signature',
                eyebrow: '签名核验',
                title: '签下名字<br><em>笔迹即凭证</em>',
                sub: '签名会比对字形、笔序与书写节奏；鼠标、触摸屏、触控板或触控笔均可直接手写。',
                steps: ['框内手写签名', '保持笔顺节奏', '提交比对']
            }
        };

        function applyLoginMode(mode) {
            if (!loginShell) return;
            var wasBio = loginShell.classList.contains('is-bio');
            var isBio = mode !== 'password';
            loginShell.dataset.mode = mode;
            loginShell.classList.toggle('is-bio', isBio);
            if (isBio !== wasBio) {
                loginShell.classList.add('is-docking');
                clearTimeout(applyLoginMode._timer);
                applyLoginMode._timer = setTimeout(function () {
                    loginShell.classList.remove('is-docking');
                }, 780);
            }
            var copy = BIO_COPY[mode];
            if (!copy) return;
            var icon = document.getElementById('bioIcon');
            var eyebrow = document.getElementById('bioEyebrow');
            var title = document.getElementById('bioTitle');
            var sub = document.getElementById('bioSub');
            var steps = document.getElementById('bioSteps');
            if (icon) icon.className = 'fas ' + copy.icon;
            if (eyebrow) eyebrow.textContent = copy.eyebrow;
            if (title) title.innerHTML = copy.title;
            if (sub) sub.textContent = copy.sub;
            if (steps) {
                steps.innerHTML = copy.steps.map(function (txt, i) {
                    return '<li><span>0' + (i + 1) + '</span>' + txt + '</li>';
                }).join('');
            }
        }

        var currentMode = null;
        var hardware = { face: null, voiceprint: null, signature: null };
        var readyCount = 0;

        function probeHardware() {
            var found = {
                face: false,
                voiceprint: false,
                signature: true
            };
            if (!navigator.mediaDevices) return Promise.resolve(found);
            if (!navigator.mediaDevices.enumerateDevices) {
                found.face = !!navigator.mediaDevices.getUserMedia;
                found.voiceprint = !!(window.AudioContext || window.webkitAudioContext);
                return Promise.resolve(found);
            }
            return navigator.mediaDevices.enumerateDevices().then(function (devices) {
                found.face = !!navigator.mediaDevices.getUserMedia && devices.some(function (d) {
                    return d.kind === 'videoinput';
                });
                found.voiceprint = devices.some(function (d) { return d.kind === 'audioinput'; })
                    && !!(window.AudioContext || window.webkitAudioContext);
                return found;
            }).catch(function () { return found; });
        }

        function paintModes() {
            readyCount = 0;
            modeButtons.forEach(function (btn) {
                var key = btn.getAttribute('data-mode');
                var enrolled = btn.dataset.enrolled === '1';
                var allowed = btn.dataset.allowed === '1';
                var reason = '';
                if (!enrolled) reason = '未注册';
                else if (!allowed) reason = '未启用';
                else if (key !== 'signature' && !window.isSecureContext) reason = '需 HTTPS';
                else if (hardware[key] === false) reason = '硬件不支持';
                else if (hardware[key] === null) reason = '检测中…';
                var state = btn.querySelector('.bio-mode-state');
                if (state) state.textContent = reason;
                var usable = !reason;
                btn.classList.toggle('is-off', !usable);
                btn.disabled = !usable;
                btn.setAttribute('aria-disabled', usable ? 'false' : 'true');
                if (usable) readyCount += 1;
            });
            if (bioTab) {
                bioTab.classList.toggle('is-locked', !readyCount);
                if (!readyCount) {
                    bioTab.setAttribute('disabled', 'disabled');
                    bioTab.title = '本机暂无可用的生物识别方式（未注册或硬件不支持）';
                } else {
                    bioTab.removeAttribute('disabled');
                    bioTab.removeAttribute('title');
                }
            }
            if (bioHint) {
                bioHint.hidden = readyCount > 0;
                if (!readyCount) {
                    var anyEnrolled = modeButtons.some(function (b) {
                        return b.dataset.enrolled === '1';
                    });
                    if (!window.isSecureContext && anyEnrolled) {
                        setStatus(bioHint, '当前以 HTTP 访问，浏览器不允许调用摄像头 / 麦克风；改用 HTTPS 或本机 localhost 后即可用。');
                    } else if (!anyEnrolled) {
                        setStatus(bioHint, '尚未录入生物特征，可先在「生物特征」页注册后启用。');
                    } else if (anyEnrolled) {
                        setStatus(bioHint, '本机缺少所需硬件（摄像头 / 麦克风），可改用密码或签名登录。');
                    }
                }
            }
        }

        function showCapture(key) {
            Object.keys(captureBlocks).forEach(function (k) {
                captureBlocks[k].hidden = (k !== key);
            });
        }

        function selectMode(key) {
            var btn = modeButtons.filter(function (b) { return b.getAttribute('data-mode') === key; })[0];
            if (!btn || btn.disabled) return false;
            modeButtons.forEach(function (b) {
                b.classList.toggle('is-active', b === btn);
                b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
            });
            currentMode = key;
            showCapture(key);
            if (key !== 'face') window.dispatchEvent(new Event('bio:stop-camera'));
            applyLoginMode(key);
            return true;
        }

        modeButtons.forEach(function (btn) {
            btn.addEventListener('click', function () {
                selectMode(btn.getAttribute('data-mode'));
            });
        });

        if (loginTab) {
            Array.prototype.forEach.call(
                loginTab.querySelectorAll('button[data-bs-toggle="tab"]'),
                function (btn) {
                    btn.addEventListener('shown.bs.tab', function (ev) {
                        var pane = (ev.target.getAttribute('data-bs-target') || '').replace('#', '');
                        if (pane === 'bio-pane') {
                            if (currentMode) {
                                selectMode(currentMode);
                            } else {
                                var first = modeButtons.filter(function (b) { return !b.disabled; })[0];
                                if (first) selectMode(first.getAttribute('data-mode'));
                            }
                        } else {
                            applyLoginMode('password');
                            window.dispatchEvent(new Event('bio:stop-camera'));
                        }
                    });
                }
            );
        }

        if (modeButtons.length) {
            paintModes();
            probeHardware().then(function (hw) {
                hardware = hw;
                paintModes();
                // ?mode=face / voiceprint / signature 深链，落到对应子模态
                var wanted = new URLSearchParams(location.search).get('mode');
                if (wanted === 'voice') wanted = 'voiceprint';
                var target = wanted && modeButtons.filter(function (b) {
                    return b.getAttribute('data-mode') === wanted;
                })[0];
                if (target && !target.disabled && bioTab && window.bootstrap) {
                    window.bootstrap.Tab.getOrCreateInstance(bioTab).show();
                    selectMode(wanted);
                }
            });
        }
    });
