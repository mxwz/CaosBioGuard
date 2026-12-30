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
    """低帧率快照发生器；编码与写盘在后台线程执行，异常一律吞掉，不影响识别主链路。"""

    META_INTERVAL = 4.0  # active.json 状态节流间隔（秒）；消费端新鲜度阈值为 12s

    def __init__(self, backend: str = 'usb', index: int = 0,
                 interval: float = 0.8, width: int = 480,
                 mode: str = 'live') -> None:
        self.backend = (backend or 'usb').lower()
        self.index = int(index)
        self.mode = 'demo' if mode == 'demo' else 'live'
        self.interval = float(interval)
        self.width = int(width)
        self._last = 0.0
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._frames = 0
        self._pending: Optional[tuple[Any, float, int]] = None
        self._epoch = 0
        self._closed = False
        self._writing = 0
        self._last_meta = 0.0
        self._meta_sig: Optional[tuple] = None
        self._worker = threading.Thread(
            target=self._run_worker, name='caos-live-snapshot', daemon=True)
        self._worker.start()

    def _run_worker(self) -> None:
        while True:
            with self._cond:
                while self._pending is None and not self._closed:
                    self._cond.wait(timeout=0.5)
                if self._pending is None and self._closed:
                    return
                small, ts, epoch = self._pending
                self._pending = None
                self._writing += 1
            try:
                import cv2
                ok, buf = cv2.imencode('.jpg', small,
                                       [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                if not ok:
                    continue
                data = buf.tobytes()
                # 编码完成后回到锁内二次校验：切 demo / clear / 换机位期间完成的旧帧一律丢弃
                with self._cond:
                    if epoch != self._epoch or self._closed or self.mode == 'demo':
                        continue
                    LIVE_DIR.mkdir(parents=True, exist_ok=True)
                    self._write_atomic(SHOT_PATH, data)
                    self._frames += 1
                    w = int(small.shape[1])
                    meta_sig = (self.backend, self.index, self.mode, w)
                    if (self._last_meta == 0.0
                            or ts - self._last_meta >= self.META_INTERVAL
                            or meta_sig != self._meta_sig):
                        self._write_meta(ts, w)
                        self._last_meta = time.time()
                        self._meta_sig = meta_sig
            except Exception:
                pass
            finally:
                with self._cond:
                    self._writing -= 1
                    self._cond.notify_all()

    def set_camera(self, backend: str, index: int) -> None:
        with self._cond:
            self.backend = (backend or 'usb').lower()
            self.index = int(index)
            self._last = 0.0
            self._epoch += 1
            self._pending = None
            self._meta_sig = None
        try:
            self._write_meta(time.time())
            self._last_meta = time.time()
        except Exception:
            pass

    def set_mode(self, mode: str) -> None:
        """切到演示模式时作废在途帧并删掉真实快照，杜绝旧图被当作正在采集。"""
        new = 'demo' if str(mode) == 'demo' else 'live'
        with self._cond:
            self.mode = new
            self._last = 0.0
            self._epoch += 1
            self._pending = None
            self._meta_sig = None
            if new == 'demo':
                try:
                    SHOT_PATH.unlink(missing_ok=True)
                except Exception:
                    pass
        try:
            self._write_meta(time.time())
            self._last_meta = time.time()
        except Exception:
            pass

    def _write_meta(self, now: float, width: int = 0) -> None:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        self._write_atomic(META_PATH, json.dumps({
            'backend': self.backend, 'index': self.index, 'mode': self.mode,
            'width': int(width), 'frames': self._frames,
            'ts': round(now, 3),
            'describe': ('演示动画' if self.mode == 'demo'
                         else f'{self.backend.upper()} #{self.index}'),
        }, ensure_ascii=False).encode('utf-8'))

    def announce(self, min_interval: float = 2.0) -> None:
        """只写状态不写图：演示模式没有真实画面，但云端需要知道"现在是演示"。

        默认 2 秒节流一次，供主循环/时钟定时调用：保证 ``active.json`` 的 ``ts``
        不会过了 12 秒新鲜期后被云端误判成"非演示的 live 无快照"。
        """
        with self._lock:
            if self._closed:
                return
            now = time.time()
            if self._last_meta and now - self._last_meta < float(min_interval):
                return
            try:
                self._write_meta(now)
                self._last_meta = now
            except Exception:
                pass

    def _write_atomic(self, path: Path, data: bytes) -> None:
        tmp = path.with_name(
            f'{path.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp')
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass

    def publish(self, frame: Any) -> None:
        if frame is None:
            return
        now = time.time()
        with self._cond:
            if self._closed or self.mode == 'demo':
                return
            if self._last and now - self._last < self.interval:
                return
            self._last = now
        # 锁外做轻量缩放（<1ms），同时拷贝出独立小图脱离相机缓冲复用，避免编码阻塞 GUI
        try:
            import cv2
            height, width = frame.shape[:2]
            small = frame
            if width > self.width:
                ratio = self.width / float(width)
                small = cv2.resize(frame, (self.width, max(1, int(height * ratio))),
                                   interpolation=cv2.INTER_AREA)
        except Exception:
            return
        with self._cond:
            if self._closed or self.mode == 'demo':
                return
            self._pending = (small, now, self._epoch)  # 单槽最新帧优先，自动丢弃过期积压
            self._cond.notify_all()

    def clear(self) -> None:
        """清空当前快照与待写帧（不停止后台 worker，切模式后仍可继续 publish）。"""
        with self._cond:
            self._epoch += 1
            self._pending = None
            self._last = 0.0
            self._last_meta = 0.0
            self._meta_sig = None
            for path in (SHOT_PATH, META_PATH):
                try:
                    path.unlink(missing_ok=True)
                except Exception:
                    pass

    def flush(self, timeout: float = 2.0) -> bool:
        """等待当前待写快照落盘完成（供自检、关机和测试确定性同步）。"""
        deadline = time.time() + float(timeout)
        with self._cond:
            while (self._pending is not None or self._writing > 0) and time.time() < deadline:
                self._cond.wait(timeout=min(0.05, max(0.001, deadline - time.time())))
            return self._pending is None and self._writing == 0

    def close(self) -> None:
        """停止后台写盘线程并清理快照文件。"""
        self.clear()
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        w = getattr(self, '_worker', None)
        if w is not None and w is not threading.current_thread():
            w.join(timeout=1.5)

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
        tmp = ACK_PATH.with_name(f'{ACK_PATH.name}.{os.getpid()}.{time.monotonic_ns()}.tmp')
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, ACK_PATH)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    except Exception:
        pass


def read_ack() -> Optional[dict]:
    try:
        data = json.loads(ACK_PATH.read_text(encoding='utf-8'))
    except Exception:
        return None
    return data if isinstance(data, dict) else None
