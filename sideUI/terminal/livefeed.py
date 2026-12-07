"""把主视频流按低帧率落一份 JPEG 快照，供同机 Web 后台（边缘单元）只读转发给云端。

为什么走文件而不是开接口：终端 UI 和 Web 后台是两个进程，而且摄像头设备已经被
终端独占着跑识别。后台若为了"远程预览"再打开一路设备，会抢掉视频流、识别当场中断。
所以由终端把当前机位的帧缩到 480px、按 0.8s 左右的间隔写进 ``dd/live/active.jpg``，
后台只读这个文件——云端看到的就是识别正在用的那一路画面。

写盘用"临时文件 + os.replace"，读的一方永远不会读到半张图。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / 'dd' / 'live'
SHOT_PATH = LIVE_DIR / 'active.jpg'
META_PATH = LIVE_DIR / 'active.json'
# 云端「应用机位」的进程间通道：Web 后台写命令 → 终端轮询执行 → 写回执
CMD_PATH = LIVE_DIR / 'camera_command.json'
ACK_PATH = LIVE_DIR / 'camera_ack.json'


class LiveSnapshot:
    """低帧率快照发生器；异常一律吞掉，绝不影响识别主链路。"""

    def __init__(self, backend: str = 'usb', index: int = 0,
                 interval: float = 0.8, width: int = 480,
                 mode: str = 'live') -> None:
        self.backend = (backend or 'usb').lower()
        self.index = int(index)
        self.mode = 'demo' if mode == 'demo' else 'live'
        self.interval = float(interval)
        self.width = int(width)
        self._last = 0.0
        self._lock = threading.Lock()
        self._frames = 0

    def set_camera(self, backend: str, index: int) -> None:
        self.backend = (backend or 'usb').lower()
        self.index = int(index)
        self._last = 0.0

    def set_mode(self, mode: str) -> None:
        """切到演示模式时把上一张真实画面删掉，免得云端拿旧图当"正在采集"。"""
        new = 'demo' if str(mode) == 'demo' else 'live'
        if new == 'demo' and self.mode != 'demo':
            try:
                SHOT_PATH.unlink(missing_ok=True)
            except Exception:
                pass
        self.mode = new

    def _write_meta(self, now: float, width: int = 0) -> None:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        self._write_atomic(META_PATH, json.dumps({
            'backend': self.backend, 'index': self.index, 'mode': self.mode,
            'width': int(width), 'frames': self._frames,
            'ts': round(now, 3),
            'describe': ('演示动画' if self.mode == 'demo'
                         else f'{self.backend.upper()} #{self.index}'),
        }, ensure_ascii=False).encode('utf-8'))

    def announce(self) -> None:
        """只写状态不写图：演示模式没有真实画面，但云端需要知道"现在是演示"。"""
        try:
            self._write_meta(time.time())
        except Exception:
            pass

    def _write_atomic(self, path: Path, data: bytes) -> None:
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def publish(self, frame: Any) -> None:
        if self.mode == 'demo':
            return
        now = time.time()
        if now - self._last < self.interval:
            return
        with self._lock:
            if now - self._last < self.interval:
                return
            self._last = now
        try:
            import cv2
            height, width = frame.shape[:2]
            if width > self.width:
                ratio = self.width / float(width)
                frame = cv2.resize(frame, (self.width, max(1, int(height * ratio))),
                                   interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode('.jpg', frame,
                                   [int(cv2.IMWRITE_JPEG_QUALITY), 75])
            if not ok:
                return
            LIVE_DIR.mkdir(parents=True, exist_ok=True)
            self._write_atomic(SHOT_PATH, buf.tobytes())
            self._frames += 1
            self._write_meta(now, int(frame.shape[1]))
        except Exception:
            pass

    def clear(self) -> None:
        """退出时删掉快照，避免云端看到一张早就停住的旧画面还以为在线。"""
        for path in (SHOT_PATH, META_PATH):
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass


def load_meta() -> Optional[dict]:
    try:
        data = json.loads(META_PATH.read_text(encoding='utf-8'))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def poll_command(last_id: str = '', max_age: float = 20.0) -> Optional[dict]:
    """读云端下发的机位切换命令；过期或已执行过的直接丢掉。"""
    try:
        data = json.loads(CMD_PATH.read_text(encoding='utf-8'))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    cmd_id = str(data.get('id') or '')
    if not cmd_id or cmd_id == last_id:
        return None
    try:
        if time.time() - float(data.get('ts', 0)) > max_age:
            return None
    except (TypeError, ValueError):
        return None
    return data


def write_ack(cmd_id: str, ok: bool, message: str,
              backend: str = '', index: int = 0) -> None:
    """回执给 Web 后台；写失败也不影响终端本身。"""
    try:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        payload = {'id': str(cmd_id), 'ok': bool(ok), 'message': str(message),
                   'backend': str(backend), 'index': int(index),
                   'ts': round(time.time(), 3)}
        tmp = ACK_PATH.with_name(ACK_PATH.name + '.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, ACK_PATH)
    except Exception:
        pass


def read_ack() -> Optional[dict]:
    try:
        data = json.loads(ACK_PATH.read_text(encoding='utf-8'))
    except Exception:
        return None
    return data if isinstance(data, dict) else None
