"""终端管理台「指纹采集器」探测线程：把可能阻塞的硬件探测放到后台。"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal


class FingerprintProbeWorker(QThread):
    probed = Signal(object)

    def __init__(self, parent=None, *, force: bool = True) -> None:
        super().__init__(parent)
        self.force = bool(force)

    def run(self) -> None:  # noqa: D401
        try:
            from biometrics.fingerprint_collectors import registry
            snap = registry.snapshot(force=self.force)
            snap = dict(snap)
            snap['ok'] = True
        except Exception as exc:  # noqa: BLE001
            snap = {'ok': False, 'error': str(exc)}
        self.probed.emit(snap)
