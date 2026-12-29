"""Qt 边缘端 NFC 扇区密钥加密交互测试（offscreen，不访问真实读卡器、不写真实 dd）。

重点核验：
1. 卡内随机密钥 card_secret 仅通过进程内 Qt 信号 / ``evaluate_factors`` 关键字参数传递，
   绝不进入 ``BioSample`` 载荷、文本提示、日志或 HTML/JSON 字段；
2. 读卡/写卡按钮状态门闩、关闭面板后不再触发回调 UI、写卡期间切换人员不串号；
3. 因子核验抛异常时不出现 ``UnboundLocalError``。
"""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

from biometrics import BioTemplateStore
from biometrics.capture_store import CaptureRepository
from biometrics import BioSample
from sideUI.terminal import mfa_widgets as mw

SECRET = bytes(range(0xA0, 0xB0))
UID_HEX = '04A1B2C3'


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _destroy(widget) -> None:
    try:
        if hasattr(widget, 'cleanup'):
            widget.cleanup()
    except Exception:
        pass
    try:
        widget.close()
        widget.deleteLater()
    except Exception:
        pass
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv('CAOS_NFC_SECTOR_KEY', raising=False)

    class CM:
        def __init__(self):
            self.sections = {'NFC': {'sector_key_hex': '001122334455', 'sector': '1', 'block': '5'},
                             'Kiosk': {'device_id': 'EDGE-QT-TEST'}}

        def get(self, s, k, default=None):
            return self.sections.get(s, {}).get(k, default)

        def set_section(self, s, values):
            self.sections.setdefault(s, {}).update(values)

        def get_encryption_key(self):
            return os.environ.get('CAOS_ENCRYPTION_KEY')

    cm = CM()
    db_path = str(tmp_path / 'dd' / 'biometrics.db')
    store = BioTemplateStore(db_path, config_manager=cm)
    cap_repo = CaptureRepository(str(tmp_path / 'dd' / 'capture_versions.db'), config_manager=cm)
    console = SimpleNamespace(
        config=cm,
        repo=SimpleNamespace(names=lambda: ['张三', '李四'], bio_store=store, capture_repo=cap_repo),
    )
    monkeypatch.setattr(mw, 'cached_mic_probe', lambda *a, **kw: {'ok': False, 'detail': 'test-no-mic'})
    monkeypatch.setattr(mw.nfc_mod, 'list_nfc_cards', lambda _st, subj: (
        [{'label': '门禁卡', 'masked_uid': '****12C3', 'uid_len': 4, 'device_id': 'nfc_1',
          'security_mode': 'sector_hmac'}] if subj == '张三' else []))
    return SimpleNamespace(cm=cm, store=store, cap_repo=cap_repo, console=console)


def test_nfc_capture_widget_sector_button_and_secret_signal(qapp, env, monkeypatch):
    w_verify = mw.NfcCaptureWidget(mode='verify', config_manager=env.cm)
    w_enroll = mw.NfcCaptureWidget(mode='enroll', config_manager=env.cm)
    try:
        assert w_verify.sector_read_btn is not None and '加密卡' in w_verify.sector_read_btn.text()
        assert w_enroll.sector_read_btn is None

        seen = []
        w_verify.sectorSecretReady.connect(lambda uid, sec: seen.append((uid, sec)))
        holder = {}

        def fake_read(cm, timeout_sec=8.0):
            res = {'ok': True, 'uid': UID_HEX, 'card_secret': bytes(SECRET)}
            holder['dict'] = res
            return res

        monkeypatch.setattr(mw.nfc_crypto, 'read_live_card_secret', fake_read)
        w_verify._start_sector_read()
        assert w_verify._reading is True and not w_verify.read_btn.isEnabled()
        deadline = time.monotonic() + 3.0
        while not seen and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)

        assert seen == [(UID_HEX, SECRET)]
        assert w_verify._reading is False and w_verify.read_btn.isEnabled()
        assert 'card_secret' not in holder['dict']  # 已从结果字典剥离
        status_txt = w_verify.status_label.text() if hasattr(w_verify, 'status_label') else ''
        assert SECRET.hex() not in status_txt

        # 面板关闭后，迟到的密钥回调不得再发出核验信号
        seen.clear()
        w_verify.cleanup()
        w_verify._on_sector_read_done({'ok': True, 'uid': UID_HEX, 'card_secret': bytes(SECRET)})
        assert seen == []
    finally:
        _destroy(w_verify)
        _destroy(w_enroll)


def test_mfa_dialog_secret_only_via_kwarg_and_exception_safe(qapp, env, monkeypatch):
    captured = {}

    def fake_eval(service, store, subject, samples, **kwargs):
        captured['samples'] = samples
        captured['kwargs'] = kwargs
        return {'passed': False, 'results': {'nfc': {'passed': False, 'reason': '模拟未通过'}}, 'missing': ['nfc']}

    monkeypatch.setattr(mw, 'evaluate_factors', fake_eval)
    dlg = mw.MfaSessionDialog(None, subject='张三', service=object(), store=env.store,
                              config=env.cm, pre_results=None)
    try:
        dlg.policy = {'factors': ['nfc', 'signature'], 'rule': 'all', 'override': False}
        dlg._policy_factors = ['nfc', 'signature']
        out = dlg._submit_nfc_sector('nfc', UID_HEX, SECRET)
        assert isinstance(out, dict) or out is None
        smp = captured['samples']['nfc']
        assert isinstance(smp, BioSample) and smp.data['uid'] == UID_HEX
        # 关键安全断言：sample 与 HTTP/JSON 可见字段绝不含密钥，密钥只走进程内关键字参数
        assert 'card_secret' not in smp.data and '_card_secret' not in smp.data
        assert captured['kwargs'].get('nfc_live_secret') == SECRET
        assert 'card_secret' not in captured['kwargs']
        assert 'nfc' not in dlg._passed

        # 非 bytes 的伪造类型直接忽略，不进入核验
        before = dict(captured)
        dlg._submit_nfc_sector('nfc', UID_HEX, SECRET.hex())
        assert captured == before

        # 引擎抛异常：返回结构化失败字典而非 UnboundLocalError
        def boom(*a, **kw):
            raise RuntimeError('模拟核验引擎异常')

        monkeypatch.setattr(mw, 'evaluate_factors', boom)
        out2 = dlg._evaluate_one('nfc', BioSample('nfc', {'uid': UID_HEX}), nfc_live_secret=bytes(SECRET))
        assert out2['passed'] is False and '模拟核验引擎异常' in out2.get('error', '')
        assert '模拟核验引擎异常' in dlg.msg_label.text()
    finally:
        _destroy(dlg)


def test_feature_enroll_panel_sector_flow_and_subject_switch(qapp, env, monkeypatch):
    panel = mw.FeatureEnrollPanel(env.console, initial_subject='张三')
    try:
        assert panel.nfc_sector_opts.isHidden()
        panel.nfc_sector_mode_check.setChecked(True)
        QApplication.processEvents()
        assert not panel.nfc_sector_opts.isHidden()
        assert panel.nfc_bound_combo.count() == 1
        assert '加密卡' in panel.nfc_bound_combo.itemText(0)

        # 切到 NFC 页签并勾选加密绑定：点「录入」应路由到扇区写卡流程而非普通 UID 录入
        nfc_idx = panel.mod_combo.findData('nfc')
        assert nfc_idx >= 0
        panel.mod_combo.setCurrentIndex(nfc_idx)
        called = []
        monkeypatch.setattr(panel, '_submit_nfc_sector_bind', lambda: called.append(1))
        enroll_called = []
        monkeypatch.setattr(mw.nfc_mod, 'enroll_nfc_card', lambda *a, **kw: enroll_called.append(1))
        panel._submit()
        assert called == [1] and enroll_called == []

        # 写卡进行中：任何重复提交都被拒绝
        panel._sector_binding = True
        panel._submit()
        assert called == [1]

        # 写卡完成但用户已切到「李四」：按钮恢复、列表按李四刷新，但不把张三的结果盖到李四上下文
        panel.subject_combo.setCurrentText('李四')
        panel._set_result('李四的上下文提示', True)
        monkeypatch.setattr(panel, '_submit_nfc_sector_bind', panel.__class__._submit_nfc_sector_bind)
        panel._on_sector_bind_done({'ok': True, 'subject': '张三', 'text': '张三加密卡绑定成功'})
        assert panel._sector_binding is False
        assert panel.nfc_sector_bind_btn.isEnabled() and panel.submit_btn.isEnabled()
        assert panel.result_label.text() == '李四的上下文提示'
        assert panel.nfc_bound_combo.count() == 0

        # 同一人时正常显示结果；关闭后不再改 UI
        panel.subject_combo.setCurrentText('张三')
        panel._on_sector_bind_done({'ok': True, 'subject': '张三', 'text': '张三加密卡绑定成功'})
        assert '张三加密卡绑定成功' in panel.result_label.text()
        panel.cleanup()
        panel.result_label.setText('sentinel')
        panel._on_sector_bind_done({'ok': True, 'subject': '张三', 'text': '不应写入'})
        assert panel.result_label.text() == 'sentinel'
    finally:
        _destroy(panel)
