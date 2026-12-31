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
            ['faceBusy', 'voiceBusy', 'signatureBusy', 'voiceChallengeBusy'].forEach(function (id) {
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
            var vcFormR = document.getElementById('voiceChallengeForm');
            if (vcFormR) delete vcFormR.dataset.busy;
            ['vcGetChallengeBtn', 'vcMicToggleBtn'].forEach(function (bid) {
                var b = document.getElementById(bid);
                if (b) b.disabled = (bid === 'vcMicToggleBtn' && !(document.getElementById('vcChallengeId') && document.getElementById('vcChallengeId').value));
            });
            var vcSub = document.getElementById('vcSubmitBtn');
            if (vcSub) vcSub.disabled = !(document.getElementById('vcAudioData') && document.getElementById('vcAudioData').value);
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

        // ---------- 声纹数字口令登录（voice_challenge）：一次性口令 + PCM 编码 WAV ----------
        var vcGetBtn = document.getElementById('vcGetChallengeBtn');
        var vcMicBtn = document.getElementById('vcMicToggleBtn');
        var vcSubmitBtn = document.getElementById('vcSubmitBtn');
        var vcDigitsEl = document.getElementById('vcDigitsText');
        var vcStatusEl = document.getElementById('vcStatus');
        var vcForm = document.getElementById('voiceChallengeForm');
        var vcIdInput = document.getElementById('vcChallengeId');
        var vcAudioInput = document.getElementById('vcAudioData');
        var vcAudioPreview = document.getElementById('vcAudioPreview');
        var vcBusyEl = document.getElementById('voiceChallengeBusy');
        var vcRt = { token: 0, recording: false, stream: null, ctx: null, source: null, processor: null,
                     chunks: [], sampleRate: 44100, stopTimer: null, tickTimer: null, startedAt: 0, seconds: 0 };

        var vcMerge = function () {
            var total = vcRt.chunks.reduce(function (n, c) { return n + c.length; }, 0);
            var merged = new Float32Array(total);
            var offset = 0;
            vcRt.chunks.forEach(function (c) { merged.set(c, offset); offset += c.length; });
            return merged;
        };
        var vcWriteStr = function (view, offset, text) {
            for (var i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
        };
        var vcEncodeWav = function (samples, rate) {
            var buffer = new ArrayBuffer(44 + samples.length * 2);
            var view = new DataView(buffer);
            vcWriteStr(view, 0, 'RIFF');
            view.setUint32(4, 36 + samples.length * 2, true);
            vcWriteStr(view, 8, 'WAVE');
            vcWriteStr(view, 12, 'fmt ');
            view.setUint32(16, 16, true);
            view.setUint16(20, 1, true);
            view.setUint16(22, 1, true);
            view.setUint32(24, rate, true);
            view.setUint32(28, rate * 2, true);
            view.setUint16(32, 2, true);
            view.setUint16(34, 16, true);
            vcWriteStr(view, 36, 'data');
            view.setUint32(40, samples.length * 2, true);
            var offset = 44;
            for (var i = 0; i < samples.length; i++, offset += 2) {
                var s = Math.max(-1, Math.min(1, samples[i]));
                view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
            }
            return new Uint8Array(buffer);
        };
        var vcClearTimer = function () {
            if (vcRt.stopTimer) { clearTimeout(vcRt.stopTimer); vcRt.stopTimer = null; }
            if (vcRt.tickTimer) { clearInterval(vcRt.tickTimer); vcRt.tickTimer = null; }
        };
        var vcStopMic = function () {
            vcRt.recording = false;
            vcClearTimer();
            try { vcRt.processor && vcRt.processor.disconnect(); } catch (e) { /* ignore */ }
            try { vcRt.source && vcRt.source.disconnect(); } catch (e) { /* ignore */ }
            if (vcRt.stream) vcRt.stream.getTracks().forEach(function (t) { t.stop(); });
            if (vcRt.ctx) { try { vcRt.ctx.close(); } catch (e) { /* ignore */ } }
            vcRt.stream = null; vcRt.ctx = null; vcRt.source = null; vcRt.processor = null;
            if (vcMicBtn) {
                vcMicBtn.innerHTML = '<i class="fas fa-microphone me-1"></i>开始朗读录音';
                vcMicBtn.classList.remove('is-recording', 'btn-danger');
                vcMicBtn.classList.add('btn-outline-primary');
            }
        };
        var vcFinishRecording = function (autoStopped) {
            if (!vcRt.recording) return;
            var samples = vcMerge();
            var rate = vcRt.sampleRate || 44100;
            vcStopMic();
            if (samples.length < rate * 0.8) {
                setStatus(vcStatusEl, '录音太短（至少 1 秒），请靠近麦克风重新朗读', 'error');
                if (vcAudioInput) vcAudioInput.value = '';
                if (vcSubmitBtn) vcSubmitBtn.disabled = true;
                return;
            }
            var wav = vcEncodeWav(samples, rate);
            var binary = '';
            for (var k = 0; k < wav.length; k++) binary += String.fromCharCode(wav[k]);
            var dataUrl = 'data:audio/wav;base64,' + btoa(binary);
            if (vcAudioInput) vcAudioInput.value = dataUrl;
            if (vcAudioPreview) {
                vcAudioPreview.src = dataUrl;
                vcAudioPreview.hidden = false;
            }
            if (vcSubmitBtn) vcSubmitBtn.disabled = false;
            var secs = (samples.length / rate).toFixed(1);
            setStatus(vcStatusEl,
                (autoStopped ? '已到最长录音时长自动停止。' : '') + '录音完成（' + secs + ' 秒），点击「提交验证」',
                'ok');
        };
        // 切走子模态/切回密码页时停止麦克风流；未录完的段保留已录音频，迟到的开流结果直接丢弃
        window.addEventListener('bio:stop-camera', function () {
            vcRt.token += 1;
            if (vcRt.recording) vcFinishRecording(false); else vcStopMic();
        });
        window.addEventListener('pageshow', function () { vcStopMic(); });

        if (vcGetBtn) {
            vcGetBtn.addEventListener('click', function () {
                if (vcGetBtn.dataset.busy === '1') return;
                vcGetBtn.dataset.busy = '1';
                vcRt.token += 1;
                if (vcRt.recording) vcFinishRecording(false); else vcStopMic();
                vcGetBtn.disabled = true;
                setStatus(vcStatusEl, '正在获取随机数字口令…');
                fetch('/api/login/voice_challenge/start', {
                    method: 'POST', credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' }, body: '{}'
                }).then(function (r) {
                    return r.json().then(function (d) { return { code: r.status, data: d }; });
                }).then(function (res) {
                    var d = res.data || {};
                    if (res.code === 200 && d.ok && d.challenge_id) {
                        var digits = String(d.digits || d.text || '');
                        if (vcDigitsEl) vcDigitsEl.textContent = digits.split('').join(' ');
                        if (vcIdInput) vcIdInput.value = d.challenge_id;
                        if (vcAudioInput) vcAudioInput.value = '';
                        if (vcAudioPreview) { vcAudioPreview.hidden = true; vcAudioPreview.removeAttribute('src'); }
                        if (vcSubmitBtn) vcSubmitBtn.disabled = true;
                        if (vcMicBtn) vcMicBtn.disabled = false;
                        setStatus(vcStatusEl, '请朗读上方数字并点击「开始朗读录音」（口令 ' + (d.expires_in || 120) + ' 秒内有效）', 'ok');
                    } else {
                        if (vcDigitsEl) vcDigitsEl.textContent = '获取失败，请重试';
                        if (vcIdInput) vcIdInput.value = '';
                        if (vcMicBtn) vcMicBtn.disabled = true;
                        setStatus(vcStatusEl, d.message || '获取数字口令失败，请稍后重试', 'error');
                    }
                }).catch(function (err) {
                    setStatus(vcStatusEl, '网络错误，获取口令失败：' + ((err && err.message) || ''), 'error');
                }).then(function () {
                    delete vcGetBtn.dataset.busy;
                    vcGetBtn.disabled = false;
                });
            });
        }

        if (vcMicBtn) {
            vcMicBtn.addEventListener('click', function () {
                if (vcRt.recording) { vcFinishRecording(false); return; }
                if (!vcIdInput || !vcIdInput.value) {
                    setStatus(vcStatusEl, '请先点击「获取数字口令」再朗读', 'error');
                    return;
                }
                if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                    setStatus(vcStatusEl, '当前浏览器不支持麦克风录音，或需使用 HTTPS 安全连接访问', 'error');
                    return;
                }
                if (vcGetBtn) vcGetBtn.disabled = true;
                vcMicBtn.disabled = true;
                setStatus(vcStatusEl, '正在请求麦克风权限…');
                var reqToken = vcRt.token + 1;
                vcRt.token = reqToken;
                navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
                    if (reqToken !== vcRt.token) {
                        stream.getTracks().forEach(function (t) { t.stop(); });
                        return;
                    }
                    var AC = window.AudioContext || window.webkitAudioContext;
                    if (!AC) {
                        stream.getTracks().forEach(function (t) { t.stop(); });
                        setStatus(vcStatusEl, '浏览器不支持音频采集（AudioContext）', 'error');
                        return;
                    }
                    vcRt.stream = stream;
                    vcRt.ctx = new AC();
                    vcRt.sampleRate = vcRt.ctx.sampleRate || 44100;
                    vcRt.source = vcRt.ctx.createMediaStreamSource(stream);
                    vcRt.processor = vcRt.ctx.createScriptProcessor(4096, 1, 1);
                    vcRt.chunks = [];
                    vcRt.recording = true;
                    vcRt.startedAt = Date.now();
                    vcRt.seconds = 0;
                    var proc = vcRt.processor;
                    proc.onaudioprocess = function (e) {
                        if (vcRt.recording) vcRt.chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
                    };
                    vcRt.source.connect(proc);
                    proc.connect(vcRt.ctx.destination);
                    vcMicBtn.disabled = false;
                    if (vcGetBtn) vcGetBtn.disabled = false;
                    vcMicBtn.innerHTML = '<i class="fas fa-stop me-1"></i>停止录音';
                    vcMicBtn.classList.remove('btn-outline-primary');
                    vcMicBtn.classList.add('btn-danger', 'is-recording');
                    setStatus(vcStatusEl, '正在录音，请清晰朗读屏幕数字（最长 8 秒）…', 'ok');
                    vcRt.tickTimer = setInterval(function () {
                        if (!vcRt.recording) return;
                        vcRt.seconds = Math.floor((Date.now() - vcRt.startedAt) / 1000);
                        setStatus(vcStatusEl, '正在录音 ' + vcRt.seconds + 's，请朗读数字（最长 8 秒）…', 'ok');
                    }, 1000);
                    vcRt.stopTimer = setTimeout(function () { vcFinishRecording(true); }, 8000);
                    stream.getTracks().forEach(function (track) {
                        track.addEventListener('ended', function () {
                            if (vcRt.stream === stream && vcRt.recording) vcFinishRecording(true);
                        });
                    });
                }).catch(function (err) {
                    if (reqToken !== vcRt.token) return;
                    vcStopMic();
                    if (vcGetBtn) vcGetBtn.disabled = false;
                    setStatus(vcStatusEl, '无法访问麦克风：' + ((err && err.name === 'NotAllowedError') ? '权限被拒绝，请在浏览器地址栏允许麦克风权限' : ((err && err.message) || '设备不可用')), 'error');
                });
            });
        }

        if (vcSubmitBtn && vcForm) {
            vcSubmitBtn.addEventListener('click', function () {
                if (vcForm.dataset.busy === '1') return;
                if (vcRt.recording) vcFinishRecording(false);
                if (!vcIdInput || !vcIdInput.value) {
                    setStatus(vcStatusEl, '请先点击「获取数字口令」', 'error');
                    return;
                }
                if (!vcAudioInput || !vcAudioInput.value) {
                    setStatus(vcStatusEl, '请先完成朗读录音再提交', 'error');
                    return;
                }
                // 口令为一次性：提交后立即视为已消费，成功后跳转；失败返回登录页需重新获取口令
                vcForm.dataset.busy = '1';
                vcSubmitBtn.disabled = true;
                if (vcGetBtn) vcGetBtn.disabled = true;
                if (vcMicBtn) vcMicBtn.disabled = true;
                showBusy(vcBusyEl, '正在核验声纹口令', '正在比对声纹特征与朗读数字内容，请稍候',
                         '仍在核验，请不要重复提交或关闭页面');
                vcForm.submit();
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
                allowed_channel: 'auto',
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
            signature: {
                icon: 'fa-signature',
                eyebrow: '签名核验',
                title: '签下名字<br><em>笔迹即凭证</em>',
                sub: '签名会比对字形、笔序与书写节奏；鼠标、触摸屏、触控板或触控笔均可直接手写。',
                steps: ['框内手写签名', '保持笔顺节奏', '提交比对']
            },
            voice_challenge: {
                icon: 'fa-microphone',
                eyebrow: '声纹数字口令',
                title: '朗读数字<br><em>声纹与口令双核验</em>',
                sub: '获取一次性随机数字口令并大声朗读，同时核验声纹特征与数字内容，防止录音重放。',
                steps: ['获取随机口令', '朗读数字录音', '提交口令核验']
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
        var hardware = { face: null, signature: null, voice_challenge: null };
        var readyCount = 0;

        function probeHardware() {
            var found = {
                face: false,
                signature: true,
                voice_challenge: false
            };
            if (!navigator.mediaDevices) return Promise.resolve(found);
            if (!navigator.mediaDevices.enumerateDevices) {
                found.face = !!navigator.mediaDevices.getUserMedia;
                found.voice_challenge = !!navigator.mediaDevices.getUserMedia;
                return Promise.resolve(found);
            }
            return navigator.mediaDevices.enumerateDevices().then(function (devices) {
                found.face = !!navigator.mediaDevices.getUserMedia && devices.some(function (d) {
                    return d.kind === 'videoinput';
                });
                found.voice_challenge = !!navigator.mediaDevices.getUserMedia && devices.some(function (d) {
                    return d.kind === 'audioinput';
                });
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
                    bioTab.title = '本机暂无可用的生物识别方式（未注册、未启用或本机硬件不支持）';
                } else {
                    bioTab.removeAttribute('disabled');
                    bioTab.removeAttribute('title');
                }
            }
            if (bioHint) {
                bioHint.hidden = readyCount > 0;
                if (!readyCount) {
                    var enrolledBtns = modeButtons.filter(function (b) {
                        return b.dataset.enrolled === '1';
                    });
                    var allowedEnrolled = enrolledBtns.filter(function (b) {
                        return b.dataset.allowed === '1';
                    });
                    var missingHardware = allowedEnrolled.filter(function (b) {
                        var key = b.getAttribute('data-mode');
                        return key !== 'signature' && hardware[key] === false;
                    });
                    var checking = allowedEnrolled.filter(function (b) {
                        var key = b.getAttribute('data-mode');
                        return key !== 'signature' && hardware[key] === null;
                    });
                    if (allowedEnrolled.length && !window.isSecureContext) {
                        setStatus(bioHint, '当前以 HTTP 访问，浏览器不允许调用摄像头或麦克风；请改用 HTTPS 或本机 localhost 访问。');
                    } else if (checking.length) {
                        setStatus(bioHint, '正在检测本机摄像头或麦克风…');
                    } else if (allowedEnrolled.length && missingHardware.length === allowedEnrolled.length) {
                        var needCam = missingHardware.some(function (b) {
                            return b.getAttribute('data-mode') === 'face';
                        });
                        var needMic = missingHardware.some(function (b) {
                            return b.getAttribute('data-mode') === 'voice_challenge';
                        });
                        var what = [];
                        if (needCam) what.push('摄像头');
                        if (needMic) what.push('麦克风');
                        setStatus(bioHint, '未检测到可用的' + what.join('和') +
                            '（如已连接请检查浏览器的摄像头/麦克风权限），可改用密码或签名登录。');
                    } else if (enrolledBtns.length) {
                        setStatus(bioHint, '已录入的生物特征尚未启用后台登录，请用密码登录后在「特征管理 → 详情 → 管理员角色与后台登录钥匙」勾选并保存。');
                    } else {
                        setStatus(bioHint, '尚未录入可登录的生物特征（人脸/声纹口令/签名），请先用密码登录并在「特征管理」录入。');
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
                // ?mode=face / signature 深链，落到对应子模态
                var wanted = new URLSearchParams(location.search).get('mode');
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
