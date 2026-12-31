"""端侧终端多因子认证 UI 组件。

包含：
- ``FeatureEnrollPanel``：管理台内部弹层面板，录入非人脸特征（手写签名、声纹 WAV/麦克风、可用图像类模组）；
  统一走 ``enroll_with_capture`` 原子写入，失败回滚，不残留半份模板。
- ``PolicyConfigPanel``：管理台内部弹层面板，为某个人配置认证因子组合（单因子/多因子、all/any）；
  可选因子按边缘本机硬件可用性与已录入模板动态过滤。
- ``MfaSessionDialog``：主屏识别通过后（或点「其他方式核验」选人后）弹出的分步多因子会话；
  已通过的因子锁存（重试其它因子时无需重刷人脸），声纹口令每次提交后自动换发新口令防重放。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
                              QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QRadioButton,
                              QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout, QWidget)

from ui_kit import THEME_MANAGER
from ui_kit.widgets import SignaturePad

from biometrics.enroll_tx import enroll_with_capture
from biometrics.fingerprint_slots import DEFAULT_FINGER_SLOT, finger_slot_label
from .finger_hand_picker import FingerHandPicker
from biometrics import nfc as nfc_mod
from biometrics import nfc_reader
from biometrics import nfc_crypto
from biometrics.mfa import (FACTOR_MAP, PolicyStore, evaluate_factors, factor_catalog,
                            describe_expr, eval_expr, expr_rule, flatten_factors,
                            is_flat_expr, options_hint, policy_expr, remaining_options,
                            voice_settings, write_config_values)
from biometrics.signature_workflow import signature_calibration_settings
from biometrics.types import BioSample
from biometrics.voice_challenge import generate_challenge

_SERVICE_CACHE: Dict[str, Any] = {}
_SERVICE_LOCK = threading.Lock()
_MIC_CACHE: Dict[str, Any] = {'ts': 0.0, 'value': None}


def get_bio_service(store: Any, config: Any) -> Any:
    """按模板库路径缓存 ``BiometricService``，避免每次开弹窗重复加载 InsightFace/PAD 模型。"""
    key = str(getattr(store, 'db_path', 'default'))
    with _SERVICE_LOCK:
        svc = _SERVICE_CACHE.get(key)
        if svc is None:
            from biometrics.service import BiometricService
            svc = BiometricService(store=store, config_manager=config)
            _SERVICE_CACHE[key] = svc
        return svc


def cached_mic_probe(ttl: float = 20.0) -> Dict[str, Any]:
    now = time.monotonic()
    if _MIC_CACHE['value'] is not None and now - _MIC_CACHE['ts'] < ttl:
        return _MIC_CACHE['value']
    try:
        from biometrics.hardware import probe_microphone
        val = probe_microphone() or {'ok': False, 'detail': '未知'}
    except Exception as exc:
        val = {'ok': False, 'detail': f'探测失败: {exc}'}
    _MIC_CACHE['ts'] = now
    _MIC_CACHE['value'] = val
    return val


def signature_sample_from_pad(pad: SignaturePad) -> tuple:
    """从 Qt SignaturePad 提取 (BioSample, PNG bytes)。"""
    strokes = pad.dynamic_strokes()
    img = pad.image()
    sample = BioSample.strokes(
        strokes, image=img, input_type=pad.input_type or 'mouse',
        t_unit='s', canvas_w=SignaturePad.LOGICAL_W, canvas_h=SignaturePad.LOGICAL_H,
    )
    png_bytes = b''
    if img is not None:
        ok, buf = cv2.imencode('.png', img)
        if ok:
            png_bytes = bytes(buf.tobytes())
    return sample, png_bytes


def _button(text: str, kind: str = '') -> QPushButton:
    b = QPushButton(text)
    b.setMinimumHeight(34)
    if kind:
        b.setProperty('class', kind)
    b.setCursor(Qt.PointingHandCursor)
    return b


class VoiceCapturePanel(QWidget):
    """边缘端麦克风现场实采面板（后台线程录音，不卡 UI）。

    铁律：边缘端只支持麦克风硬件现场实采，不支持导入任何音频文件；无麦克风时禁录并明确提示。
    """

    _recordFinished = Signal(object)

    def __init__(self, parent: Optional[QWidget] = None, default_seconds: int = 5) -> None:
        super().__init__(parent)
        self.wav_bytes: Optional[bytes] = None
        self._recording = False
        self._closed = False
        self._record_seconds = int(default_seconds)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        row = QHBoxLayout()
        self.rec_btn = _button(f'麦克风现场录音（{self._record_seconds}秒）')
        self.sec_spin = QSpinBox()
        self.sec_spin.setRange(3, 10)
        self.sec_spin.setValue(self._record_seconds)
        self.sec_spin.setSuffix(' 秒')
        self.sec_spin.setToolTip('建议 4~6 秒，包含完整朗读的一组数字')
        self.rec_btn.clicked.connect(self._start_record)
        self.sec_spin.valueChanged.connect(self._on_sec_changed)
        row.addWidget(self.rec_btn)
        row.addWidget(self.sec_spin)
        row.addStretch(1)
        lay.addLayout(row)

        self.status_label = QLabel('')
        self.status_label.setWordWrap(True)
        lay.addWidget(self.status_label)
        self._recordFinished.connect(self._on_record_done)
        self.refresh_mic_state()

    def _on_sec_changed(self, v: int) -> None:
        self._record_seconds = int(v)
        self.rec_btn.setText(f'麦克风现场录音（{v}秒）')

    def refresh_mic_state(self, force: bool = False) -> None:
        mic = cached_mic_probe(ttl=0.0 if force else 5.0)
        ok = bool(mic.get('ok'))
        self.rec_btn.setEnabled(bool(ok and not self._recording))
        if ok:
            self.rec_btn.setToolTip(f"麦克风可用：{mic.get('device', '')}（现场实采）")
            if force and self.wav_bytes is None:
                self._set_status(f"已检测到麦克风：{mic.get('device', '默认设备')}，可点击上方按钮现场录音。", 'ok')
        else:
            detail = str(mic.get('detail') or '未检测到麦克风采集设备')
            self.rec_btn.setToolTip(f'本机无可用麦克风（{detail}）。边缘端仅支持麦克风实采，不支持导入音频文件。')
            if self.wav_bytes is None:
                self._set_status(
                    f'未检测到麦克风硬件（{detail}）。边缘端仅支持麦克风现场实采、不支持导入音频文件；'
                    '请接好麦克风后点击「重新检测」，或前往 Web 云端录入声纹。', 'warn')

    def _set_status(self, text: str, tone: str = 'text') -> None:
        theme = THEME_MANAGER.current
        color = {'ok': theme.accent, 'warn': '#e6b450', 'error': '#ff6b6b', 'text': theme.text_muted}.get(tone, theme.text)
        self.status_label.setStyleSheet(f'color:{color}; font-size:12px;')
        self.status_label.setText(text)

    def _accept_mic_wav(self, wav: bytes, label: str = '麦克风录音') -> bool:
        try:
            from biometrics.engines.audio_utils import read_wav
            audio, sr = read_wav(wav)
            dur = len(audio) / float(sr or 16000)
            if dur < 0.6:
                self.wav_bytes = None
                self._set_status(f'音频太短（{dur:.1f} 秒），请至少录 1 秒以上的清晰语音。', 'error')
                return False
            self.wav_bytes = wav
            self._set_status(f'✔ 已完成麦克风实采（{label}，时长 {dur:.1f} 秒，{sr} Hz），可重录或提交。', 'ok')
            return True
        except Exception as exc:
            self.wav_bytes = None
            self._set_status(f'实采音频解析失败：{exc}', 'error')
            return False

    def _start_record(self) -> None:
        if self._recording:
            return
        mic = cached_mic_probe(ttl=0.0)
        if not mic.get('ok'):
            self.wav_bytes = None
            self.rec_btn.setEnabled(False)
            self._set_status(
                f"本机当前无可用麦克风：{mic.get('detail', '未检测到录音设备')}。"
                '边缘端不支持导入音频文件，请接好麦克风硬件后再录音。', 'error')
            return
        self._recording = True
        self.rec_btn.setEnabled(False)
        secs = self._record_seconds
        self._set_status(f'正在通过麦克风现场录音（{secs} 秒），请清晰朗读…', 'warn')
        seconds = secs

        def worker() -> None:
            data = None
            err = ''
            try:
                from biometrics.hardware import record_microphone
                data = record_microphone(seconds=float(seconds), samplerate=16000)
                if not data:
                    err = '录音返回为空（请确认麦克风未被占用且音量正常）'
            except Exception as exc:
                err = str(exc)
            if not self._closed:
                try:
                    self._recordFinished.emit(data if data else {'error': err or '录音失败'})
                except RuntimeError:
                    pass

        threading.Thread(target=worker, daemon=True, name='voice-record').start()

    def _on_record_done(self, payload: Any) -> None:
        self._recording = False
        self.rec_btn.setEnabled(bool(cached_mic_probe(ttl=1.0).get('ok')))
        if isinstance(payload, dict) and payload.get('error'):
            self._set_status(f"录音失败：{payload['error']}", 'error')
            return
        if not payload:
            self._set_status('未录到声音，请检查麦克风。', 'error')
            return
        self._accept_mic_wav(bytes(payload), label='麦克风实采')

    def cleanup(self) -> None:
        self._closed = True


class FingerprintCapturePanel(QWidget):
    """边缘端 ZKTeco Live 20R 指纹现场实采面板（子进程采集，不卡 UI）。

    铁律：边缘端只支持采集器硬件现场实采，不支持导入指纹图像文件；采集到的 300×400 灰度图
    交给 ``FingerprintEngine``（方向场增强 + 细节点）提模板，原始图像随采集事务加密入库。
    """

    _captureFinished = Signal(object)

    def __init__(self, parent: Optional[QWidget] = None, timeout: float = 15.0) -> None:
        super().__init__(parent)
        self.image: Optional[np.ndarray] = None
        self.raw_bytes: bytes = b''
        self.sdk_template_b64: str = ''
        self._timeout = float(timeout)
        self._capturing = False
        self._closed = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        row = QHBoxLayout()
        self.cap_btn = _button('按压采集指纹（Live 20R）')
        self.sec_spin = QSpinBox()
        self.sec_spin.setRange(5, 30)
        self.sec_spin.setValue(int(timeout))
        self.sec_spin.setSuffix(' 秒')
        self.sec_spin.setToolTip('等待手指按压的超时时间')
        self.cap_btn.clicked.connect(self._start_capture)
        self.sec_spin.valueChanged.connect(self._on_timeout_changed)
        row.addWidget(self.cap_btn)
        row.addWidget(self.sec_spin)
        row.addStretch(1)
        lay.addLayout(row)

        self.preview_label = QLabel('未采集')
        self.preview_label.setFixedSize(120, 160)
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setStyleSheet(
            'border: 1px dashed rgba(128,140,170,0.45); border-radius: 6px; color:#8f9bb3; font-size:11px;')
        lay.addWidget(self.preview_label)

        self.status_label = QLabel('')
        self.status_label.setWordWrap(True)
        lay.addWidget(self.status_label)
        self._captureFinished.connect(self._on_capture_done)
        self.refresh_state()

    def _on_timeout_changed(self, v: int) -> None:
        self._timeout = float(v)

    def _set_status(self, text: str, tone: str = 'text') -> None:
        theme = THEME_MANAGER.current
        color = {'ok': theme.accent, 'warn': '#e6b450', 'error': '#ff6b6b', 'text': theme.text_muted}.get(tone, theme.text)
        self.status_label.setStyleSheet(f'color:{color}; font-size:12px;')
        self.status_label.setText(text)

    def refresh_state(self, force: bool = False) -> None:
        try:
            from biometrics.hardware import fingerprint_live_status
            ok, reason = fingerprint_live_status(None, force=force)
        except Exception as exc:  # noqa: BLE001
            ok, reason = False, str(exc)
        self.cap_btn.setEnabled(bool(ok and not self._capturing))
        if ok:
            self.cap_btn.setToolTip(f'指纹采集器可用：{reason}（现场实采）')
            if self.image is None and not self._capturing:
                self._set_status(f'已检测到指纹采集器（{reason}），点击上方按钮后把手指按在采集器上。', 'ok')
        elif self.image is None and not self._capturing:
            self._set_status(f'指纹采集器不可用：{reason}', 'warn')

    def _start_capture(self) -> None:
        if self._capturing or self._closed:
            return
        try:
            from biometrics.hardware import fingerprint_live_status
            ok, reason = fingerprint_live_status(None, force=True)
        except Exception as exc:  # noqa: BLE001
            ok, reason = False, str(exc)
        if not ok:
            self.cap_btn.setEnabled(False)
            self._set_status(f'指纹采集器不可用：{reason}', 'error')
            return
        self._capturing = True
        self.cap_btn.setEnabled(False)
        secs = int(round(self._timeout))
        self._set_status(f'请把手指按在指纹采集器上（等待最多 {secs} 秒）…', 'warn')

        def worker() -> None:
            res: Any
            try:
                from biometrics.fingerprint_capture import capture_fingerprint
                res = capture_fingerprint(timeout=float(secs))
            except Exception as exc:  # noqa: BLE001
                res = {'ok': False, 'error': str(exc)}
            if not self._closed:
                try:
                    self._captureFinished.emit(res)
                except RuntimeError:
                    pass

        threading.Thread(target=worker, daemon=True, name='fp-capture').start()

    def _on_capture_done(self, res: Any) -> None:
        self._capturing = False
        self.cap_btn.setEnabled(True)
        if not isinstance(res, dict) or not res.get('ok'):
            err = res.get('error') if isinstance(res, dict) else '采集失败'
            self.image = None
            self.raw_bytes = b''
            self.sdk_template_b64 = ''
            self._set_status(f'采集失败：{err or "未知原因"}', 'error')
            return
        img = res.get('image')
        if img is None or getattr(img, 'size', 0) == 0:
            self.image = None
            self.raw_bytes = b''
            self.sdk_template_b64 = ''
            self._set_status('采集失败：未取到有效指纹图像', 'error')
            return
        img = np.ascontiguousarray(np.asarray(img, dtype=np.uint8))
        self.image = img
        self.sdk_template_b64 = str(res.get('template_b64') or '')
        try:
            ok_png, buf = cv2.imencode('.png', img)
            self.raw_bytes = bytes(buf.tobytes()) if ok_png else b''
        except Exception:
            self.raw_bytes = b''
        h, w = img.shape[:2]
        try:
            qimg = QImage(img.data, w, h, int(img.strides[0]), QImage.Format_Grayscale8).copy()
            self.preview_label.setPixmap(QPixmap.fromImage(qimg).scaled(
                112, 152, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        except Exception:
            pass
        self._set_status(
            f'✔ 已采集指纹（{w}×{h} 灰度，SDK 质量 {res.get("quality", 0)}/100），可重新采集或提交。', 'ok')

    def clear(self) -> None:
        self.image = None
        self.raw_bytes = b''
        try:
            self.preview_label.clear()
            self.preview_label.setText('未采集')
        except Exception:
            pass
        self.refresh_state()

    def cleanup(self) -> None:
        self._closed = True


class _NfcLineEdit(QLineEdit):
    """点击/聚焦时全选已有内容，防止免驱键盘读卡器把新卡号拼接在旧卡号后面。

    同时记录可打印字符按键的单调时间戳，用于现场核验区分「键盘 HID 读卡器高速突发输入」
    与「人工逐字敲入/粘贴伪造卡号」。
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._key_times: List[float] = []

    def keyPressEvent(self, event) -> None:  # type: ignore[override]
        from PySide6.QtGui import QKeySequence
        now = time.monotonic()
        txt = event.text() or ''
        is_return = event.key() in (Qt.Key_Return, Qt.Key_Enter)
        is_paste = bool(event.matches(QKeySequence.StandardKey.Paste)) or bool(
            event.modifiers() & (Qt.ControlModifier | Qt.AltModifier))
        if is_return and not is_paste:
            # 读卡器在突发输出卡号后立即发送回车：保留已有按键时间戳用于确认判定
            pass
        elif is_paste or not (len(txt) == 1 and txt.isprintable()):
            self._key_times = []
        else:
            if self._key_times and (now - self._key_times[-1] > 1.0):
                self._key_times = []
            self._key_times.append(now)
        super().keyPressEvent(event)

    def focusInEvent(self, event) -> None:  # type: ignore[override]
        super().focusInEvent(event)
        QTimer.singleShot(0, self.selectAll)


class NfcCaptureWidget(QWidget):
    """可复用 NFC 刷卡组件：支持免驱 USB 键盘读卡器（输入框自动回车）与 PC/SC / 串口读卡器自动感应。

    - ``mode='enroll'``：读到的卡号暂存于 ``uid_hex``，由外层录入面板统一原子提交；
    - ``mode='verify'``：仅接受实体读卡器（HID 高速刷卡回车 / 感应读卡成功）并立即发出 ``cardConfirmed`` 信号，拒绝手输。
    输入框禁用中文输入法（``WA_InputMethodEnabled=False``），避免中文拼音 IME 吞掉键盘读卡器的 A~F 字符。
    """

    cardConfirmed = Signal(str)
    sectorSecretReady = Signal(str, object)  # (uid, card_secret_bytes)：仅进程内 Qt 信号传递，绝不落盘/打印
    _readFinished = Signal(object)
    _sectorReadFinished = Signal(object)

    def __init__(self, parent: Optional[QWidget] = None, mode: str = 'enroll',
                 show_label: bool = True, config_manager: Any = None) -> None:
        super().__init__(parent)
        self.mode = mode
        self.uid_hex = ''
        self.last_card_kind = 'iso14443'
        self._reading = False
        self._closed = False
        self.config_manager = config_manager

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        r1 = QHBoxLayout()
        self.read_btn = _button('读卡器感应读卡（最长 8 秒）')
        self.read_btn.setToolTip('使用接在本机上的 USB PC/SC 读卡器或配置的 PN532 串口自动读卡（后台读取，不卡界面）')
        self.read_btn.clicked.connect(self._start_hw_read)
        r1.addWidget(self.read_btn)
        self.sector_read_btn: Optional[QPushButton] = None
        if mode == 'verify':
            self.sector_read_btn = _button('加密卡感应核验（读卡内密钥块）', 'primary')
            self.sector_read_btn.setToolTip(
                '用本机 PC/SC（如 ACR122U）或 PN532 读卡器现场做扇区密钥认证，读取卡内随机密钥进行比对（防复制/防降级）。'
                '免驱 USB 键盘读卡器无法做扇区认证')
            self.sector_read_btn.clicked.connect(self._start_sector_read)
            r1.addWidget(self.sector_read_btn)
        r1.addStretch(1)
        lay.addLayout(r1)

        r2 = QHBoxLayout()
        self.uid_edit = _NfcLineEdit(self)
        self.uid_edit.setMinimumHeight(38)
        self.uid_edit.setMaxLength(64)
        self.uid_edit.setPlaceholderText(self._default_placeholder())
        self.uid_edit.setStyleSheet('font-family: Consolas, monospace; font-size: 13px;')
        # 禁用中文输入法候选框，确保键盘模拟读卡器直接输入 A~F 十六进制字符
        self.uid_edit.setAttribute(Qt.WA_InputMethodEnabled, False)
        self.uid_edit.returnPressed.connect(self.confirm_from_input)
        self.confirm_btn = _button('确认卡号')
        self.confirm_btn.clicked.connect(self.confirm_from_input)
        self.clear_card_btn = _button('清除')
        self.clear_card_btn.clicked.connect(self.clear_card)
        r2.addWidget(self.uid_edit, 1)
        r2.addWidget(self.confirm_btn)
        r2.addWidget(self.clear_card_btn)
        lay.addLayout(r2)

        self.label_edit: Optional[QLineEdit] = None
        if mode == 'enroll' and show_label:
            self.label_edit = QLineEdit(self)
            self.label_edit.setMinimumHeight(32)
            self.label_edit.setMaxLength(40)
            self.label_edit.setPlaceholderText('卡片备注（可选），如：蓝色门禁卡 / 工牌卡贴；留空自动按尾号命名')
            lay.addWidget(self.label_edit)

        self.status_label = QLabel(self._default_hint())
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f'color:{THEME_MANAGER.current.text_muted}; font-size:12px;')
        lay.addWidget(self.status_label)
        if mode == 'verify':
            # 现场核验不开放手动输入确认按钮，杜绝“知道卡号手输即过”
            self.confirm_btn.setEnabled(False)
            self.confirm_btn.setVisible(False)
            self.confirm_btn.setToolTip('现场核验须通过实体刷卡完成，不支持手动输入确认')
        self._readFinished.connect(self._on_read_done)
        self._sectorReadFinished.connect(self._on_sector_read_done)

    def _default_placeholder(self) -> str:
        if self.mode == 'verify':
            return '现场核验请直接刷卡（USB 键盘读卡器刷入或点上方感应按钮），不支持手动输入卡号'
        return '点此框后刷免驱键盘读卡器（自动输入并回车），或手动输入十六进制卡号'

    def _default_hint(self) -> str:
        if self.mode == 'verify':
            return ('普通卡：将实体卡贴近键盘读卡器或本机 PC/SC 读卡器。\n'
                    '加密卡（扇区密钥绑定）：请点上方「加密卡感应核验」，用本机 PC/SC 或 PN532 读卡器读取卡内密钥（纯刷UID不能过）。')
        return '支持两类读卡器：① 免驱 USB 键盘读卡器（光标放上方输入框直接刷）；② 本机 PC/SC 或串口读卡器（点上方按钮）。'

    def _is_reader_burst(self, raw: str) -> bool:
        hex_chars = [ch for ch in str(raw or '') if ch.upper() in '0123456789ABCDEF']
        n = len(hex_chars)
        ts = list(getattr(self.uid_edit, '_key_times', []) or [])
        if n < 4 or len(ts) < n:
            return False
        recent = ts[-n:]
        span = recent[-1] - recent[0]
        diffs = sorted(max(0.0, b - a) for a, b in zip(recent, recent[1:]))
        med = diffs[len(diffs) // 2] if diffs else 999.0
        # HID 键盘读卡器通常 <2ms/字符；此处放宽到间隔中位数 <=25ms、首尾跨度 <=0.35s，远快于人手击键
        return span <= 0.35 and med <= 0.025

    def _set_status(self, text: str, tone: str = 'text') -> None:
        theme = THEME_MANAGER.current
        color = {'ok': theme.accent, 'warn': '#e6b450', 'error': '#ff6b6b', 'text': theme.text_muted}.get(tone, theme.text)
        self.status_label.setStyleSheet(f'color:{color}; font-size:12px;')
        self.status_label.setText(text)

    def _accept_uid(self, uid: str, source: str, card_kind: str = '') -> None:
        self.uid_hex = uid
        self.uid_edit._key_times = []
        if card_kind:
            self.last_card_kind = card_kind
        masked = nfc_reader.mask_uid(uid)
        self.uid_edit.clear()
        self.uid_edit.setPlaceholderText(f'已读取 {masked}（再刷下一张卡会直接替换）')
        self._set_status(f'✔ 已获取 NFC 卡：{masked}（{len(uid) // 2} 字节 UID · {source}），卡号未明文展示。', 'ok')

    def clear_card(self) -> None:
        self.uid_hex = ''
        self.uid_edit._key_times = []
        self.uid_edit.clear()
        self.uid_edit.setPlaceholderText(self._default_placeholder())
        self._set_status('已清除当前卡号，请重新刷卡。', 'text')

    def confirm_from_input(self) -> str:
        raw = self.uid_edit.text().strip()
        if self.mode == 'verify' and not self._is_reader_burst(raw):
            self.uid_hex = ''
            self.uid_edit._key_times = []
            self.uid_edit.clear()
            self.uid_edit.setPlaceholderText(self._default_placeholder())
            self._set_status('现场核验请直接刷卡，不支持手动输入或粘贴卡号。请使用实体读卡器刷卡后再试。', 'error')
            return ''
        try:
            uid = nfc_mod.normalize_uid(raw)
        except Exception as exc:
            self.uid_edit._key_times = []
            self._set_status(str(exc), 'error')
            return ''
        self._accept_uid(uid, '键盘读卡器刷卡' if self.mode == 'verify' else '输入框录入')
        self.cardConfirmed.emit(uid)
        return uid

    def _start_hw_read(self) -> None:
        if self._reading or self._closed:
            return
        self._reading = True
        self.read_btn.setEnabled(False)
        self._set_status('正在等待卡片贴近本机读卡器（最长 8 秒）…', 'warn')
        cm = self.config_manager

        def worker() -> None:
            try:
                res = nfc_reader.read_card_once(timeout_sec=8.0, config_manager=cm)
            except Exception as exc:
                res = {'ok': False, 'error': f'读卡异常：{exc}'}
            if not self._closed:
                try:
                    self._readFinished.emit(res)
                except RuntimeError:
                    pass

        threading.Thread(target=worker, daemon=True, name='nfc-hw-read').start()

    def _on_read_done(self, res: Any) -> None:
        if self._closed:
            return
        self._reading = False
        self.read_btn.setEnabled(True)
        r = res if isinstance(res, dict) else {}
        if r.get('ok') and r.get('uid'):
            try:
                uid = nfc_mod.normalize_uid(r['uid'])
            except Exception as exc:
                self._set_status(str(exc), 'error')
                return
            self._accept_uid(uid, f"读卡器感应（{r.get('backend', 'auto')}）", str(r.get('card_kind') or ''))
            self.cardConfirmed.emit(uid)
        else:
            self._set_status(str(r.get('error') or '未感应到卡片，请重试'), 'warn')

    def _start_sector_read(self) -> None:
        if self._reading or self._closed:
            return
        self._reading = True
        self.read_btn.setEnabled(False)
        if self.sector_read_btn is not None:
            self.sector_read_btn.setEnabled(False)
        self._set_status('正在做扇区密钥认证并读取卡内随机密钥（最长 8 秒，密钥不离开本机）…', 'warn')
        cm = self.config_manager

        def worker() -> None:
            try:
                res = nfc_crypto.read_live_card_secret(cm, timeout_sec=8.0)
            except Exception as exc:
                res = {'ok': False, 'error': f'加密卡读取异常：{exc}'}
            try:
                self._sectorReadFinished.emit(res)
            except RuntimeError:
                if isinstance(res, dict):
                    res.pop('card_secret', None)

        threading.Thread(target=worker, daemon=True, name='nfc-sector-read').start()

    def _on_sector_read_done(self, res: Any) -> None:
        r = res if isinstance(res, dict) else {}
        secret = r.pop('card_secret', None)  # 从字典剥离，不留在字典或日志里
        if self._closed:
            secret = None
            return
        self._reading = False
        self.read_btn.setEnabled(True)
        if self.sector_read_btn is not None:
            self.sector_read_btn.setEnabled(True)
        try:
            if r.get('ok') and r.get('uid') and secret:
                uid = nfc_mod.normalize_uid(str(r['uid']))
                self._set_status(f'✔ 已读取加密卡 {nfc_reader.mask_uid(uid)} 的卡内密钥块，正在进行比对…', 'ok')
                self.sectorSecretReady.emit(uid, secret)
            else:
                self._set_status(str(r.get('error') or '加密卡读取失败，请确认读卡器类型与扇区密钥配置'), 'warn')
        finally:
            secret = None

    def cleanup(self) -> None:
        self._closed = True


class SignatureCaptureWidget(QWidget):
    """签名板 + 常用操作 + 可多次收录列表（录入场景用 ``samples``；核验场景直接用 ``read_current()``）。"""

    def __init__(self, parent: Optional[QWidget] = None, multi_collect: bool = True) -> None:
        super().__init__(parent)
        self.multi_collect = multi_collect
        self.samples: List[BioSample] = []
        self.raw_pngs: List[bytes] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.pad = SignaturePad(self)
        self.pad.setMinimumHeight(170)
        lay.addWidget(self.pad)
        row = QHBoxLayout()
        b_clear = _button('清空画板')
        b_undo = _button('撤销一笔')
        b_clear.clicked.connect(self.pad.clear)
        b_undo.clicked.connect(self.pad.undo)
        row.addWidget(b_clear)
        row.addWidget(b_undo)
        if multi_collect:
            b_add = _button('收录本次签名（再签下一段）', 'primary')
            b_add.clicked.connect(self.collect_current)
            row.addWidget(b_add)
        row.addStretch(1)
        lay.addLayout(row)
        self.hint_label = QLabel('支持鼠标、触摸屏、手写笔；请本人按平时习惯书写。')
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet(f'color:{THEME_MANAGER.current.text_muted}; font-size:12px;')
        lay.addWidget(self.hint_label)

    def collect_current(self) -> bool:
        if not self.pad.has_ink or self.pad.point_count < 8:
            self.hint_label.setText('签名笔迹过少，请先完整写一个名字再收录。')
            return False
        sample, png = signature_sample_from_pad(self.pad)
        self.samples.append(sample)
        self.raw_pngs.append(png)
        self.pad.clear()
        self.hint_label.setText(f'已收录 {len(self.samples)} 次签名（提交时将多样本聚合，更稳定）。')
        return True

    def collect_all_for_enroll(self) -> tuple:
        """返回 (samples, 第一段PNG原始字节)；画板还有未收录笔迹时自动追加收录。"""
        if self.pad.has_ink and self.pad.point_count >= 8:
            sample, png = signature_sample_from_pad(self.pad)
            self.samples.append(sample)
            self.raw_pngs.append(png)
            self.pad.clear()
        return list(self.samples), (self.raw_pngs[0] if self.raw_pngs else b'')

    def reset_collected(self) -> None:
        self.samples.clear()
        self.raw_pngs.clear()
        self.pad.clear()


class _BaseModalPanel(QFrame):
    """管理台内部弹层面板的公共外观（与 EnrollPanel 风格一致的 QFrame 卡片）。"""

    closed = Signal(bool)

    def __init__(self, parent: Optional[QWidget] = None, max_width: int = 820) -> None:
        super().__init__(parent)
        self.setObjectName('AdminModalPanel')
        theme = THEME_MANAGER.current
        self.setStyleSheet(
            f'QFrame#AdminModalPanel {{ background: {theme.surface}; border: 1px solid {theme.border};'
            f' border-radius: 16px; }} QLabel {{ color: {theme.text}; }}')
        self.setMinimumWidth(min(max_width, 540))
        self.setMaximumWidth(max_width)

    def _make_scroll_body(self) -> tuple:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 20, 22, 20)
        outer.setSpacing(12)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        inner = QWidget(scroll)
        body = QVBoxLayout(inner)
        body.setContentsMargins(2, 2, 8, 2)
        body.setSpacing(10)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)
        foot = QHBoxLayout()
        outer.addLayout(foot)
        return body, foot


class FeatureDeletePanel(_BaseModalPanel):
    """管理台：逐项查看并删除某个人员的单个特征，保留该人员其余特征。

    粒度：人脸整项；指纹按左右手/手指槽位逐根删除；NFC 按卡删除；
    签名/声纹等按模态删除。整人删除仍走人员页的「删除整人」入口。
    """

    def __init__(self, console: Any, subject: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, max_width=720)
        self.console = console
        self.repo = console.repo
        self.subject = str(subject or '').strip()
        self._changed = False
        self._rows: List[Dict[str, Any]] = []

        body, foot = self._make_scroll_body()
        self.title_label = QLabel(f'删除「{self.subject}」的单个特征')
        self.title_label.setStyleSheet('font-size:18px; font-weight:700;')
        body.addWidget(self.title_label)
        hint = QLabel('勾选要删除的特征项：只删除所选特征，不影响此人的其他特征。'
                      '指纹按具体手指单独列出可逐根删除；若此人的认证策略仍勾选了被删因子，'
                      '请到「认证因子」调整策略或重新录入。')
        hint.setWordWrap(True)
        hint.setStyleSheet('font-size:12px; color:#9aa6bd;')
        body.addWidget(hint)

        self.msg_label = QLabel('')
        self.msg_label.setWordWrap(True)
        self.msg_label.setStyleSheet('font-size:13px; font-weight:600;')
        body.addWidget(self.msg_label)

        self._list_box = QVBoxLayout()
        self._list_box.setSpacing(8)
        body.addLayout(self._list_box)

        b_del = _button('删除所选特征', 'danger')
        b_del.clicked.connect(self._delete_selected)
        self._del_btn = b_del
        b_close = _button('关闭')
        b_close.clicked.connect(lambda: self.closed.emit(self._changed))
        foot.addWidget(b_del)
        foot.addStretch(1)
        foot.addWidget(b_close)
        self._reload()

    def _reload(self) -> None:
        while self._list_box.count():
            item = self._list_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._rows = []
        try:
            features = list(self.repo.list_subject_features(self.subject) or [])
        except Exception as exc:
            self.msg_label.setStyleSheet('color:#ff6b6b; font-size:13px;')
            self.msg_label.setText(f'读取特征失败：{exc}')
            features = []
        if not features:
            empty = QLabel('该人员当前没有可删除的特征（人脸、指纹、NFC、签名、声纹等均无模板）。')
            empty.setWordWrap(True)
            empty.setStyleSheet('font-size:13px; color:#9aa6bd;')
            self._list_box.addWidget(empty)
            self._del_btn.setEnabled(False)
            return
        self._del_btn.setEnabled(True)
        for f in features:
            card = QFrame(self)
            card.setStyleSheet('QFrame { border: 1px solid rgba(128,140,170,0.28); border-radius: 8px; }')
            vb = QVBoxLayout(card)
            vb.setContentsMargins(12, 8, 12, 8)
            vb.setSpacing(2)
            detail = str(f.get('detail') or '')
            cb = QCheckBox(f"{f.get('label') or f.get('modality') or '特征'}   {detail}".strip())
            vb.addWidget(cb)
            self._list_box.addWidget(card)
            self._rows.append({'cb': cb, 'item': f})

    def _delete_selected(self) -> None:
        chosen = [r['item'] for r in self._rows if r['cb'].isChecked()]
        if not chosen:
            self.msg_label.setStyleSheet('color:#e6b450; font-size:13px;')
            self.msg_label.setText('请先勾选要删除的特征。')
            return
        deleted = 0
        labels: List[str] = []
        failures: List[str] = []
        for item in chosen:
            try:
                deleted += int(self.repo.delete_subject_feature(self.subject, item) or 0)
                labels.append(str(item.get('label') or item.get('modality') or '特征'))
            except Exception as exc:
                failures.append(f"{item.get('label') or item.get('modality')}: {exc}")
        if labels:
            self._changed = True
        self._reload()
        if failures and not labels:
            self.msg_label.setStyleSheet('color:#ff6b6b; font-size:13px;')
            self.msg_label.setText('删除失败：' + '；'.join(failures))
        elif failures:
            self.msg_label.setStyleSheet('color:#e6b450; font-size:13px;')
            self.msg_label.setText(f"已删除 {'、'.join(labels)}；部分失败：" + '；'.join(failures))
        else:
            self.msg_label.setStyleSheet('color:#4cd137; font-size:13px;')
            self.msg_label.setText(f"✔ 已删除「{self.subject}」的 {'、'.join(labels)}（共 {deleted} 条模板），其余特征保持不变。")


class FeatureEnrollPanel(_BaseModalPanel):
    """管理台：为指定人员录入非人脸特征（也可录入后去因子配置勾选）。"""

    _sectorBindDone = Signal(object)

    def __init__(self, console: Any, initial_subject: str = '', parent: Optional[QWidget] = None,
                 initial_modality: str = '') -> None:
        super().__init__(parent, max_width=860)
        self._closed = False
        self._sector_binding = False
        self.console = console
        self.config = console.config
        self.repo = console.repo
        self.store = self.repo.bio_store
        self.capture_repo = self.repo.capture_repo
        self._enrolled_any = False

        body, foot = self._make_scroll_body()
        title = QLabel('录入认证特征与 NFC 卡（手写签名、声纹、指纹、NFC 门禁卡）')
        title.setStyleSheet('font-size:18px; font-weight:700;')
        body.addWidget(title)
        sub = QLabel('录入与策略分离：先在这里把某人的特征/卡片录入模板库，再到「认证因子配置」决定用哪些因子核验。'
                     '边缘端声纹仅限本机麦克风现场实采、指纹仅限本机 ZKTeco Live 20R 采集器现场按压采集（均不支持导入文件）。')
        sub.setWordWrap(True)
        sub.setStyleSheet('font-size:12px; color:#9aa6bd;')
        body.addWidget(sub)

        row = QHBoxLayout()
        row.addWidget(QLabel('人员姓名：'))
        self.subject_combo = QComboBox()
        self.subject_combo.setEditable(True)
        names = sorted(set(list(self.repo.names() or []) + self._safe_subjects()))
        self.subject_combo.addItems(names)
        if initial_subject:
            self.subject_combo.setCurrentText(initial_subject)
        self.subject_combo.setMinimumWidth(220)
        self.subject_combo.setMinimumHeight(34)
        row.addWidget(self.subject_combo, 1)
        row.addWidget(QLabel('特征类型：'))
        self.mod_combo = QComboBox()
        self.mod_combo.setMinimumHeight(34)
        self.mod_combo.addItem('手写签名（signature）', 'signature')
        _mic0 = cached_mic_probe()
        self.mod_combo.addItem(
            '声纹（voiceprint，麦克风实采）' if _mic0.get('ok') else '声纹（voiceprint，未检测到麦克风）',
            'voiceprint')
        try:
            from biometrics.hardware import fingerprint_live_status
            _fp0_ok, _ = fingerprint_live_status(self.config)
        except Exception:
            _fp0_ok = False
        self.mod_combo.addItem(
            '指纹（fingerprint，Live 20R 实时采集）' if _fp0_ok else '指纹（fingerprint，未检测到 Live 20R）',
            'fingerprint')
        self.mod_combo.addItem('NFC 门禁卡（nfc）', 'nfc')
        self._vendor_items: Dict[str, str] = {}
        try:
            svc = get_bio_service(self.store, self.config)
            for f in factor_catalog(self.store, context='edge', registry=svc.registry,
                                    config_manager=self.config):
                k = f['key']
                if k in ('face', 'signature', 'voiceprint', 'voice_challenge', 'nfc', 'fingerprint'):
                    continue
                # 厂商因子当前无传感器实时取像驱动：保留下拉用于导入文件联调，但明确标注非实时采集
                if self.config.get_bool('Terminal', 'show_all_vendor_enroll', True):
                    self._vendor_items[k] = f.get('label') or k
                    self.mod_combo.addItem(f"{f.get('label') or k}（文件联调·非实时采集）", k)
        except Exception:
            pass
        self.mod_combo.currentIndexChanged.connect(self._switch_mod)
        row.addWidget(self.mod_combo, 1)
        body.addLayout(row)

        # 醒目的一排模态切换按钮：手机上/触屏上不用点下拉框也能看到全部可录入特征
        mod_row = QHBoxLayout()
        mod_row.setSpacing(8)
        self._mod_buttons: Dict[str, QPushButton] = {}
        _th = THEME_MANAGER.current
        for _key, _label in (('signature', '手写签名'), ('voiceprint', '声纹'),
                             ('fingerprint', '指纹'), ('nfc', 'NFC 门禁卡')):
            _mb = QPushButton(_label)
            _mb.setCheckable(True)
            _mb.setMinimumHeight(38)
            _mb.setCursor(Qt.PointingHandCursor)
            _mb.setStyleSheet(
                f'QPushButton {{ padding: 6px 12px; border: 1px solid {_th.border}; border-radius: 8px;'
                f' background: {_th.surface_2}; color: {_th.text}; }}'
                f'QPushButton:checked {{ background: {_th.accent}; color: #061018; font-weight: 700;'
                f' border-color: {_th.accent}; }}')
            _mb.clicked.connect(lambda _=False, k=_key: self._select_modality(k))
            mod_row.addWidget(_mb)
            self._mod_buttons[_key] = _mb
        mod_row.addStretch(1)
        body.addLayout(mod_row)

        hw_row = QHBoxLayout()
        self.hw_status_label = QLabel('正在检测当前模态硬件…')
        self.hw_status_label.setWordWrap(True)
        self.hw_status_label.setStyleSheet('font-size:12px; color:#9aa6bd;')
        hw_row.addWidget(self.hw_status_label, 1)
        self.hw_recheck_btn = _button('重新检测硬件')
        self.hw_recheck_btn.clicked.connect(lambda: self._refresh_mod_hw(force=True))
        hw_row.addWidget(self.hw_recheck_btn, 0)
        body.addLayout(hw_row)

        self.sig_box = SignatureCaptureWidget(self, multi_collect=True)
        body.addWidget(self.sig_box)

        self.voice_box = QWidget(self)
        vb = QVBoxLayout(self.voice_box)
        vb.setContentsMargins(0, 0, 0, 0)
        vb.setSpacing(8)
        vrow = QHBoxLayout()
        self.digits_label = QLabel('')
        self.digits_label.setStyleSheet('font-size:26px; font-weight:700; letter-spacing:6px;')
        b_new_d = _button('换一组提示数字')
        b_new_d.clicked.connect(self._new_digits)
        vrow.addWidget(self.digits_label)
        vrow.addWidget(b_new_d)
        vrow.addStretch(1)
        vb.addLayout(vrow)
        vhint = QLabel('朗读提示：声纹录入只需要对着麦克风自然读出上方数字（录入的是声纹本身，之后用于自由声纹或数字口令核验均可）。')
        vhint.setWordWrap(True)
        vhint.setStyleSheet('font-size:12px; color:#9aa6bd;')
        vb.addWidget(vhint)
        self.voice_panel = VoiceCapturePanel(self, default_seconds=5)
        vb.addWidget(self.voice_panel)
        body.addWidget(self.voice_box)

        self.nfc_box = QWidget(self)
        nb = QVBoxLayout(self.nfc_box)
        nb.setContentsMargins(0, 0, 0, 0)
        nb.setSpacing(8)
        nhint = QLabel('NFC 属于「持有物」因子（非生物特征）。一人一卡：绑定新卡成功即自动同步注销本人其余旧卡（旧卡即刻失效），'
                       '一张物理卡只能归属一名人员；普通卡号可被复制，推荐与签名、人脸或声纹数字口令组成「全部通过」组合。')
        nhint.setWordWrap(True)
        nhint.setStyleSheet('font-size:12px; color:#e6b450;')
        nb.addWidget(nhint)
        self.nfc_panel = NfcCaptureWidget(self, mode='enroll', show_label=True, config_manager=self.config)
        nb.addWidget(self.nfc_panel)

        self.nfc_sector_mode_check = QCheckBox('扇区密钥加密绑定（写卡内独立随机密钥，防复制/防降级；需 PC/SC 或 PN532 读卡器）')
        self.nfc_sector_mode_check.setStyleSheet('font-size:12px; color:#5fd3ff; font-weight:600;')
        self.nfc_sector_mode_check.setToolTip(
            '免驱 USB 键盘读卡器物理上无法做扇区认证，只能录普通卡号。加密绑定请使用 ACR122U 等 PC/SC 读卡器或 PN532 串口模块，'
            '配 MIFARE Classic（S50）卡。仍需在策略中与生物特征或声纹数字口令组成 all。')
        self.nfc_sector_opts = QWidget(self)
        so_lay = QVBoxLayout(self.nfc_sector_opts)
        so_lay.setContentsMargins(14, 2, 0, 2)
        so_lay.setSpacing(6)
        self.nfc_init_blank_check = QCheckBox('全新 M1 空白卡初始化：把该扇区出厂默认密钥升级为私有扇区密钥（仅限全新白卡勾选）')
        self.nfc_init_blank_check.setStyleSheet('font-size:12px;')
        self.nfc_allow_overwrite_check = QCheckBox('允许覆盖目标数据块已有的非空数据（默认保护原卡门禁/饭卡数据不覆盖）')
        self.nfc_allow_overwrite_check.setStyleSheet('font-size:12px;')
        so_lay.addWidget(self.nfc_init_blank_check)
        so_lay.addWidget(self.nfc_allow_overwrite_check)
        self.nfc_sector_bind_btn = _button('读卡器现场写卡并绑定加密卡', 'primary')
        self.nfc_sector_bind_btn.clicked.connect(self._submit_nfc_sector_bind)
        so_lay.addWidget(self.nfc_sector_bind_btn)
        sec_cfg_hint = QLabel('当前扇区与扇区块号来自服务端 [NFC] 配置（或 CAOS_NFC_SECTOR_KEY 环境变量）。若卡已绑定给他人，写卡前会直接拦截不改动卡片。')
        sec_cfg_hint.setWordWrap(True)
        sec_cfg_hint.setStyleSheet('font-size:11px; color:#9aa6bd;')
        so_lay.addWidget(sec_cfg_hint)
        self.nfc_sector_opts.setVisible(False)
        self.nfc_sector_mode_check.toggled.connect(self.nfc_sector_opts.setVisible)
        nb.addWidget(self.nfc_sector_mode_check)
        nb.addWidget(self.nfc_sector_opts)

        b_row = QHBoxLayout()
        b_row.addWidget(QLabel('本人当前有效 NFC 卡（一人一卡）：'))
        self.nfc_bound_combo = QComboBox()
        self.nfc_bound_combo.setMinimumHeight(32)
        self.nfc_unbind_btn = _button('解绑/注销此卡')
        self.nfc_unbind_btn.clicked.connect(self._unbind_selected_nfc)
        b_row.addWidget(self.nfc_bound_combo, 1)
        b_row.addWidget(self.nfc_unbind_btn)
        nb.addLayout(b_row)
        body.addWidget(self.nfc_box)
        self.subject_combo.currentTextChanged.connect(lambda _t: self._refresh_nfc_cards())

        self.fp_box = QWidget(self)
        fpv = QVBoxLayout(self.fp_box)
        fpv.setContentsMargins(0, 0, 0, 0)
        fpv.setSpacing(8)
        fphint = QLabel('指纹采集（ZKTeco Live 20R）：先在下方手型上选择「左手 / 右手」并点击对应手指的指尖，'
                        '再点击「按压采集指纹」把该手指按在采集器上（500dpi，300×400 灰度图）。'
                        '同一个人可录入多根手指（左右手各五指），每根手指单独一条模板互不覆盖；核验时任意一根已录入手指通过即可。'
                        '边缘端仅支持采集器现场实采，不支持导入图像文件。')
        fphint.setWordWrap(True)
        fphint.setStyleSheet('font-size:12px; color:#9aa6bd;')
        fpv.addWidget(fphint)
        self.fp_picker = FingerHandPicker(self, slot=DEFAULT_FINGER_SLOT)
        self.fp_picker.slotChanged.connect(self._on_fp_slot_changed)
        fpv.addWidget(self.fp_picker)
        self.fp_slots_label = QLabel('该人员已录入手指：尚未录入')
        self.fp_slots_label.setWordWrap(True)
        self.fp_slots_label.setStyleSheet('font-size:12px; color:#9aa6bd;')
        fpv.addWidget(self.fp_slots_label)
        self.fp_panel = FingerprintCapturePanel(self, timeout=15.0)
        fpv.addWidget(self.fp_panel)
        body.addWidget(self.fp_box)
        self.subject_combo.currentTextChanged.connect(lambda _t: self._refresh_fp_slots())

        self.file_box = QWidget(self)
        fb = QHBoxLayout(self.file_box)
        fb.setContentsMargins(0, 0, 0, 0)
        self.file_path_edit = QLabel('未选择图像文件')
        self.file_path_edit.setWordWrap(True)
        self._vendor_file_path = ''
        b_browse = _button('选择图片（PNG/JPG）…')
        b_browse.clicked.connect(self._pick_vendor_file)
        fb.addWidget(self.file_path_edit, 1)
        fb.addWidget(b_browse)
        body.addWidget(self.file_box)

        self.result_label = QLabel('')
        self.result_label.setWordWrap(True)
        body.addWidget(self.result_label)

        b_ok = _button('录入并原子保存', 'primary')
        self.submit_btn = b_ok
        b_ok.clicked.connect(self._submit)
        b_close = _button('关闭')
        b_close.clicked.connect(self._close)
        foot.addStretch(1)
        foot.addWidget(b_ok)
        foot.addWidget(b_close)

        self._new_digits()
        self._refresh_nfc_cards()
        _start_idx = self.mod_combo.findData(str(initial_modality or ''))
        if _start_idx >= 0 and _start_idx != self.mod_combo.currentIndex():
            self.mod_combo.blockSignals(True)
            self.mod_combo.setCurrentIndex(_start_idx)
            self.mod_combo.blockSignals(False)
        self._switch_mod(self.mod_combo.currentIndex())
        self._sectorBindDone.connect(self._on_sector_bind_done)

    def _safe_subjects(self) -> List[str]:
        try:
            return [str(s) for s in (self.store.subjects() or [])]
        except Exception:
            return []

    def _on_fp_slot_changed(self, _slot: str = '') -> None:
        # 切换手指后此前采集的预览属于旧手指，清空避免误提交到新槽位
        if hasattr(self, 'fp_panel'):
            try:
                self.fp_panel.clear()
            except Exception:
                pass
        if hasattr(self, 'fp_picker'):
            self._refresh_fp_slots()

    def _refresh_fp_slots(self) -> None:
        if not hasattr(self, 'fp_slots_label'):
            return
        subj = self.subject_combo.currentText().strip()
        if not subj:
            self.fp_slots_label.setText('该人员已录入手指：请先选择或输入人员')
            if hasattr(self, 'fp_picker'):
                self.fp_picker.set_enrolled([])
            return
        try:
            slots = self.store.finger_slots(subj) if hasattr(self.store, 'finger_slots') else []
        except Exception:
            slots = []
        if hasattr(self, 'fp_picker'):
            self.fp_picker.set_enrolled([s.get('slot') for s in slots])
        if not slots:
            self.fp_slots_label.setText('该人员已录入手指：尚未录入（至少录入一根，建议左右手各录一根备用）')
            return
        parts = [f"{s.get('label') or finger_slot_label(s.get('slot'))}（质量 {float(s.get('quality') or 0):.2f}）"
                 for s in slots]
        self.fp_slots_label.setText('该人员已录入手指：' + '、'.join(parts))

    def _refresh_nfc_cards(self) -> None:
        if not hasattr(self, 'nfc_bound_combo'):
            return
        subj = self.subject_combo.currentText().strip()
        cards = nfc_mod.list_nfc_cards(self.store, subj) if subj else []
        self.nfc_bound_combo.blockSignals(True)
        self.nfc_bound_combo.clear()
        for c in cards:
            mode_tag = '，加密卡' if c.get('security_mode') == 'sector_hmac' else ''
            self.nfc_bound_combo.addItem(
                f"{c['label']}（{c['masked_uid']}，{c['uid_len']} 字节{mode_tag}）", c['device_id'])
        self.nfc_bound_combo.blockSignals(False)
        self.nfc_unbind_btn.setEnabled(bool(cards))

    def _unbind_selected_nfc(self) -> None:
        subj = self.subject_combo.currentText().strip()
        slot = str(self.nfc_bound_combo.currentData() or '')
        if not subj or not slot:
            self._set_result('当前人员没有可解绑的 NFC 卡。', False)
            return
        removed = nfc_mod.delete_nfc_card(self.store, self.capture_repo, subj, slot)
        if removed > 0:
            self._enrolled_any = True
            self._refresh_nfc_cards()
            self._set_result(f'✔ 已解绑/注销「{subj}」的这张 NFC 卡，其名下当前已无有效 NFC 卡。', True)
        else:
            self._set_result('解绑失败：未找到该卡片绑定或卡槽参数无效。', False)

    def _new_digits(self) -> None:
        length = int(voice_settings(self.config).get('challenge_length', 6) or 6)
        self.digits_label.setText(' '.join(list(generate_challenge(length))))

    def _select_modality(self, key: str) -> None:
        idx = self.mod_combo.findData(str(key or ''))
        if idx >= 0:
            self.mod_combo.setCurrentIndex(idx)

    def _switch_mod(self, _index: int) -> None:
        mod = str(self.mod_combo.currentData() or 'signature')
        for k, b in getattr(self, '_mod_buttons', {}).items():
            b.setChecked(k == mod)
        self.sig_box.setVisible(mod == 'signature')
        self.voice_box.setVisible(mod == 'voiceprint')
        self.nfc_box.setVisible(mod == 'nfc')
        self.fp_box.setVisible(mod == 'fingerprint')
        self.file_box.setVisible(mod not in ('signature', 'voiceprint', 'nfc', 'fingerprint'))
        if hasattr(self, 'submit_btn'):
            self.submit_btn.setText('录入并保存指纹' if mod == 'fingerprint' else '录入并原子保存')
        if mod == 'fingerprint':
            self._refresh_fp_slots()
        self._refresh_mod_hw(force=False)

    def _refresh_mod_hw(self, force: bool = False) -> None:
        """先看硬件是否支持：每次切换模态或点击「重新检测硬件」时更新硬件结论与提交可用性。"""
        if not hasattr(self, 'hw_status_label'):
            return
        mod = str(self.mod_combo.currentData() or 'signature')
        live_mods = ('signature', 'voiceprint', 'nfc', 'fingerprint')
        if force and mod == 'voiceprint':
            # 显式重检不走硬件 TTL 缓存
            from biometrics.hardware import clear_probe_cache
            clear_probe_cache()
        from biometrics.hardware import live_modality_status
        st = live_modality_status(mod, self.config)
        if mod == 'fingerprint':
            from biometrics.hardware import fingerprint_live_status
            fp_ok, fp_why = fingerprint_live_status(self.config, force=force)
            st = {'hardware_ok': fp_ok, 'live_enroll_supported': fp_ok, 'detail': fp_why}
            f_idx = self.mod_combo.findData('fingerprint')
            if f_idx >= 0:
                new_txt = ('指纹（fingerprint，Live 20R 实时采集）' if fp_ok
                           else '指纹（fingerprint，未检测到 Live 20R）')
                if self.mod_combo.itemText(f_idx) != new_txt:
                    self.mod_combo.blockSignals(True)
                    self.mod_combo.setItemText(f_idx, new_txt)
                    self.mod_combo.blockSignals(False)
            if hasattr(self, 'fp_panel'):
                self.fp_panel.refresh_state(force=force)
        # 声纹麦克风状态在 mfa_widgets 模块级 cached_mic_probe 缓存中，也一并刷新
        if mod == 'voiceprint':
            mic = cached_mic_probe(ttl=0.0 if force else 5.0)
            hw_ok = bool(mic.get('ok'))
            detail = (f"已检测到麦克风：{mic.get('device', '默认设备')}，可现场麦克风实采（边缘端禁止导入音频文件）。"
                      if hw_ok else
                      f"未检测到本机麦克风（{mic.get('detail', '无录音设备')}）。边缘端声纹仅支持麦克风现场实采、禁止导入文件；"
                      '请接好麦克风后点「重新检测硬件」，或到 Web 端录入。')
            st = {'hardware_ok': hw_ok, 'live_enroll_supported': hw_ok, 'detail': detail}
            v_idx = self.mod_combo.findData('voiceprint')
            if v_idx >= 0:
                new_txt = ('声纹（voiceprint，麦克风实采）' if hw_ok else '声纹（voiceprint，未检测到麦克风）')
                if self.mod_combo.itemText(v_idx) != new_txt:
                    self.mod_combo.blockSignals(True)
                    self.mod_combo.setItemText(v_idx, new_txt)
                    self.mod_combo.blockSignals(False)
            if hasattr(self, 'voice_panel'):
                self.voice_panel.refresh_mic_state(force=force)
        ok = bool(st.get('live_enroll_supported'))
        color = '#4cd137' if ok else ('#e6b450' if mod not in live_mods else '#ff6b6b')
        prefix = '硬件先检（支持现场实时录入）：' if ok else (
            '硬件/链路先检（暂不支持硬件实时录入）：' if mod not in live_mods
            else '硬件先检（当前硬件不支持实时录入）：')
        self.hw_status_label.setStyleSheet(f'font-size:12px; color:{color};')
        self.hw_status_label.setText(prefix + str(st.get('detail') or ''))
        if hasattr(self, 'submit_btn'):
            self.submit_btn.setEnabled(ok if mod in ('signature', 'voiceprint', 'fingerprint') else True)

    def _pick_vendor_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, '选择特征图像', '', '图片 (*.png *.jpg *.jpeg *.bmp)')
        if path:
            self._vendor_file_path = path
            self.file_path_edit.setText(path)

    def _set_result(self, text: str, ok: Optional[bool] = None) -> None:
        theme = THEME_MANAGER.current
        color = theme.accent if ok is True else ('#ff6b6b' if ok is False else theme.text_muted)
        self.result_label.setStyleSheet(f'color:{color}; font-size:13px;')
        self.result_label.setText(text)

    def _submit(self) -> None:
        if self._closed or self._sector_binding:
            return
        subject = self.subject_combo.currentText().strip()
        if not subject:
            self._set_result('请先选择或输入人员姓名。', False)
            return
        modality = str(self.mod_combo.currentData() or 'signature')
        try:
            if modality == 'nfc':
                if self.nfc_sector_mode_check.isChecked():
                    self._submit_nfc_sector_bind()
                    return
                uid = self.nfc_panel.uid_hex
                if not uid:
                    raw_txt = self.nfc_panel.uid_edit.text().strip()
                    if raw_txt:
                        uid = nfc_mod.normalize_uid(raw_txt)
                if not uid:
                    self._set_result('请先刷卡或在输入框输入有效的 NFC 卡号。', False)
                    return
                label = self.nfc_panel.label_edit.text().strip() if self.nfc_panel.label_edit is not None else ''
                samples = [BioSample('nfc', {
                    'uid': uid, 'label': label,
                    'card_kind': getattr(self.nfc_panel, 'last_card_kind', 'iso14443') or 'iso14443',
                })]
                raw_bytes = json.dumps({'uid': uid, 'source': 'terminal_admin_nfc'},
                                       ensure_ascii=False).encode('utf-8')
                out = nfc_mod.enroll_nfc_card(
                    self.store, self.capture_repo, subject, samples, raw_bytes,
                    card_label=label,
                    capture_meta={'source': 'terminal_admin', 'operator': 'admin_console'},
                    require_capture=True,
                )
            else:
                device_id = str(self.config.get('Kiosk', 'device_id', 'EDGE') or 'EDGE')
                service = get_bio_service(self.store, self.config)
                if modality == 'signature':
                    samples, png = self.sig_box.collect_all_for_enroll()
                    if not samples:
                        self._set_result('请先在手写板上签名（笔迹点数至少 8 个）。', False)
                        return
                    raw_bytes, mime = png, 'image/png'
                elif modality == 'voiceprint':
                    # 边缘铁律：必须有本机麦克风硬件才能实采录入，任何情况下不接受文件导入
                    mic_now = cached_mic_probe(ttl=0.0)
                    if not mic_now.get('ok'):
                        self._set_result(
                            f"边缘端声纹录入必须使用本机麦克风现场实采，当前未检测到麦克风硬件（{mic_now.get('detail', '')}）。",
                            False)
                        return
                    wav = self.voice_panel.wav_bytes
                    if not wav:
                        self._set_result('请先点击「麦克风现场录音」完成现场实采。', False)
                        return
                    from biometrics.engines.audio_utils import read_wav
                    audio, sr = read_wav(wav)
                    samples = [BioSample.audio(audio, sr)]
                    raw_bytes, mime = wav, 'audio/wav'
                elif modality == 'fingerprint':
                    # 边缘铁律：必须由本机 Live 20R 采集器现场按压采集，不接受文件导入
                    from biometrics.hardware import fingerprint_live_status
                    fp_ok, fp_reason = fingerprint_live_status(self.config)
                    if not fp_ok:
                        self._set_result(
                            f'边缘端指纹录入必须使用本机 ZKTeco Live 20R 采集器现场实采，当前不可用：{fp_reason}', False)
                        return
                    img = self.fp_panel.image
                    if img is None or getattr(img, 'size', 0) == 0:
                        self._set_result('请先点击「按压采集指纹」并把手指按在采集器上完成现场实采。', False)
                        return
                    fp_slot = str(self.fp_picker.current_slot() or DEFAULT_FINGER_SLOT)
                    _fp_meta = {'finger_slot': fp_slot}
                    if getattr(self.fp_panel, 'sdk_template_b64', ''):
                        _fp_meta['sdk_template_b64'] = self.fp_panel.sdk_template_b64
                    samples = [BioSample.image(np.asarray(img).copy(), **_fp_meta)]
                    raw_bytes = self.fp_panel.raw_bytes or b''
                    if not raw_bytes:
                        ok_png, buf = cv2.imencode('.png', img)
                        raw_bytes = bytes(buf.tobytes()) if ok_png else b''
                    mime = 'image/png'
                    fp_slot_label = finger_slot_label(fp_slot)
                else:
                    path = self._vendor_file_path
                    if not path:
                        self._set_result('请先选择特征图像文件。', False)
                        return
                    raw_bytes = open(path, 'rb').read()
                    arr = cv2.imdecode(np.frombuffer(raw_bytes, np.uint8), cv2.IMREAD_COLOR)
                    if arr is None:
                        self._set_result('图像解码失败，请换一张有效图片。', False)
                        return
                    samples = [BioSample.image(arr)]
                    mime = 'image/png' if path.lower().endswith('.png') else 'image/jpeg'

                out = enroll_with_capture(
                    service, self.store, self.capture_repo, subject, modality, samples, raw_bytes,
                    device_id=device_id, image_mime=mime, min_quality=0.45,
                    # 管理台是用户明确发起的重新录入：同一手指/模态应直接覆盖旧模板，
                    # 不能因本机细节点质量分偶尔低 0.01 就拒绝更新（采集器 SDK 质量分与本机模板质量分不是同一口径）。
                    replace_lower_quality=False,
                    capture_meta={
                        'source': 'terminal_admin', 'operator': 'admin_console',
                        **({'finger_slot': str(self.fp_picker.current_slot() or DEFAULT_FINGER_SLOT)}
                           if modality == 'fingerprint' else {}),
                    },
                    require_capture=True,
                )
            if out.get('ok'):
                self._enrolled_any = True
                extra = ''
                res = out.get('result')
                if res is not None and getattr(res, 'issues', None):
                    extra = '（' + '；'.join(str(x) for x in res.issues if x and '未覆盖' not in str(x)) + '）'
                if modality == 'nfc':
                    lbl = ((res.detail or {}).get('label') if res is not None else '') or 'NFC 卡'
                    rep_cnt = int(((out.get('detail') or {}).get('replaced_count')
                                   or ((res.detail or {}).get('replaced_count') if res is not None else 0)) or 0)
                    rep_txt = (f'，并同步注销 {rep_cnt} 张旧卡（旧卡即刻失效，一人一卡）' if rep_cnt > 0 else '（当前本人唯一有效卡）')
                    self._set_result(f'✔ 已为「{subject}」绑定 NFC 卡「{lbl}」{rep_txt}（模板与加密原始样本已原子写入）。', True)
                    self.nfc_panel.clear_card()
                    self._refresh_nfc_cards()
                else:
                    if modality == 'fingerprint':
                        self._set_result(
                            f'✔ 「{subject}」{fp_slot_label}指纹录入成功，模板与加密原始样本已原子写入。{extra}',
                            True)
                    else:
                        self._set_result(
                            f'✔ 「{subject}」{FACTOR_MAP.get(modality, {}).get("label", modality)}录入成功，模板与加密原始样本已原子写入。{extra}',
                            True)
                if modality == 'signature':
                    self.sig_box.reset_collected()
                if modality == 'fingerprint':
                    self.fp_panel.clear()
                    self._refresh_fp_slots()
            else:
                detail = out.get('error') or ''
                if not detail and out.get('payload'):
                    data = (out['payload'] or {}).get('data') or {}
                    issues = data.get('issues') or []
                    detail = '；'.join(str(x) for x in issues) or str(out['payload'])
                if out.get('rolled_back'):
                    detail = (detail + '（已回滚，库中原有模板未受影响）').strip()
                self._set_result(f'录入未完成：{detail}', False)
        except Exception as exc:
            self._set_result(f'录入异常：{exc}', False)

    def _submit_nfc_sector_bind(self) -> None:
        if self._closed or self._sector_binding:
            return
        subject = self.subject_combo.currentText().strip()
        if not subject:
            self._set_result('请先选择或输入人员姓名。', False)
            return
        label = self.nfc_panel.label_edit.text().strip() if self.nfc_panel.label_edit is not None else ''
        allow_overwrite = bool(self.nfc_allow_overwrite_check.isChecked())
        init_blank_key = bool(self.nfc_init_blank_check.isChecked())
        self._sector_binding = True
        self.nfc_sector_bind_btn.setEnabled(False)
        self.submit_btn.setEnabled(False)
        self._set_result('正在读卡器现场写卡并绑定加密卡（请勿移开卡片，最长约 10 秒）…', None)
        store, cap_repo, cfg = self.store, self.capture_repo, self.config

        def worker() -> None:
            payload_out: Dict[str, Any] = {'ok': False, 'subject': subject, 'text': ''}
            secret = None
            try:
                def _pre(uid_hex: str):
                    others = [s for s in nfc_mod.card_owner_subjects(store, uid_hex) if s != subject]
                    if others:
                        return False, f'该卡已绑定给「{"、".join(others)}」，写卡前已拦截，未改动卡内数据'
                    return True, ''

                prov = nfc_crypto.provision_card_secret_on_reader(
                    cfg, allow_overwrite=allow_overwrite, init_blank_key=init_blank_key,
                    timeout_sec=10.0, preflight_owner_check=_pre)
                secret = prov.pop('card_secret', None) if isinstance(prov, dict) else None
                if not prov.get('ok') or secret is None:
                    payload_out['text'] = f"✘ 加密卡绑定未完成：{prov.get('error') or '读卡失败'}"
                    return
                sample = BioSample('nfc', {'uid': prov['uid'], 'label': label})
                raw_b = json.dumps({'uid': prov['uid'], 'security_mode': 'sector_hmac',
                                    'source': 'terminal_admin_sector_hmac'}, ensure_ascii=False).encode('utf-8')
                out = nfc_mod.enroll_nfc_card(
                    store, cap_repo, subject, [sample], raw_b, card_label=label,
                    security_mode='sector_hmac', sector=int(prov['sector']), block=int(prov['block']),
                    _card_secret=secret,
                    capture_meta={'source': 'terminal_admin', 'operator': 'admin_console'},
                    require_capture=True,
                )
                if out.get('ok'):
                    extra = '；已把出厂扇区密钥升级为私有密钥' if prov.get('sector_key_upgraded') else ''
                    rep_cnt = int(((out.get('detail') or {}).get('replaced_count')) or 0)
                    rep_txt = f'；并已同步注销本人名下 {rep_cnt} 张旧卡（旧卡即刻失效，一人一卡）' if rep_cnt > 0 else '；当前为本人唯一有效卡（一人一卡）'
                    payload_out['ok'] = True
                    payload_out['text'] = (
                        f"✔ 已为「{subject}」完成加密卡绑定（{prov.get('masked_uid')}，扇区 {prov['sector']} 数据块 {prov['block']}{extra}{rep_txt}）。"
                        '该卡现在拒绝纯卡号核验，核验时需用本机 PC/SC 或 PN532 读卡器点「加密卡感应核验」。'
                    )
                else:
                    payload_out['text'] = (
                        '卡内密钥已写入，但数据库绑定未成功（已自动回滚未落库，原有已绑定有效卡如存在已恢复原样、继续有效）。'
                        f"原因：{out.get('error') or '绑定被拒绝'}。可重新执行绑定（若提示块非空请勾选允许覆盖）。"
                    )
            except Exception as exc:
                payload_out['text'] = f'加密卡写卡异常：{exc}'
            finally:
                secret = None
            try:
                self._sectorBindDone.emit(payload_out)
            except RuntimeError:
                pass

        threading.Thread(target=worker, daemon=True, name='nfc-sector-bind').start()

    def _on_sector_bind_done(self, payload: Any) -> None:
        self._sector_binding = False
        if self._closed:
            return
        self.nfc_sector_bind_btn.setEnabled(True)
        self.submit_btn.setEnabled(True)
        p = payload if isinstance(payload, dict) else {}
        self._refresh_nfc_cards()
        if p.get('ok'):
            self._enrolled_any = True
        cur_subject = self.subject_combo.currentText().strip()
        bound_subject = str(p.get('subject') or '')
        if bound_subject and bound_subject != cur_subject:
            # 写卡期间用户切换了人员：不覆盖当前人上下文的结果提示（列表已按当前人刷新）
            return
        self._set_result(str(p.get('text') or ''), True if p.get('ok') else False)

    def cleanup(self) -> None:
        self._closed = True
        try:
            self.voice_panel.cleanup()
        except Exception:
            pass
        try:
            self.nfc_panel.cleanup()
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        self.cleanup()
        super().closeEvent(event)

    def _close(self) -> None:
        self.cleanup()
        self.closed.emit(self._enrolled_any)


class PolicyConfigPanel(_BaseModalPanel):
    """管理台：按人配置认证因子组合（单因子 / 多因子，all / any）。"""

    def __init__(self, console: Any, initial_subject: str = '', parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, max_width=880)
        self.console = console
        self.config = console.config
        self.store = console.repo.bio_store
        self.policy_store = PolicyStore(self.store)
        self._changed = False
        self._nested_policy = False
        self._nested_subject = ''

        body, foot = self._make_scroll_body()
        title = QLabel('认证因子配置（有什么就设置什么，设置什么就用什么）')
        title.setStyleSheet('font-size:18px; font-weight:700;')
        body.addWidget(title)

        row = QHBoxLayout()
        row.addWidget(QLabel('人员姓名：'))
        self.subject_combo = QComboBox()
        self.subject_combo.setEditable(True)
        names = set()
        try:
            names.update(str(x) for x in self.store.subjects())
        except Exception:
            pass
        for p in self.policy_store.list_all():
            names.add(p['subject'])
        try:
            names.update(self.console.repo.names() or [])
        except Exception:
            pass
        self.subject_combo.addItems(sorted(names))
        self.subject_combo.setMinimumHeight(34)
        if initial_subject:
            self.subject_combo.setCurrentText(initial_subject)
        b_load = _button('加载该人员')
        b_load.clicked.connect(lambda: self.load_subject(self.subject_combo.currentText()))
        self.subject_combo.lineEdit().editingFinished.connect(
            lambda: self.load_subject(self.subject_combo.currentText()))
        row.addWidget(self.subject_combo, 1)
        row.addWidget(b_load)
        body.addLayout(row)

        self.status_label = QLabel('')
        self.status_label.setStyleSheet('font-size:13px; font-weight:600;')
        body.addWidget(self.status_label)

        opts_row = QHBoxLayout()
        self.rule_all = QRadioButton('全部通过（all）')
        self.rule_any = QRadioButton('任一通过（any）')
        self.rule_all.setChecked(True)
        opts_row.addWidget(self.rule_all)
        opts_row.addWidget(self.rule_any)
        self.enforce_check = QCheckBox('仅允许保存已录入的因子')
        self.enforce_check.setChecked(True)
        opts_row.addWidget(self.enforce_check)
        body.addLayout(opts_row)

        self.force_hw_check = QCheckBox('允许勾选当前硬件未就绪因子（如外接麦克风稍后接上，谨慎使用）')
        self.force_hw_check.toggled.connect(self._apply_enabled_states)
        self.rule_all.toggled.connect(self._apply_enabled_states)
        self.rule_any.toggled.connect(self._apply_enabled_states)
        body.addWidget(self.force_hw_check)

        self._factor_rows: List[Dict[str, Any]] = []
        self._factors_container = QVBoxLayout()
        body.addLayout(self._factors_container)

        self.msg_label = QLabel('提示：「声纹·数字口令挑战」包含朗读内容识别与说话人声纹双重校验；未配置策略的人员默认走人脸单因子。')
        self.msg_label.setWordWrap(True)
        self.msg_label.setStyleSheet('font-size:12px; color:#9aa6bd;')
        body.addWidget(self.msg_label)

        b_save = _button('保存策略', 'primary')
        b_save.clicked.connect(self._save)
        self._save_btn = b_save
        self._rule_radios = (self.rule_all, self.rule_any)
        b_del = _button('恢复默认人脸单因子')
        b_del.clicked.connect(self._delete)
        b_close = _button('关闭')
        b_close.clicked.connect(lambda: self.closed.emit(self._changed))
        foot.addWidget(b_save)
        foot.addWidget(b_del)
        foot.addStretch(1)
        foot.addWidget(b_close)

        self.load_subject(initial_subject or (self.subject_combo.currentText() or ''))

    def load_subject(self, subject: str) -> None:
        subject = str(subject or '').strip()
        self.subject_combo.blockSignals(True)
        self.subject_combo.setCurrentText(subject)
        self.subject_combo.blockSignals(False)
        while self._factors_container.count():
            item = self._factors_container.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._factor_rows.clear()
        try:
            service = get_bio_service(self.store, self.config)
            cat = factor_catalog(self.store, subject or None, context='edge',
                                 registry=service.registry, config_manager=self.config)
        except Exception as exc:
            self.status_label.setText(f'读取因子可用性失败：{exc}')
            return
        pol = self.policy_store.get(subject) if subject else None
        pol_factors = list(pol['factors']) if (pol and pol.get('enabled')) else []
        pol_rule = (pol or {}).get('rule', 'all')
        self._nested_policy = bool(pol and pol.get('enabled') and pol.get('expr') is not None
                                   and not is_flat_expr(pol['expr']))
        self._nested_subject = subject if self._nested_policy else ''
        self.rule_all.setChecked(pol_rule != 'any')
        self.rule_any.setChecked(pol_rule == 'any')
        for w in (self.rule_all, self.rule_any, self.force_hw_check, self._save_btn):
            w.setEnabled(not self._nested_policy)
        if not self._nested_policy:
            self.msg_label.setStyleSheet('font-size:12px; color:#9aa6bd;')
            self.msg_label.setText('提示：「声纹·数字口令挑战」包含朗读内容识别与说话人声纹双重校验；未配置策略的人员默认走人脸单因子。')
        if subject:
            if self._nested_policy:
                self.status_label.setText(
                    f'当前策略（嵌套组合，只读）：{pol.get("expr_text") or describe_expr(pol.get("expr"))}')
                self.msg_label.setStyleSheet('font-size:12px; color:#e6b450;')
                self.msg_label.setText('该人员的策略包含嵌套组合（如「A 且（B 或 C）」），终端管理台无法安全编辑，'
                                       '请到 Web 管理后台 → 功能配置 → 认证因子配置中修改；本页仅作只读展示。')
            elif pol and pol.get('enabled') and pol_factors:
                self.status_label.setText(
                    f'当前策略：{("全部通过 (all)" if pol_rule == "all" else "任一通过 (any)")} → '
                    + ' + '.join(FACTOR_MAP.get(k, {}).get('label', k) for k in pol_factors))
            else:
                self.status_label.setText('当前策略：默认人脸单因子（未配置专属多因子）')
        else:
            self.status_label.setText('请先选择或输入人员姓名')

        for f in cat:
            card = QFrame(self)
            card.setStyleSheet('QFrame { border: 1px solid rgba(128,140,170,0.28); border-radius: 8px; }')
            vb = QVBoxLayout(card)
            vb.setContentsMargins(12, 8, 12, 8)
            vb.setSpacing(4)
            if f['key'] == 'nfc':
                state_txt = (f"已绑 {f.get('nfc_card_count', 0)} 张卡" if f.get('enrolled') else '未绑卡')
            else:
                state_txt = '已录入' if f.get('enrolled') else '未录入'
            cb = QCheckBox(f"{f['label']}   [{state_txt}]")
            policy_selectable = bool(f.get('policy_selectable', True))
            if not policy_selectable:
                state_txt = '不可用于认证策略'
            initial_checked = (f['key'] in pol_factors and policy_selectable
                               and (self._nested_policy or not (f['key'] == 'nfc' and (pol_rule == 'any' or list(pol_factors) == ['nfc']))))
            cb.setChecked(initial_checked)
            cb.setProperty('factor_key', f['key'])
            vb.addWidget(cb)
            note = f.get('note') or ''
            if f.get('legacy_voice_only') and not f.get('enrolled'):
                note = '已存在旧版声纹模板（区分度不足），请重新录入新版声纹后再启用。'
            if f['key'] in ('nfc', 'voice_challenge', 'voiceprint') and f.get('hardware_detail'):
                label_txt = '当前读卡环境：' if f['key'] == 'nfc' else '现场硬件状态：'
                note = (note + '\n' + label_txt + str(f.get('hardware_detail'))).strip()
            if note:
                nl = QLabel(note)
                nl.setWordWrap(True)
                nl.setStyleSheet('color:#8f9bb3; font-size:11px; border:none;')
                vb.addWidget(nl)
            self._factors_container.addWidget(card)
            self._factor_rows.append({
                'key': f['key'], 'selectable': bool(f.get('selectable')), 'cb': cb,
                'policy_selectable': policy_selectable,
                'live_verify_supported': bool(f.get('live_verify_supported', True)),
            })
        self._apply_enabled_states()

    def _apply_enabled_states(self) -> None:
        force = self.force_hw_check.isChecked()
        any_rule = self.rule_any.isChecked()
        for r in self._factor_rows:
            if self._nested_policy:
                # 嵌套组合策略：仅只读展示涉及因子，禁止在终端扁平界面修改后覆盖
                r['cb'].setEnabled(False)
                continue
            # 安全策略硬约束不受「允许勾选硬件未就绪因子」覆盖：
            # 自由朗读声纹不可作为策略因子；NFC 仅作辅助因子，不可单选也不能在 any 下勾选。
            if not r.get('policy_selectable', True) or (r['key'] == 'nfc' and any_rule):
                r['cb'].setChecked(False)
                r['cb'].setEnabled(False)
                continue
            r['cb'].setEnabled(bool((r['selectable'] or force) and r.get('live_verify_supported', True)))

    def _save(self) -> None:
        subject = self.subject_combo.currentText().strip()
        if not subject:
            self.msg_label.setText('请先填写人员姓名。')
            return
        if self._nested_policy and subject == self._nested_subject:
            self.msg_label.setStyleSheet('font-size:12px; color:#e6b450;')
            self.msg_label.setText('该人员当前为嵌套组合策略，终端管理台不支持修改；请到 Web 管理后台修改。')
            return
        factors = [r['key'] for r in self._factor_rows if r['cb'].isChecked()]
        rule = 'all' if self.rule_all.isChecked() else 'any'
        try:
            self.policy_store.save(
                subject, factors, rule=rule, enabled=True,
                updated_by='terminal_admin',
                enforce_enrolled=self.enforce_check.isChecked(),
            )
            self._changed = True
            self.msg_label.setStyleSheet('color:#4cd137; font-size:13px;')
            self.msg_label.setText(f'✔ 已保存「{subject}」的认证策略：{("全部通过" if rule == "all" else "任一通过")} {factors}')
            self.load_subject(subject)
        except Exception as exc:
            self.msg_label.setStyleSheet('color:#ff6b6b; font-size:13px;')
            self.msg_label.setText(f'保存失败：{exc}')

    def _delete(self) -> None:
        subject = self.subject_combo.currentText().strip()
        if not subject:
            self.msg_label.setText('请先填写人员姓名。')
            return
        self.policy_store.delete(subject)
        self._changed = True
        self.load_subject(subject)
        self.msg_label.setStyleSheet('color:#4cd137; font-size:13px;')
        self.msg_label.setText(f'✔ 已删除「{subject}」的专属策略，恢复默认人脸单因子。')


class MfaSessionDialog(QDialog):
    """主屏多因子会话弹窗：分步采集、通过项锁存、失败项可单独重试、超时自动取消。

    - 使用非嵌套事件循环（``open()`` + ``WindowModal``），不阻塞主窗口时钟与退出清理；
    - 声纹口令由终端本地 ``secrets`` 生成并显示，每次提交后立即换发新口令，防录音重放。
    """

    verified = Signal(object)

    def __init__(self, parent: QWidget, subject: str, service: Any, store: Any,
                 config: Any, pre_results: Optional[Dict[str, Dict[str, Any]]] = None,
                 timeout_sec: float = 90.0,
                 face_frame_provider: Any = None) -> None:
        super().__init__(parent)
        self.subject = str(subject)
        self.service = service
        self.store = store
        self.config = config
        self._face_frame_provider = face_frame_provider
        self.policy = PolicyStore(store).effective(self.subject)
        self._policy_factors = [str(k) for k in (self.policy.get('factors') or []) if str(k) in FACTOR_MAP]
        try:
            self._policy_expr = policy_expr(self.policy) if self.policy.get('configured') else None
        except Exception:
            self._policy_expr = None
        self._passed: Dict[str, Dict[str, Any]] = {
            k: dict(v) for k, v in (pre_results or {}).items()
            if k in self._policy_factors and k != 'voiceprint'
            and isinstance(v, dict) and v.get('passed')
        }
        self._last_results: Dict[str, Dict[str, Any]] = {}
        self._challenge_digits = ''
        self._deadline = time.monotonic() + max(20.0, float(timeout_sec))
        self._finished_clean = False

        self.setWindowTitle(f'多因子核验 · {self.subject}')
        self.setWindowFlags(Qt.Window | Qt.WindowStaysOnTopHint | Qt.WindowCloseButtonHint)
        self.setWindowModality(Qt.WindowModal)
        self.resize(860, min(700, max(480, parent.height() - 80 if parent else 640)))

        theme = THEME_MANAGER.current
        self.setStyleSheet(
            f'QDialog {{ background: {theme.bg}; color: {theme.text}; }}'
            f' QLabel {{ color: {theme.text}; }}'
            f' QPushButton {{ background: {theme.surface_2}; color: {theme.text}; border: 1px solid {theme.border};'
            f' border-radius: 8px; padding: 7px 14px; font-size: 13px; }}'
            f' QPushButton#PrimaryMfaBtn {{ background: {theme.accent}; color: #061018; font-weight: 700; border: none; }}')

        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(12)

        head = QHBoxLayout()
        title = QLabel(f'{self.subject} · 多因子核验')
        title.setStyleSheet('font-size:22px; font-weight:800;')
        head.addWidget(title)
        head.addStretch(1)
        expr_text = describe_expr(self._policy_expr) if self._policy_expr is not None else ''
        rule_txt = ('组合规则：' + expr_text) if expr_text else (
            '全部因子通过' if self.policy.get('rule', 'all') == 'all' else '任一因子通过')
        rlabel = QLabel(f'规则：{rule_txt}')
        rlabel.setWordWrap(True)
        rlabel.setStyleSheet('font-size:13px; color:#8fa2c8;')
        head.addWidget(rlabel)
        self.time_label = QLabel('')
        self.time_label.setStyleSheet('font-size:14px; font-weight:700; color:#e6b450; margin-left:14px;')
        head.addWidget(self.time_label)
        outer.addLayout(head)

        if expr_text:
            rule_desc = f'请完成组合规则：{expr_text}。已通过的因子无需重复，条件满足后自动放行。'
        elif self.policy.get('rule', 'all') == 'all':
            rule_desc = '依次完成下方标注「待核验」的因子，全部通过后自动放行；已通过的因子无需重复。'
        else:
            rule_desc = '完成下方任意一个「待核验」因子通过即可立即放行。'
        dlabel = QLabel(rule_desc)
        dlabel.setWordWrap(True)
        dlabel.setStyleSheet('color:#a8b6d3; font-size:13px;')
        outer.addWidget(dlabel)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body_w = QWidget(scroll)
        self.cards_lay = QVBoxLayout(body_w)
        self.cards_lay.setContentsMargins(0, 0, 4, 0)
        self.cards_lay.setSpacing(10)
        scroll.setWidget(body_w)
        outer.addWidget(scroll, 1)

        self._card_widgets: Dict[str, Dict[str, Any]] = {}
        self._build_factor_cards()

        self.msg_label = QLabel('请开始核验')
        self.msg_label.setWordWrap(True)
        self.msg_label.setStyleSheet('font-size:14px; color:#9fb0d0;')
        if self.policy.get('expr') is not None or self._policy_expr is not None:
            err_expr = self.policy.get('expr') if self.policy.get('expr') is not None else self._policy_expr
            self._policy_struct_errors = PolicyStore(self.store).validate(
                enforce_live_drivers=False, expr=err_expr)
        else:
            rule_val = self.policy.get('rule') if self.policy.get('rule') in ('all', 'any') else 'all'
            self._policy_struct_errors = PolicyStore(self.store).validate(
                list(self._policy_factors), rule=rule_val, enforce_live_drivers=False)
        if self._policy_struct_errors:
            self.msg_label.setText(
                '当前认证策略包含已禁用组合，系统已按安全底线拒绝执行：'
                + '；'.join(self._policy_struct_errors)
                + '。请联系管理员在「认证因子配置」中重新保存策略。')
            self.msg_label.setStyleSheet('font-size:14px; color:#ff6b6b; font-weight:600;')
        outer.addWidget(self.msg_label)

        foot = QHBoxLayout()
        foot.addStretch(1)
        cancel = QPushButton('取消核验')
        cancel.setMinimumHeight(38)
        cancel.clicked.connect(self.reject)
        foot.addWidget(cancel)
        outer.addLayout(foot)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(500)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start()
        self._refresh_cards()
        self._on_tick()
        # 若调用方传入的会话内已通过结果已满足策略（如 any 规则下人脸已通过），
        # 延后到下一轮事件循环自动放行，确保外部 finished/verified 信号已连接、且用户不会白等超时。
        if self._pre_results_satisfied():
            QTimer.singleShot(0, self._finish_pre_passed)

    def _pre_results_satisfied(self) -> bool:
        if not (self.policy.get('configured') and self.policy.get('enabled', True)):
            return False
        if not self._policy_factors:
            return False
        # 预通过结果走捷径前必须先过策略结构校验：自由声纹、可仅凭 NFC 满足的脏策略一律不自动放行
        if self._policy_struct_errors:
            return False
        if self._policy_expr is not None:
            return bool(eval_expr(self._policy_expr, lambda f: bool((self._passed.get(f) or {}).get('passed'))))
        rule = self.policy.get('rule') if self.policy.get('rule') in ('all', 'any') else 'all'
        if rule == 'any':
            return any(k in self._passed and self._passed[k].get('passed') for k in self._policy_factors)
        return all(k in self._passed and self._passed[k].get('passed') for k in self._policy_factors)

    def _finish_pre_passed(self) -> None:
        if self._finished_clean or not self._pre_results_satisfied():
            return
        order = flatten_factors(self._policy_expr) if self._policy_expr is not None else self._policy_factors
        passed_labels = ' + '.join(
            FACTOR_MAP.get(k, {}).get('label', k) for k in order
            if k in self._passed and self._passed[k].get('passed'))
        scores = [float(self._passed[k].get('score') or 0.0) for k in order
                  if k in self._passed and self._passed[k].get('passed')]
        avg_score = float(sum(scores) / len(scores)) if scores else 1.0
        self.msg_label.setText('✔ 本次会话已通过所需认证因子，直接放行')
        self._finished_clean = True
        self.verified.emit({'subject': self.subject, 'summary': passed_labels,
                            'score': avg_score, 'results': dict(self._passed)})
        self.accept()

    def _new_challenge(self) -> None:
        length = int(voice_settings(self.config).get('challenge_length', 6) or 6)
        self._challenge_digits = generate_challenge(length)
        w = self._card_widgets.get('voice_challenge')
        if w and w.get('digits_label') is not None:
            w['digits_label'].setText(' '.join(list(self._challenge_digits)))
        return self._challenge_digits

    def _build_factor_cards(self) -> None:
        for key in self._policy_factors:
            fdef = FACTOR_MAP.get(key, {'label': key})
            card = QFrame(self)
            card.setObjectName('MfaFactorCard')
            vb = QVBoxLayout(card)
            vb.setContentsMargins(16, 12, 16, 12)
            vb.setSpacing(8)
            top = QHBoxLayout()
            name_l = QLabel(fdef['label'])
            name_l.setStyleSheet('font-size:16px; font-weight:700;')
            st_l = QLabel('待核验')
            st_l.setStyleSheet('font-size:14px; font-weight:600;')
            top.addWidget(name_l)
            top.addStretch(1)
            top.addWidget(st_l)
            vb.addLayout(top)

            area = QWidget(card)
            av = QVBoxLayout(area)
            av.setContentsMargins(0, 0, 0, 0)
            av.setSpacing(6)
            ref: Dict[str, Any] = {'card': card, 'status': st_l, 'area': area}

            if key == 'signature':
                sc = SignatureCaptureWidget(area, multi_collect=False)
                sc.pad.setMinimumHeight(150)
                av.addWidget(sc)
                row = QHBoxLayout()
                b_submit = QPushButton('提交签名核验')
                b_submit.setObjectName('PrimaryMfaBtn')
                b_submit.clicked.connect(lambda _=False, k=key, s=sc: self._submit_signature(k, s))
                row.addStretch(1)
                row.addWidget(b_submit)
                av.addLayout(row)
                ref['submit_btns'] = [b_submit]
            elif key == 'nfc':
                hint = QLabel('普通 NFC 卡可直接用读卡器/键盘刷卡提交；若绑定的是扇区密钥加密卡，请点击下方「加密卡感应核验」用本机 PC/SC 或 PN532 读卡器读取卡内密钥（仅刷卡号不会放行）。')
                hint.setWordWrap(True)
                hint.setStyleSheet('color:#9fb0d0; font-size:12px;')
                av.addWidget(hint)
                nc = NfcCaptureWidget(area, mode='verify', show_label=False, config_manager=self.config)
                nc.cardConfirmed.connect(lambda u, k=key: self._submit_nfc_uid(k, u))
                nc.sectorSecretReady.connect(lambda u, s, k=key: self._submit_nfc_sector(k, u, s))
                av.addWidget(nc)
                ref['nfc_panel'] = nc
                ref['submit_btns'] = []
            elif key == 'voice_challenge':
                digits_l = QLabel('')
                digits_l.setStyleSheet('font-size:32px; font-weight:800; letter-spacing:8px; color:#5fd3ff;')
                digits_l.setAlignment(Qt.AlignCenter)
                av.addWidget(digits_l)
                ref['digits_label'] = digits_l
                hint = QLabel('请对着本机麦克风完整朗读上方随机数字口令。每次提交后口令自动换发，防录音重放。')
                hint.setWordWrap(True)
                hint.setStyleSheet('color:#9fb0d0; font-size:12px;')
                av.addWidget(hint)
                vc = VoiceCapturePanel(area, default_seconds=5)
                av.addWidget(vc)
                b_new = QPushButton('换一组口令（重新朗读）')
                b_new.clicked.connect(self._new_challenge)
                row = QHBoxLayout()
                row.addWidget(b_new)
                row.addStretch(1)
                b_submit = QPushButton('提交声纹口令核验')
                b_submit.setObjectName('PrimaryMfaBtn')
                b_submit.clicked.connect(lambda _=False, k=key, p=vc: self._submit_voice(k, p))
                row.addWidget(b_submit)
                av.addLayout(row)
                ref['voice_panel'] = vc
                ref['submit_btns'] = [b_submit]
            elif key == 'voiceprint':
                # 纵深防御：即使历史脏策略里残留 voiceprint，核验界面也不提供自由朗读采集入口
                hint = QLabel('自由朗读声纹已禁止用于认证，仅支持「声纹·数字口令挑战」（voice_challenge）。'
                              '请联系管理员在认证因子配置中移除并重新保存策略。')
                hint.setWordWrap(True)
                hint.setStyleSheet('color:#ff6b6b; font-size:12px; font-weight:600;')
                av.addWidget(hint)
                ref['submit_btns'] = []
            elif key == 'face':
                hint = QLabel('点击下方按钮采集当前主摄像头画面进行人脸 1:1 核验（正常主屏刷脸进入时已自动通过本项）。')
                hint.setWordWrap(True)
                hint.setStyleSheet('color:#9fb0d0; font-size:12px;')
                av.addWidget(hint)
                row = QHBoxLayout()
                row.addStretch(1)
                b_submit = QPushButton('拍摄当前画面核验人脸')
                b_submit.setObjectName('PrimaryMfaBtn')
                b_submit.clicked.connect(lambda _=False, k=key: self._submit_face(k))
                row.addWidget(b_submit)
                av.addLayout(row)
                ref['submit_btns'] = [b_submit]
            elif key == 'fingerprint':
                hint = QLabel('请点击下方「按压采集指纹」，把任意一根已录入的手指按在 ZKTeco Live 20R 采集器上，'
                              '再点「提交指纹核验」（采集 500dpi 灰度图，与本人已录入的多根手指模板逐一 1:1 比对，取最高分）。')
                hint.setWordWrap(True)
                hint.setStyleSheet('color:#9fb0d0; font-size:12px;')
                av.addWidget(hint)
                fpp = FingerprintCapturePanel(area, timeout=15.0)
                av.addWidget(fpp)
                row = QHBoxLayout()
                row.addStretch(1)
                b_submit = QPushButton('提交指纹核验')
                b_submit.setObjectName('PrimaryMfaBtn')
                b_submit.clicked.connect(lambda _=False, k=key, p=fpp: self._submit_fingerprint(k, p))
                row.addWidget(b_submit)
                av.addLayout(row)
                ref['fp_panel'] = fpp
                ref['submit_btns'] = [b_submit]
            else:
                hint = QLabel('该硬件因子需由对应外接模组采集；若未接入模组且规则为 all，本项不会自动放行。')
                hint.setWordWrap(True)
                hint.setStyleSheet('color:#e6b450; font-size:12px;')
                av.addWidget(hint)
                ref['submit_btns'] = []

            vb.addWidget(area)
            self.cards_lay.addWidget(card)
            self._card_widgets[key] = ref

        if 'voice_challenge' in self._card_widgets:
            self._new_challenge()

    def _submit_signature(self, key: str, sc: SignatureCaptureWidget) -> None:
        if not sc.pad.has_ink or sc.pad.point_count < 8:
            self.msg_label.setText('请先在签名板完整签名（笔迹过少无法核验）。')
            return
        sample, _ = signature_sample_from_pad(sc.pad)
        sc.pad.clear()
        self._evaluate_one(key, sample)

    def _submit_nfc_uid(self, key: str, uid_hex: str) -> None:
        uid = str(uid_hex or '').strip()
        if not uid or key in self._passed:
            return
        self._evaluate_one(key, BioSample('nfc', {'uid': uid}))

    def _submit_nfc_sector(self, key: str, uid_hex: str, card_secret: Any) -> None:
        uid = str(uid_hex or '').strip()
        sec = card_secret if isinstance(card_secret, (bytes, bytearray)) else None
        try:
            if not uid or key in self._passed or not sec:
                return
            self._evaluate_one(key, BioSample('nfc', {'uid': uid}), nfc_live_secret=bytes(sec))
        finally:
            sec = None

    def _submit_voice(self, key: str, vc: VoiceCapturePanel) -> None:
        if not cached_mic_probe(ttl=1.0).get('ok'):
            vc._set_status('当前未检测到麦克风硬件，边缘端声纹核验仅支持麦克风现场实采。', 'error')
            return
        wav = vc.wav_bytes
        if not wav:
            vc._set_status('请先使用本机麦克风现场录音。', 'error')
            return
        try:
            from biometrics.engines.audio_utils import read_wav
            audio, sr = read_wav(wav)
        except Exception as exc:
            vc._set_status(f'音频读取失败：{exc}', 'error')
            return
        digits = self._challenge_digits if key == 'voice_challenge' else None
        self._evaluate_one(key, BioSample.audio(audio, sr), digits=digits)

    def _submit_face(self, key: str) -> None:
        frame = None
        if callable(self._face_frame_provider):
            try:
                frame = self._face_frame_provider()
            except Exception:
                frame = None
        if frame is None or getattr(frame, 'size', 0) == 0:
            self.msg_label.setText('主摄像头当前无画面（若摄像头已交给管理台，请先返回识别界面再刷脸）。')
            return
        self._evaluate_one(key, BioSample.image(np.asarray(frame).copy()))

    def _submit_fingerprint(self, key: str, panel: 'FingerprintCapturePanel') -> None:
        img = panel.image
        if img is None or getattr(img, 'size', 0) == 0:
            self.msg_label.setText('请先点击「按压采集指纹」并把手指按在采集器上完成采集，再提交核验。')
            return
        _meta = {}
        if getattr(panel, 'sdk_template_b64', ''):
            _meta['sdk_template_b64'] = panel.sdk_template_b64
        self._evaluate_one(key, BioSample.image(np.asarray(img).copy(), **_meta))

    def _evaluate_one(self, key: str, sample: BioSample, digits: Optional[str] = None,
                      nfc_live_secret: Optional[bytes] = None) -> Dict[str, Any]:
        try:
            _dev_ctx = getattr(self, '_local_dev_ctx', None)
            if _dev_ctx is None:
                try:
                    from biometrics.device_scope import local_device_context
                    _dev_ctx = local_device_context(
                        self.config, getattr(self.store, 'db_path', None))
                except Exception:
                    _dev_ctx = ('', {})
                self._local_dev_ctx = _dev_ctx
            out = evaluate_factors(
                self.service, self.store, self.subject, {key: sample},
                policy=self.policy, challenge_digits=digits,
                config_manager=self.config, require_face_liveness=None,
                pre_results=self._passed, nfc_live_secret=nfc_live_secret,
                device_id=_dev_ctx[0] or None, device_aliases=_dev_ctx[1],
            )
        except Exception as exc:
            self.msg_label.setText(f'核验异常：{exc}')
            return {'passed': False, 'results': {}, 'missing': [key], 'error': str(exc)}
        for k, r in (out.get('results') or {}).items():
            self._last_results[k] = r
            if r.get('passed'):
                self.passed_update(k, r)
        # 每次声纹挑战尝试后立刻换发新口令（一次性使用，重放旧录音不再匹配屏幕口令）
        if key == 'voice_challenge':
            self._new_challenge()
        self._refresh_cards()

        if out.get('passed'):
            passed_labels = ' + '.join(
                FACTOR_MAP.get(k, {}).get('label', k) for k in self._policy_factors
                if k in self._passed and self._passed[k].get('passed'))
            scores = [float(self._passed[k].get('score') or 0.0) for k in self._policy_factors
                      if k in self._passed and self._passed[k].get('passed')]
            avg_score = float(sum(scores) / len(scores)) if scores else 1.0
            self.msg_label.setText('✔ 多因子核验通过，正在放行…')
            self._finished_clean = True
            self.verified.emit({'subject': self.subject, 'summary': passed_labels,
                                'score': avg_score, 'results': dict(self._passed)})
            self.accept()
        else:
            labels = FACTOR_MAP.get(key, {}).get('label', key)
            r = (out.get('results') or {}).get(key, {})
            if r.get('passed'):
                rem_txt = ''
                if self._policy_expr is not None:
                    try:
                        rem_txt = options_hint(out.get('remaining_options') or [])
                    except Exception:
                        rem_txt = ''
                if not rem_txt:
                    rem_txt = '、'.join(FACTOR_MAP.get(m, {}).get('label', m) for m in (out.get('missing') or []))
                self.msg_label.setText(f'✔ {labels} 已通过' + (f'；还需完成：{rem_txt}' if rem_txt else '；请继续完成其余因子'))
            else:
                tail = '（已换发新口令，请按上方新数字重读）' if key == 'voice_challenge' else '（可直接在该项下方重新采集重试）'
                self.msg_label.setText(f"✘ {labels} 未通过：{r.get('reason') or '请重试'}{tail}")
        return out

    def passed_update(self, key: str, result: Dict[str, Any]) -> None:
        item = dict(result)
        item['passed'] = True
        item['state'] = 'pass'
        self._passed[key] = item

    def _refresh_cards(self) -> None:
        theme = THEME_MANAGER.current
        for key, ref in self._card_widgets.items():
            passed = key in self._passed
            ref['area'].setVisible(not passed)
            if passed:
                score = self._passed[key].get('score')
                extra = f'（得分 {float(score):.3f}）' if score else ''
                ref['status'].setText(f'✔ 已通过{extra}')
                ref['status'].setStyleSheet('font-size:14px; font-weight:700; color:#4cd137;')
                ref['card'].setStyleSheet('QFrame#MfaFactorCard { border: 1px solid rgba(76,209,55,0.45); border-radius: 12px; }')
            else:
                lr = self._last_results.get(key) or {}
                if lr and not lr.get('passed'):
                    ref['status'].setText('✘ 上次未通过，可重试')
                    ref['status'].setStyleSheet('font-size:14px; font-weight:600; color:#ff6b6b;')
                else:
                    ref['status'].setText('○ 待核验')
                    ref['status'].setStyleSheet('font-size:14px; font-weight:600; color:#e6b450;')
                ref['card'].setStyleSheet(
                    f'QFrame#MfaFactorCard {{ border: 1px solid {theme.border}; border-radius: 12px; }}')

    def _on_tick(self) -> None:
        remain = int(max(0, round(self._deadline - time.monotonic())))
        self.time_label.setText(f'剩余 {remain // 60:02d}:{remain % 60:02d}')
        if remain <= 0 and not self._finished_clean:
            self._finished_clean = True
            self.msg_label.setText('核验超时，已自动取消')
            self.reject()

    def closeEvent(self, event) -> None:
        self._cleanup_panels()
        super().closeEvent(event)

    def reject(self) -> None:
        self._cleanup_panels()
        super().reject()

    def accept(self) -> None:
        self._cleanup_panels()
        super().accept()

    def _cleanup_panels(self) -> None:
        if getattr(self, '_panels_cleaned', False):
            return
        self._panels_cleaned = True
        if hasattr(self, '_tick_timer'):
            self._tick_timer.stop()
        for ref in getattr(self, '_card_widgets', {}).values():
            vc = ref.get('voice_panel')
            if vc is not None:
                vc.cleanup()
            nc = ref.get('nfc_panel')
            if nc is not None:
                nc.cleanup()
            fpp = ref.get('fp_panel')
            if fpp is not None:
                fpp.cleanup()
