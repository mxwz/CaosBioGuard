"""边缘端重新录入覆盖旧模板测试（质量分相同/略低时也允许用户明确更新）。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import numpy as np

from biometrics import BioTemplate, BioTemplateStore


def _store(tmp: Path):
    class _Cfg:
        def get_encryption_key(self):
            return os.environ.get('CAOS_ENCRYPTION_KEY', '')

    return BioTemplateStore(str(tmp / 'biometrics.db'), config_manager=_Cfg())


def test_explicit_reenroll_replaces_equal_or_lower_quality_template():
    with tempfile.TemporaryDirectory() as td:
        store = _store(Path(td))
        subject = '张三'
        backend = 'model:right_index'
        old = BioTemplate('fingerprint', arrays={'minutiae': np.ones((4, 2), dtype=np.float32)},
                          quality=0.96, meta={'finger_slot': 'right_index'})
        store.save(subject, old, device_id='EDGE-01', backend=backend)
        old_bytes = store.get_entry(subject, 'fingerprint', device_id='EDGE-01', backend=backend).template.encode()

        # 默认质量择优：0.95 低于 0.96 会被拒（保留旧行为用于非显式/批量路径）
        lower = BioTemplate('fingerprint', arrays={'minutiae': np.zeros((4, 2), dtype=np.float32)},
                            quality=0.95, meta={'finger_slot': 'right_index'})
        assert store.save(subject, lower, device_id='EDGE-01', backend=backend,
                          replace_lower_quality=True) is False
        assert store.get_entry(subject, 'fingerprint', device_id='EDGE-01', backend=backend).template.encode() == old_bytes

        # 管理台明确重新录入（replace_lower_quality=False）：同分或略低也必须覆盖旧模板
        newer = BioTemplate('fingerprint', arrays={'minutiae': np.full((4, 2), 2, dtype=np.float32)},
                            quality=0.95, meta={'finger_slot': 'right_index'})
        assert store.save(subject, newer, device_id='EDGE-01', backend=backend,
                          replace_lower_quality=False) is True
        entry = store.get_entry(subject, 'fingerprint', device_id='EDGE-01', backend=backend)
        assert entry is not None
        assert abs(float(entry.quality) - 0.95) < 1e-9
        assert entry.template.encode() != old_bytes
        assert entry.template.arrays['minutiae'][0, 0] == 2.0

        # 质量相同的再次录入同样覆盖（避免“两次都是 100 质量”仍被拦截）
        same = BioTemplate('fingerprint', arrays={'minutiae': np.full((4, 2), 3, dtype=np.float32)},
                           quality=0.95, meta={'finger_slot': 'right_index'})
        assert store.save(subject, same, device_id='EDGE-01', backend=backend,
                          replace_lower_quality=False) is True
        assert store.get_entry(subject, 'fingerprint', device_id='EDGE-01', backend=backend).template.arrays['minutiae'][0, 0] == 3.0
