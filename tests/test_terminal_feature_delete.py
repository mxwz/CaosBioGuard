"""边缘管理台按单个特征删除测试。

覆盖：人脸、指纹按手指槽位、NFC 卡、签名/声纹分别独立删除，互不误删；
以及 FeatureDeletePanel 勾选某项后只删除该项。
"""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
import pytest

from biometrics import BioTemplate, BioTemplateStore, CaptureRepository
from sideUI.kiosk.data import SubjectRepository


def _make_repo(tmp: Path):
    class _Cfg:
        def get_encryption_key(self):
            return os.environ.get('CAOS_ENCRYPTION_KEY', '')

    cfg = _Cfg()
    store = BioTemplateStore(str(tmp / 'biometrics.db'), config_manager=cfg)
    capture = CaptureRepository(str(tmp / 'capture_versions.db'), config_manager=cfg)
    repo = object.__new__(SubjectRepository)
    repo.bio_store = store
    repo.capture_repo = capture
    repo._lock = threading.RLock()
    repo._faces = {}
    repo._faces_version = 0
    repo._faces_sig = None
    repo._scope_cache = {}
    repo.images_dir = tmp / 'face_images'
    repo.images_dir.mkdir(parents=True, exist_ok=True)
    return repo


def _seed_subject(repo: SubjectRepository, name: str = '张三') -> None:
    store = repo.bio_store
    emb = np.ones(8, dtype=np.float32)
    repo._faces[name] = emb
    store.save(name, BioTemplate('face', arrays={'embedding': emb}, quality=0.95), device_id='EDGE-01')
    for slot in ('right_index', 'left_thumb'):
        store.save(
            name,
            BioTemplate('fingerprint', arrays={'minutiae': np.zeros((4, 2), dtype=np.float32)},
                        quality=0.9, meta={'finger_slot': slot}),
            device_id='EDGE-01', backend=f'model:{slot}',
        )
    store.save(
        name,
        BioTemplate('nfc', arrays={'dummy': np.zeros(1, dtype=np.float32)}, quality=1.0,
                    meta={'label': '工牌卡', 'masked_uid': 'AB12****', 'uid_len': 4}),
        device_id='nfc_0123456789abcdef',
    )
    store.save(name, BioTemplate('signature', arrays={'x': np.zeros((3, 2), dtype=np.float32)}, quality=0.8),
               device_id='EDGE-01')
    store.save(name, BioTemplate('voiceprint', arrays={'v': np.zeros(4, dtype=np.float32)}, quality=0.8),
               device_id='EDGE-01')


def test_list_and_delete_single_features_keep_others():
    with tempfile.TemporaryDirectory() as td:
        repo = _make_repo(Path(td))
        _seed_subject(repo)
        items = repo.list_subject_features('张三')
        labels = {i['label'] for i in items}
        assert '人脸' in labels
        assert '指纹 · 右手食指' in labels and '指纹 · 左手拇指' in labels
        assert 'NFC 门禁卡 · 工牌卡' in labels
        assert '手写签名' in labels and '声纹' in labels
        assert len(items) == 6

        # 只删右手食指：左手拇指、人脸、NFC、签名、声纹都必须保留
        right = next(i for i in items if i.get('slot') == 'right_index')
        assert repo.delete_subject_feature('张三', right) == 1
        assert repo.embedding('张三') is not None
        mods = repo.bio_store.modalities_of('张三')
        assert mods.count('fingerprint') == 1
        assert 'face' in mods and 'nfc' in mods and 'signature' in mods and 'voiceprint' in mods
        assert len([i for i in repo.list_subject_features('张三') if i.get('kind') == 'fingerprint']) == 1

        # 只删 NFC：其他模态继续保留
        items = repo.list_subject_features('张三')
        nfc = next(i for i in items if i.get('kind') == 'nfc')
        assert repo.delete_subject_feature('张三', nfc) == 1
        mods = repo.bio_store.modalities_of('张三')
        assert 'nfc' not in mods
        assert {'face', 'fingerprint', 'signature', 'voiceprint'} <= set(mods)

        # 只删人脸：清人脸缓存与模板，不动其余多模态
        face = next(i for i in items if i.get('kind') == 'face')
        assert repo.delete_subject_feature('张三', face) == 1
        assert repo.embedding('张三') is None
        mods = repo.bio_store.modalities_of('张三')
        assert 'face' not in mods
        assert {'fingerprint', 'signature', 'voiceprint'} <= set(mods)

        # 最后逐项清掉：最终无残留
        for item in list(repo.list_subject_features('张三')):
            repo.delete_subject_feature('张三', item)
        assert repo.bio_store.modalities_of('张三') == []
        assert repo.list_subject_features('张三') == []


def test_feature_delete_panel_deletes_only_checked_item():
    from PySide6.QtWidgets import QApplication
    from sideUI.terminal.mfa_widgets import FeatureDeletePanel

    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as td:
        repo = _make_repo(Path(td))
        _seed_subject(repo)

        class _Console:
            pass

        console = _Console()
        console.repo = repo
        closed = []
        panel = FeatureDeletePanel(console, '张三')
        panel.closed.connect(lambda changed: closed.append(changed))
        assert len(panel._rows) == 6
        # 只勾选「指纹 · 左手拇指」
        for row in panel._rows:
            row['cb'].setChecked(row['item'].get('slot') == 'left_thumb')
        panel._delete_selected()
        app.processEvents()

        mods = repo.bio_store.modalities_of('张三')
        assert mods.count('fingerprint') == 1
        assert 'face' in mods and 'nfc' in mods and 'signature' in mods and 'voiceprint' in mods
        remaining = repo.list_subject_features('张三')
        assert any(i.get('slot') == 'right_index' for i in remaining)
        assert not any(i.get('slot') == 'left_thumb' for i in remaining)
        panel.closed.emit(panel._changed)
        assert closed == [True]
        panel.deleteLater()
        app.processEvents()
