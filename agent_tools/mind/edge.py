"""边缘节点语音接管执行器：消费云端通过同步命令下发的 mind.play / mind.live.*。

云端 ActionService 在 node 不是本机时把动作转换为 ``sync_commands``（设备归属校验 +
签名通道），边缘轮询线程把命令交给本执行器：本机 TTS 现场合成、控制音箱播放，
播放前快照音量/静音，播完或现场对话结束/超时后恢复原状。所有文本仍由云端现场生成，
边缘不保存固定话术；执行器只做校验、播放与恢复。
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from .actions import SystemVolume, check_speech_text
from .voice import SpeechService

logger = logging.getLogger('mind.edge')

EDGE_MIN_LIVE_SECONDS = 10
EDGE_MAX_LIVE_SECONDS = 600
EDGE_MAX_LIVE_TURNS = 10
EDGE_MAX_LISTEN_SECONDS = 8


def _default_mic_capture(seconds: float) -> Optional[bytes]:
    try:
        from biometrics.hardware import record_microphone
        return record_microphone(seconds, 16000)
    except Exception:  # noqa: BLE001
        return None


class EdgeMindExecutor:
    def __init__(self, speech: Any = None, volume: Any = None, *,
                 clock: Optional[Callable[[], float]] = None,
                 timer_factory: Optional[Callable[..., Any]] = None,
                 capture: Optional[Callable[[float], Optional[bytes]]] = None) -> None:
        self.speech = speech if speech is not None else SpeechService(None)
        self.volume = volume if volume is not None else SystemVolume()
        self._clock = clock or time.time
        self._timer_factory = timer_factory or threading.Timer
        self._capture = capture or _default_mic_capture
        self._lock = threading.RLock()
        self._live: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    @staticmethod
    def _parse(command: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        ctype = str((command or {}).get('type') or '').strip()
        payload = (command or {}).get('payload')
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return ctype, payload

    @staticmethod
    def _message(ok: bool, operation: str, detail: str = '', **extra: Any) -> str:
        body: Dict[str, Any] = {'ok': bool(ok), 'operation': operation, 'detail': detail}
        body.update(extra)
        return json.dumps(body, ensure_ascii=False, default=str)[:1900]

    @staticmethod
    def _validate_text(text: Any) -> Tuple[bool, str]:
        return check_speech_text(str(text or ''))

    def _snapshot(self) -> Dict[str, Any]:
        try:
            snap = self.volume.snapshot()
            return snap if isinstance(snap, dict) else {'supported': False}
        except Exception as exc:  # noqa: BLE001
            return {'supported': False, 'error': str(exc)[:120]}

    def _apply_loud(self, snap: Dict[str, Any], loud: bool) -> Dict[str, Any]:
        if not loud or not snap.get('supported'):
            return {'ok': True, 'skipped': True}
        info: Dict[str, Any] = {'ok': True}
        try:
            if snap.get('muted'):
                info['unmute'] = self.volume.set_muted(False)
            info['level'] = self.volume.set_level(100)
        except Exception as exc:  # noqa: BLE001
            info = {'ok': False, 'error': str(exc)[:120]}
        return info

    def _restore(self, snap: Dict[str, Any]) -> Dict[str, Any]:
        try:
            res = self.volume.restore(snap)
            return res if isinstance(res, dict) else {'ok': False, 'error': 'invalid restore result'}
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'error': str(exc)[:160]}

    # ------------------------------------------------------------------
    def handle(self, command: Dict[str, Any]) -> Tuple[bool, str]:
        ctype, payload = self._parse(command)
        if ctype == 'mind.play':
            return self._handle_play(payload)
        if ctype == 'mind.live.start':
            return self._handle_live_start(payload)
        if ctype == 'mind.live.turn':
            return self._handle_live_turn(payload)
        if ctype == 'mind.live.end':
            return self._handle_live_end(payload)
        if ctype == 'mind.live.listen':
            return self._handle_live_listen(payload)
        return False, self._message(False, ctype or 'unknown', '不支持的认知运行时命令')

    def _handle_live_listen(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        """边缘麦克风短时录音并回传 WAV（base64）；只在已开启的现场对话中允许。"""
        sid = str(payload.get('session_id') or '').strip()[:80]
        if not sid:
            return False, self._message(False, 'live.listen', '缺少 session_id')
        try:
            seconds = float(payload.get('seconds') or 4)
        except (TypeError, ValueError):
            seconds = 4.0
        seconds = max(1.0, min(float(EDGE_MAX_LISTEN_SECONDS), seconds))
        with self._lock:
            state = self._live.get(sid)
            if not state:
                return False, self._message(False, 'live.listen', '现场对话不存在或已结束')
            if self._clock() >= float(state.get('expires_at') or 0):
                return False, self._message(False, 'live.listen', '现场对话已超时结束')
            if state.get('listening'):
                return False, self._message(False, 'live.listen', '上一次现场录音尚未结束')
            state['listening'] = True
        try:
            audio = self._capture(seconds)
        except Exception as exc:  # noqa: BLE001
            logger.warning('边缘现场录音异常：%s', exc)
            audio = None
        finally:
            with self._lock:
                if state is not None:
                    state['listening'] = False
        with self._lock:
            if self._live.get(sid) is not state:
                return False, self._message(False, 'live.listen', '现场对话已结束，丢弃本次录音')
        if not audio or len(audio) < 44:
            return False, self._message(False, 'live.listen', '麦克风不可用或未录到有效声音')
        if len(audio) > 280000:
            return False, self._message(False, 'live.listen', '录音数据过大')
        body = {
            'ok': True, 'operation': 'live.listen', 'detail': '已采集现场音频',
            'audio_b64': base64.b64encode(bytes(audio)).decode('ascii'),
            'format': 'wav', 'seconds': seconds, 'bytes': len(audio),
        }
        return True, json.dumps(body, ensure_ascii=False, separators=(',', ':'))

    def _handle_play(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        ok, text = self._validate_text(payload.get('text'))
        if not ok:
            return False, self._message(False, 'play', text)
        with self._lock:
            if self._live:
                return False, self._message(False, 'play', '边缘正在现场对话，拒绝插入播报')
            snap = self._snapshot()
            loud = bool(payload.get('loud', True))
            applied = self._apply_loud(snap, loud)
            try:
                res = self.speech.speak(text)
            except Exception as exc:  # noqa: BLE001
                res = {'ok': False, 'error': str(exc)[:160]}
            finally:
                restore = self._restore(snap) if snap.get('supported') else {'skipped': True}
            if not res.get('ok'):
                return False, self._message(False, 'play', str(res.get('error') or '播放失败'),
                                           restore=restore, volume_applied=applied)
            return True, self._message(True, 'play', '已播放', engine=res.get('engine'),
                                       restore=restore, volume_applied=applied)

    def _handle_live_start(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        sid = str(payload.get('session_id') or '').strip()[:80]
        if not sid:
            return False, self._message(False, 'live.start', '缺少 session_id')
        ok, text = self._validate_text(payload.get('text'))
        if not ok:
            return False, self._message(False, 'live.start', text)
        try:
            max_seconds = float(payload.get('max_seconds') or 120)
        except (TypeError, ValueError):
            max_seconds = 120.0
        max_seconds = max(float(EDGE_MIN_LIVE_SECONDS), min(float(EDGE_MAX_LIVE_SECONDS), max_seconds))
        try:
            max_turns = int(payload.get('max_turns') or 4)
        except (TypeError, ValueError):
            max_turns = 4
        max_turns = max(1, min(EDGE_MAX_LIVE_TURNS, max_turns))
        with self._lock:
            if self._live:
                return False, self._message(False, 'live.start', '边缘已在现场对话中')
            snap = self._snapshot()
            loud = bool(payload.get('loud', True))
            applied = self._apply_loud(snap, loud)
            try:
                res = self.speech.speak(text)
            except Exception as exc:  # noqa: BLE001
                res = {'ok': False, 'error': str(exc)[:160]}
            if not res.get('ok'):
                restore = self._restore(snap) if snap.get('supported') else {'skipped': True}
                return False, self._message(False, 'live.start', str(res.get('error') or '播放失败'),
                                           restore=restore, volume_applied=applied)
            state: Dict[str, Any] = {
                'id': sid, 'snapshot': snap, 'loud': loud, 'started_at': self._clock(),
                'expires_at': self._clock() + max_seconds, 'max_seconds': max_seconds,
                'max_turns': max_turns, 'turns': 1, 'volume_applied': applied,
                'restore': None, 'timer': None,
            }
            timer = self._timer_factory(max_seconds + 2.0, self._on_live_timeout, args=(sid,))
            try:
                timer.daemon = True
            except Exception:  # noqa: BLE001
                pass
            state['timer'] = timer
            self._live[sid] = state
            timer.start()
            return True, self._message(True, 'live.start', '现场对话已开始', engine=res.get('engine'),
                                       expires_at=state['expires_at'], volume_applied=applied)

    def _handle_live_turn(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        sid = str(payload.get('session_id') or '').strip()[:80]
        ok, text = self._validate_text(payload.get('text'))
        if not ok:
            return False, self._message(False, 'live.turn', text)
        with self._lock:
            state = self._live.get(sid)
            if not state:
                return False, self._message(False, 'live.turn', '现场对话不存在或已结束')
            if self._clock() >= float(state.get('expires_at') or 0):
                restore = self._finish_locked(sid, 'timeout')[1]
                return False, self._message(False, 'live.turn', '现场对话已超时', restore=restore)
            if int(state.get('turns') or 0) >= int(state.get('max_turns') or 1):
                return False, self._message(False, 'live.turn', '已达到现场对话轮次上限')
            try:
                res = self.speech.speak(text)
            except Exception as exc:  # noqa: BLE001
                res = {'ok': False, 'error': str(exc)[:160]}
            if not res.get('ok'):
                return False, self._message(False, 'live.turn', str(res.get('error') or '播放失败'))
            state['turns'] = int(state.get('turns') or 0) + 1
            return True, self._message(True, 'live.turn', '已播放', engine=res.get('engine'),
                                       turns=state['turns'])

    def _handle_live_end(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        sid = str(payload.get('session_id') or '').strip()[:80]
        with self._lock:
            if sid not in self._live:
                return True, self._message(True, 'live.end', '现场对话已结束',
                                           restore={'skipped': True})
            _ok, restore = self._finish_locked(sid, 'ended')
            return bool(restore.get('ok') or restore.get('skipped')), self._message(
                True, 'live.end', '已结束并恢复音量' if restore.get('ok') or restore.get('skipped')
                else '已结束，但恢复音量失败', restore=restore)

    def _finish_locked(self, sid: str, reason: str) -> Tuple[bool, Dict[str, Any]]:
        state = self._live.pop(sid, None)
        if not state:
            return False, {'skipped': True}
        timer = state.get('timer')
        if timer is not None:
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001
                pass
        snap = state.get('snapshot') or {}
        restore = self._restore(snap) if snap.get('supported') else {'skipped': True}
        state['restore'] = restore
        state['ended_at'] = self._clock()
        state['end_reason'] = reason
        logger.info('边缘现场对话结束：%s（%s），音量恢复 %s', sid, reason, restore.get('ok'))
        return True, restore

    def _on_live_timeout(self, sid: str) -> None:
        with self._lock:
            if sid in self._live:
                self._finish_locked(sid, 'timeout')

    def active_sessions(self) -> int:
        with self._lock:
            return len(self._live)

    def shutdown(self) -> None:
        with self._lock:
            for sid in list(self._live.keys()):
                self._finish_locked(sid, 'shutdown')


_EDGE_EXECUTOR: Optional[EdgeMindExecutor] = None
_EDGE_EXECUTOR_LOCK = threading.Lock()


def get_edge_executor() -> EdgeMindExecutor:
    global _EDGE_EXECUTOR
    if _EDGE_EXECUTOR is None:
        with _EDGE_EXECUTOR_LOCK:
            if _EDGE_EXECUTOR is None:
                _EDGE_EXECUTOR = EdgeMindExecutor()
    return _EDGE_EXECUTOR
