"""生成式表达层：把任意文本实时合成为语音，并控制本机扬声器播放。

**不保存任何固定话术模板或预设录音**——每次播放的都是调用时传入的文本现合成结果。
合成后端按优先级自动降级（由 ``SpeechService.synthesize`` 依次尝试）：
模型服务 TTS（OpenAI 兼容 ``/audio/speech``）→ espeak-ng/espeak → pyttsx3 → Windows SAPI。
播放链路：sounddevice → winsound（Windows）→ aplay（Linux/树莓派）。

本模块只负责「文本 → 音频 → 播放」的底层能力，不决定该不该说；
是否发言、对谁说、权限边界由认知运行时（actions / 常设规则）决定并记账。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger('mind.voice')

DEFAULT_TTS_MODEL = 'tts-1'
DEFAULT_TTS_VOICE = 'alloy'
DEFAULT_STT_MODEL = 'whisper-1'
MAX_TEXT_CHARS = 1500
_CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


def _run(cmd: List[str], *, timeout: float = 30.0, text_input: Optional[bytes] = None) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        'capture_output': True,
        'timeout': timeout,
        'input': text_input,
    }
    if os.name == 'nt':
        kwargs['creationflags'] = _CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


def _read_wav(path: str) -> Optional[bytes]:
    try:
        with open(path, 'rb') as fh:
            data = fh.read()
        if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WAVE':
            return data
    except OSError:
        pass
    return None


def _temp_wav_path() -> str:
    fd, path = tempfile.mkstemp(suffix='.wav', prefix='caos_mind_tts_')
    os.close(fd)
    return path


def _cleanup(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 合成后端
# ---------------------------------------------------------------------------

def synthesize_with_provider(text: str, provider: Dict[str, Any], *,
                             voice: str = '', model: str = '',
                             timeout: float = 30.0) -> Dict[str, Any]:
    """通过 OpenAI 兼容的 ``/audio/speech`` 现场合成 WAV。

    ``provider`` 即模型服务里已配置的提供商字典（base_url / api_key / model）。
    TTS 模型名优先取 ``tts_model``，否则用参数 ``model`` 或 ``tts-1``。
    """
    cfg = provider if isinstance(provider, dict) else {}
    base_url = str(cfg.get('base_url') or '').strip().rstrip('/')
    if not base_url:
        return {'ok': False, 'engine': 'provider', 'error': '未配置模型服务 base_url'}
    kind = str(cfg.get('kind') or 'openai').lower()
    if kind == 'anthropic':
        return {'ok': False, 'engine': 'provider', 'error': '当前提供商类型不支持 OpenAI 兼容 TTS'}
    tts_model = str(model or cfg.get('tts_model') or DEFAULT_TTS_MODEL).strip()
    tts_voice = str(voice or cfg.get('tts_voice') or DEFAULT_TTS_VOICE).strip()
    url = f'{base_url}/audio/speech'
    payload = {
        'model': tts_model,
        'input': text,
        'voice': tts_voice,
        'response_format': 'wav',
    }
    headers = {'Content-Type': 'application/json'}
    api_key = str(cfg.get('api_key') or '').strip()
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers=headers, method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            body = resp.read()
            content_type = str(resp.headers.get('Content-Type') or '')
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        return {'ok': False, 'engine': 'provider', 'error': f'模型服务 TTS 失败：{str(exc)[:160]}'}
    if len(body) < 12 or body[:4] != b'RIFF':
        hint = '返回内容不是 WAV（该模型可能不支持 response_format=wav）'
        return {'ok': False, 'engine': 'provider', 'error': hint,
                'mime': content_type or 'unknown'}
    return {'ok': True, 'engine': f'provider:{tts_model}', 'audio': body, 'mime': 'audio/wav',
            'detail': f'模型服务 TTS 合成成功（{len(body)} 字节）'}


def transcribe_with_provider(audio: bytes, provider: Dict[str, Any], *,
                             model: str = '', language: str = 'zh',
                             filename: str = 'audio.wav', timeout: float = 30.0) -> Dict[str, Any]:
    """通过 OpenAI 兼容的 ``/audio/transcriptions`` 把现场语音转写为文字（供 speak.live 使用）。"""
    cfg = provider if isinstance(provider, dict) else {}
    if not audio or len(audio) < 12:
        return {'ok': False, 'engine': 'provider_stt', 'error': '音频数据为空或过短'}
    base_url = str(cfg.get('base_url') or '').strip().rstrip('/')
    if not base_url:
        return {'ok': False, 'engine': 'provider_stt', 'error': '未配置模型服务 base_url'}
    kind = str(cfg.get('kind') or 'openai').lower()
    if kind == 'anthropic':
        return {'ok': False, 'engine': 'provider_stt', 'error': '当前提供商类型不支持语音转写'}
    stt_model = str(model or cfg.get('stt_model') or DEFAULT_STT_MODEL).strip()
    safe_name = str(filename or 'audio.wav').replace('"', '').replace('\r', '').replace('\n', '') or 'audio.wav'
    boundary = '----caosmind' + uuid.uuid4().hex
    chunks: List[bytes] = []

    def add_field(name: str, value: str) -> None:
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode('utf-8'))

    add_field('model', stt_model)
    if language:
        add_field('language', str(language))
    chunks.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'.encode('utf-8') + bytes(audio) + b'\r\n'
    )
    chunks.append(f'--{boundary}--\r\n'.encode('utf-8'))
    body = b''.join(chunks)
    headers = {'Content-Type': f'multipart/form-data; boundary={boundary}'}
    api_key = str(cfg.get('api_key') or '').strip()
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    url = f'{base_url}/audio/transcriptions'
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            raw = resp.read()
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        return {'ok': False, 'engine': 'provider_stt', 'error': f'语音转写失败：{str(exc)[:160]}'}
    try:
        data = json.loads(raw.decode('utf-8', 'replace'))
    except (TypeError, ValueError):
        return {'ok': False, 'engine': 'provider_stt', 'error': '语音转写返回了无法解析的内容'}
    text = str((data or {}).get('text') if isinstance(data, dict) else '').strip()
    if not text:
        return {'ok': False, 'engine': 'provider_stt', 'error': '语音转写结果为空（未识别到有效语音）'}
    return {'ok': True, 'engine': f'provider:{stt_model}', 'text': text[:1000], 'chars': len(text)}


def find_espeak() -> str:
    for name in ('espeak-ng', 'espeak'):
        path = shutil.which(name)
        if path:
            return path
    return ''


def synthesize_with_espeak(text: str, *, voice: str = '', timeout: float = 20.0,
                           executable: str = '') -> Dict[str, Any]:
    exe = executable or find_espeak()
    if not exe:
        return {'ok': False, 'engine': 'espeak', 'error': '未安装 espeak-ng / espeak'}
    path = _temp_wav_path()
    try:
        cmd = [exe, '-w', path]
        if voice:
            cmd.extend(['-v', str(voice)])
        # 通过 stdin 传文本而不是作为位置参数，避免文本以 '-' 开头被 espeak 当作选项（如 -f 读本地文件）
        cmd.append('--stdin')
        proc = _run(cmd, timeout=timeout, text_input=str(text).encode('utf-8'))
        if proc.returncode != 0:
            err = (proc.stderr or b'').decode('utf-8', 'replace').strip()[:160]
            return {'ok': False, 'engine': 'espeak', 'error': f'espeak 合成失败：{err or proc.returncode}'}
        data = _read_wav(path)
        if not data:
            return {'ok': False, 'engine': 'espeak', 'error': 'espeak 未生成有效 WAV'}
        return {'ok': True, 'engine': 'espeak', 'audio': data, 'mime': 'audio/wav',
                'detail': f'espeak 合成成功（{len(data)} 字节）'}
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'engine': 'espeak', 'error': f'espeak 异常：{str(exc)[:160]}'}
    finally:
        _cleanup(path)


def synthesize_with_pyttsx3(text: str, *, rate: int = 0, timeout: float = 20.0) -> Dict[str, Any]:
    """离线 SAPI/espeak 绑定（pyttsx3）；未安装或驱动缺失时返回失败而不是抛错。"""
    try:
        import pyttsx3  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'engine': 'pyttsx3', 'error': f'pyttsx3 不可用：{str(exc)[:120]}'}
    path = _temp_wav_path()
    try:
        engine = pyttsx3.init()
        if rate:
            engine.setProperty('rate', int(rate))
        engine.save_to_file(text, path)
        engine.runAndWait()
        data = _read_wav(path)
        if not data:
            return {'ok': False, 'engine': 'pyttsx3', 'error': 'pyttsx3 未生成有效 WAV'}
        return {'ok': True, 'engine': 'pyttsx3', 'audio': data, 'mime': 'audio/wav',
                'detail': f'pyttsx3 合成成功（{len(data)} 字节）'}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'engine': 'pyttsx3', 'error': f'pyttsx3 合成失败：{str(exc)[:160]}'}
    finally:
        _cleanup(path)


def synthesize_with_windows_sapi(text: str, *, timeout: float = 30.0) -> Dict[str, Any]:
    """Windows 自带 System.Speech（SAPI）合成；通过 -EncodedCommand 传中文避免编码问题。"""
    if os.name != 'nt':
        return {'ok': False, 'engine': 'windows_sapi', 'error': '仅 Windows 可用'}
    path = _temp_wav_path()
    try:
        safe_text = text.replace("'", "''")
        safe_path = path.replace("'", "''")
        script = (
            'Add-Type -AssemblyName System.Speech; '
            '$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; '
            f"$s.SetOutputToWaveFile('{safe_path}'); "
            f"$s.Speak('{safe_text}'); "
            '$s.Dispose()'
        )
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        proc = _run(
            ['powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
            timeout=timeout,
        )
        if proc.returncode != 0:
            err = (proc.stderr or b'').decode('utf-8', 'replace').strip()[:160]
            return {'ok': False, 'engine': 'windows_sapi', 'error': f'SAPI 合成失败：{err or proc.returncode}'}
        data = _read_wav(path)
        if not data:
            return {'ok': False, 'engine': 'windows_sapi', 'error': 'SAPI 未生成有效 WAV'}
        return {'ok': True, 'engine': 'windows_sapi', 'audio': data, 'mime': 'audio/wav',
                'detail': f'Windows SAPI 合成成功（{len(data)} 字节）'}
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'engine': 'windows_sapi', 'error': f'SAPI 异常：{str(exc)[:160]}'}
    finally:
        _cleanup(path)


# ---------------------------------------------------------------------------
# 播放后端
# ---------------------------------------------------------------------------

def _play_with_sounddevice(path: str) -> Dict[str, Any]:
    import wave

    import numpy as np
    import sounddevice as sd  # type: ignore

    with wave.open(path, 'rb') as wf:
        channels = wf.getnchannels()
        samplerate = wf.getframerate()
        sampwidth = wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())
    if sampwidth != 2:
        return {'ok': False, 'error': f'仅支持 16-bit PCM WAV（当前 {sampwidth * 8}-bit）'}
    audio = np.frombuffer(frames, dtype='<i2').astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels)
    sd.play(audio, samplerate=samplerate)
    sd.wait()
    return {'ok': True, 'device': 'sounddevice 默认输出'}


def _play_with_winsound(path: str) -> Dict[str, Any]:
    import winsound  # type: ignore

    winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_SYNC | winsound.SND_NODEFAULT)
    return {'ok': True, 'device': 'Windows 默认扬声器（winsound）'}


def _play_with_aplay(path: str, timeout: float = 120.0) -> Dict[str, Any]:
    exe = shutil.which('aplay')
    if not exe:
        return {'ok': False, 'error': '未安装 aplay'}
    proc = _run([exe, '-q', path], timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or b'').decode('utf-8', 'replace').strip()[:120]
        return {'ok': False, 'error': f'aplay 失败：{err or proc.returncode}'}
    return {'ok': True, 'device': 'aplay 默认输出'}


def play_wav_bytes(audio: bytes, *, timeout: float = 120.0) -> Dict[str, Any]:
    """把 WAV 字节在**本机**扬声器上同步播放；返回实际使用的播放链路。"""
    if not audio or len(audio) < 12 or audio[:4] != b'RIFF':
        return {'ok': False, 'error': '不是有效的 WAV 数据'}
    path = _temp_wav_path()
    errors: List[str] = []
    try:
        with open(path, 'wb') as fh:
            fh.write(audio)
        try:
            res = _play_with_sounddevice(path)
            if res.get('ok'):
                return res
            errors.append(str(res.get('error') or 'sounddevice 失败'))
        except Exception as exc:  # noqa: BLE001
            errors.append(f'sounddevice：{str(exc)[:100]}')
        if os.name == 'nt':
            try:
                res = _play_with_winsound(path)
                if res.get('ok'):
                    return res
            except Exception as exc:  # noqa: BLE001
                errors.append(f'winsound：{str(exc)[:100]}')
        try:
            res = _play_with_aplay(path, timeout=timeout)
            if res.get('ok'):
                return res
            errors.append(str(res.get('error') or 'aplay 失败'))
        except Exception as exc:  # noqa: BLE001
            errors.append(f'aplay：{str(exc)[:100]}')
        return {'ok': False, 'error': '；'.join(errors[-3:]) or '没有可用的播放链路'}
    finally:
        _cleanup(path)


# ---------------------------------------------------------------------------
# 服务封装
# ---------------------------------------------------------------------------

_LOCAL_WHISPER_CACHE: Dict[str, Any] = {}
_LOCAL_STT_LOCK = __import__('threading').Lock()


def _transcribe_local_faster_whisper(audio: bytes, *, language: str = 'zh',
                                     audio_format: str = 'wav', timeout: float = 30.0) -> Dict[str, Any]:
    """可选本地离线转写：faster-whisper（未安装/模型不可用时返回明确原因，不抛异常）。"""
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except Exception:
        return {'ok': False, 'engine': '', 'error': 'faster-whisper 未安装'}
    model_name = (os.environ.get('CAOS_MIND_WHISPER_MODEL', 'tiny').strip() or 'tiny')
    fmt = ''.join(c for c in str(audio_format or 'wav').lower() if c.isalnum())[:8] or 'wav'
    path = ''
    try:
        with tempfile.NamedTemporaryFile(prefix='mind_stt_', suffix='.' + fmt, delete=False) as tmp:
            tmp.write(audio)
            path = tmp.name
        with _LOCAL_STT_LOCK:
            model = _LOCAL_WHISPER_CACHE.get(model_name)
            if model is None:
                model = WhisperModel(model_name, device='cpu', compute_type='int8')
                _LOCAL_WHISPER_CACHE[model_name] = model
        segments, info = model.transcribe(path, language=(language or 'zh').split('-')[0],
                                          vad_filter=True)
        text = ''.join(str(getattr(seg, 'text', '') or '') for seg in segments).strip()
        if not text:
            return {'ok': False, 'engine': 'faster_whisper', 'error': '本地语音转写结果为空'}
        return {'ok': True, 'engine': 'faster_whisper:' + model_name, 'text': text[:MAX_TEXT_CHARS],
                'language': str(getattr(info, 'language', '') or language or '')}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'engine': 'faster_whisper', 'error': str(exc)[:200]}
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _transcribe_local_vosk(audio: bytes, *, language: str = 'zh',
                           audio_format: str = 'wav', timeout: float = 30.0) -> Dict[str, Any]:
    """可选本地离线转写：vosk（需 VOSK_MODEL_PATH + wav PCM 输入）。"""
    model_path = os.environ.get('VOSK_MODEL_PATH', '').strip()
    if not model_path:
        return {'ok': False, 'engine': '', 'error': '未配置 VOSK_MODEL_PATH'}
    try:
        from vosk import KaldiRecognizer, Model  # type: ignore
        import wave
        fmt = ''.join(c for c in str(audio_format or 'wav').lower() if c.isalnum())[:8] or 'wav'
        if fmt != 'wav':
            return {'ok': False, 'engine': 'vosk', 'error': 'vosk 本地后端仅支持 wav 音频'}
        path = ''
        try:
            with tempfile.NamedTemporaryFile(prefix='mind_stt_', suffix='.wav', delete=False) as tmp:
                tmp.write(audio)
                path = tmp.name
            with _LOCAL_STT_LOCK:
                model = _LOCAL_WHISPER_CACHE.get('vosk:' + model_path)
                if model is None:
                    model = Model(model_path)
                    _LOCAL_WHISPER_CACHE['vosk:' + model_path] = model
            with wave.open(path, 'rb') as wf:
                if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                    return {'ok': False, 'engine': 'vosk', 'error': 'vosk 需要 16-bit 单声道 wav'}
                rec = KaldiRecognizer(model, wf.getframerate())
                rec.SetWords(False)
                chunks: List[str] = []
                while True:
                    data = wf.readframes(4000)
                    if not data:
                        break
                    if rec.AcceptWaveform(data):
                        part = json.loads(rec.Result() or '{}')
                        if part.get('text'):
                            chunks.append(str(part['text']))
                part = json.loads(rec.FinalResult() or '{}')
                if part.get('text'):
                    chunks.append(str(part['text']))
            text = ' '.join(chunks).strip()
            if not text:
                return {'ok': False, 'engine': 'vosk', 'error': '本地语音转写结果为空'}
            return {'ok': True, 'engine': 'vosk', 'text': text[:MAX_TEXT_CHARS], 'language': language or 'zh'}
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'engine': 'vosk', 'error': str(exc)[:200]}


class SpeechService:
    """文本 → 语音的服务封装；模型服务提供商按需解析，不保存固定话术。"""

    def __init__(self, provider_store: Any = None, *, provider_id: str = '',
                 voice: str = '', language: str = '', max_chars: int = MAX_TEXT_CHARS) -> None:
        self.provider_store = provider_store
        self.provider_id = str(provider_id or '')
        self.voice = str(voice or '')
        self.language = str(language or '')
        self.max_chars = int(max_chars or MAX_TEXT_CHARS)

    # -- 能力描述 ------------------------------------------------------
    def _provider(self) -> Optional[Dict[str, Any]]:
        store = self.provider_store
        if store is None:
            return None
        try:
            cfg = store.get_provider(self.provider_id, with_key=True) if self.provider_id else None
            if not cfg:
                cfg = store.get_default_provider()
            if cfg and cfg.get('enabled', True) is not False and cfg.get('base_url'):
                return cfg
        except Exception:  # noqa: BLE001
            return None
        return None

    def describe_backends(self) -> Dict[str, Any]:
        provider = self._provider()
        return {
            'provider_tts': bool(provider),
            'provider_stt': bool(provider),
            'provider_name': str(provider.get('name') or '') if provider else '',
            'espeak': find_espeak(),
            'pyttsx3': _module_available('pyttsx3'),
            'windows_sapi': os.name == 'nt',
            'local_stt': {
                'faster_whisper': _module_available('faster_whisper'),
                'vosk': _module_available('vosk') and bool(os.environ.get('VOSK_MODEL_PATH', '').strip()),
                'vosk_model_path': os.environ.get('VOSK_MODEL_PATH', '').strip(),
                'whisper_model': os.environ.get('CAOS_MIND_WHISPER_MODEL', 'tiny').strip() or 'tiny',
            },
            'voice_clone': {
                'provider_voice': bool(self.voice),
                'voice': self.voice,
                'local_clone_supported': False,
                'disclosure': ('当前发言使用本机合成语音或模型服务音色；'
                               '若配置了克隆/指定音色，通知与日志会标注“合成/克隆音色”，'
                               '不得用于冒充真实人员身份。'),
            },
            'playback': {
                'sounddevice': _module_available('sounddevice'),
                'winsound': os.name == 'nt',
                'aplay': shutil.which('aplay') or '',
            },
        }

    # -- 合成 ----------------------------------------------------------
    def _validate_text(self, text: str) -> tuple[bool, str]:
        value = str(text or '').strip()
        if not value:
            return False, '发言文本为空'
        if len(value) > self.max_chars:
            return False, f'发言文本超过上限 {self.max_chars} 字'
        return True, value

    def synthesize(self, text: str, *, allow_provider: bool = True,
                   timeout: float = 30.0) -> Dict[str, Any]:
        ok, value = self._validate_text(text)
        if not ok:
            return {'ok': False, 'error': value, 'attempts': []}
        attempts: List[Dict[str, Any]] = []
        # 1) 模型服务 TTS
        if allow_provider:
            provider = self._provider()
            if provider:
                res = synthesize_with_provider(value, provider, voice=self.voice, timeout=timeout)
                if res.get('ok'):
                    return res
                attempts.append({'engine': res.get('engine'), 'error': res.get('error')})
        # 2) espeak-ng / espeak
        res = synthesize_with_espeak(value, voice=self.language, timeout=min(timeout, 20.0))
        if res.get('ok'):
            res['attempts'] = attempts
            return res
        attempts.append({'engine': res.get('engine'), 'error': res.get('error')})
        # 3) pyttsx3
        res = synthesize_with_pyttsx3(value, timeout=min(timeout, 20.0))
        if res.get('ok'):
            res['attempts'] = attempts
            return res
        attempts.append({'engine': res.get('engine'), 'error': res.get('error')})
        # 4) Windows SAPI
        if os.name == 'nt':
            res = synthesize_with_windows_sapi(value, timeout=timeout)
            if res.get('ok'):
                res['attempts'] = attempts
                return res
            attempts.append({'engine': res.get('engine'), 'error': res.get('error')})
        return {'ok': False, 'error': '没有可用的语音合成后端', 'attempts': attempts}

    def transcribe(self, audio: bytes, *, allow_provider: bool = True,
                   language: str = '', timeout: float = 30.0,
                   audio_format: str = 'wav') -> Dict[str, Any]:
        """现场语音 → 文字：模型服务优先，失败或未配置时降级到本机可插拔转写后端。

        本地后端支持 ``faster_whisper``（环境变量 ``CAOS_MIND_WHISPER_MODEL`` 选模型，默认 tiny）
        与 ``vosk``（需 ``VOSK_MODEL_PATH`` 指向模型目录）。所有后端都不可用时明确返回失败，
        不假装识别出内容；上层也可以直接传文本 ``utterance`` 或注入自定义 transcriber。
        """
        if not audio or len(audio) < 12:
            return {'ok': False, 'engine': 'provider_stt', 'error': '音频数据为空或过短'}
        attempts: List[Dict[str, Any]] = []
        provider_error = ''
        if allow_provider:
            provider = self._provider()
            if provider:
                fmt = ''.join(c for c in str(audio_format or 'wav').lower() if c.isalnum())[:8] or 'wav'
                res = transcribe_with_provider(
                    bytes(audio), provider, language=language or self.language or 'zh',
                    filename=f'audio.{fmt}', timeout=timeout,
                )
                if res.get('ok'):
                    return res
                attempts.append({'engine': res.get('engine') or 'provider_stt',
                                 'error': res.get('error') or 'provider transcribe failed'})
                provider_error = str(res.get('error') or '')
            else:
                provider_error = '未配置模型服务'
        else:
            provider_error = '未允许使用模型服务转写'
        lang = language or self.language or 'zh'
        # 2) faster-whisper 本地离线模型
        res = _transcribe_local_faster_whisper(bytes(audio), language=lang,
                                               audio_format=audio_format, timeout=timeout)
        if res.get('ok'):
            res['attempts'] = attempts
            return res
        if res.get('engine'):
            attempts.append({'engine': res.get('engine'), 'error': res.get('error')})
        # 3) vosk 本地离线模型
        res = _transcribe_local_vosk(bytes(audio), language=lang, audio_format=audio_format,
                                     timeout=timeout)
        if res.get('ok'):
            res['attempts'] = attempts
            return res
        if res.get('engine'):
            attempts.append({'engine': res.get('engine'), 'error': res.get('error')})
        return {
            'ok': False, 'engine': 'stt',
            'error': ('没有可用的语音转写后端：请在模型服务中配置 OpenAI 兼容 /audio/transcriptions，'
                      '或安装 faster-whisper / 配置 VOSK_MODEL_PATH 本地转写'),
            'provider_error': provider_error, 'attempts': attempts,
        }

    def speak(self, text: str, *, allow_provider: bool = True,
              timeout: float = 30.0, player: Optional[Callable[[bytes], Dict[str, Any]]] = None) -> Dict[str, Any]:
        """现场合成并在本机播放；聊天/通知等上层决定是否调用以及是否先取租约。"""
        synth = self.synthesize(text, allow_provider=allow_provider, timeout=timeout)
        if not synth.get('ok'):
            return {'ok': False, 'stage': 'synthesize', 'error': synth.get('error'),
                    'attempts': synth.get('attempts', [])}
        try:
            play = (player or play_wav_bytes)(synth['audio'])
        except Exception as exc:  # noqa: BLE001
            play = {'ok': False, 'error': str(exc)[:160]}
        if not play.get('ok'):
            return {'ok': False, 'stage': 'play', 'engine': synth.get('engine'),
                    'error': play.get('error')}
        return {
            'ok': True, 'engine': synth.get('engine'), 'device': play.get('device'),
            'bytes': len(synth.get('audio') or b''), 'text_chars': len(str(text or '').strip()),
        }


def _module_available(name: str) -> bool:
    try:
        __import__(name)
        return True
    except Exception:  # noqa: BLE001
        return False
