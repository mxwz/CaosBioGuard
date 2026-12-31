"""行动层：风险分级、动作账本、租约与快照恢复、生成式语音播报、通知管理员。

对应设计文档 ``docs/cognitive-runtime-design.md`` 第 9–11 节。硬约束：

- **L0/L1** 只读或轻可逆：权限内直接做，写账本；
- **L2** 有影响但可逆：必须「先快照 + 租约 + 自动恢复 + 审计」；
- **L3** 不可逆 / 高影响：默认人工批准，阶段 3 才接入常设规则与现场对话循环（本模块仅登记目录，不注册执行器）；
- **无预设话术**：语音发言文本不存任何模板，由模型按当下情境现场生成，或由管理员显式给出；
  TTS 现场合成（模型服务 ``/audio/speech`` → espeak → pyttsx3 → Windows SAPI），
  播报前取本机扬声器租约并快照音量/静音，播完恢复原状态并记入动作账本；
- 任何动作都不向调用方抛异常；急停（``paused``）时拒绝执行并记 ``denied``。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from .voice import MAX_TEXT_CHARS, SpeechService, _run as _run_cmd

logger = logging.getLogger('mind.actions')

# ---------------------------------------------------------------------------
# 风险分级与动作目录
# ---------------------------------------------------------------------------

RISK_LEVELS: Dict[str, Dict[str, str]] = {
    'L0': {'name': '只读观察', 'policy': '自由'},
    'L1': {'name': '轻可逆', 'policy': '权限内直接做，写账本'},
    'L2': {'name': '有影响但可逆', 'policy': '先快照 + 租约 + 自动恢复 + 审计'},
    'L3': {'name': '不可逆 / 高影响', 'policy': '默认人工批准；命中常设规则才自动放行（阶段 3）'},
}

ACTION_CATALOG: Dict[str, Dict[str, Any]] = {
    'speak': {
        'risk': 'L2', 'label': '现场生成语音并接管本机扬声器播报',
        'reversible': True, 'requires_lease': True, 'implemented': True,
        'side_effects': ['扬声器播放（现场可听见）', 'loud=True 时临时调整本机音量/取消静音，播完恢复'],
        'audit_fields': ['text', 'engine', 'lease_id', 'snapshot', 'restore', 'duration_ms'],
    },
    'notify.admin': {
        'risk': 'L1', 'label': '经通知中心向管理员订阅渠道发送通知（附证据）',
        'reversible': True, 'requires_lease': False, 'implemented': True,
        'side_effects': ['向通知中心为 mind_alert 配置的启用渠道推送消息'],
        'audit_fields': ['title', 'level', 'channels'],
    },
    'speak.live': {
        'risk': 'L3', 'label': '与现场人员实时对话 / 驱离喊话',
        'reversible': False, 'requires_lease': True, 'implemented': False,
        'side_effects': ['现场扩音对话', '需要现场语音采集、常设规则授权与人工交回机制（阶段 3）'],
        'audit_fields': ['turns', 'recording', 'lease_id'],
    },
}

SPEECH_PURPOSES: Dict[str, str] = {
    'announce': '现场通知 / 提醒',
    'warn': '警示 / 劝离',
    'guide': '引导 / 说明',
    'reply': '回应现场人员',
}

DEFAULT_SPEECH_MAX_CHARS = 160
DEFAULT_SPEECH_LOUD_LEVEL = 100
DEFAULT_SPEECH_TIMEOUT_SECONDS = 30.0
DEFAULT_SPEECH_LEASE_TTL = 60.0
MAX_SPEECH_LEASE_TTL = 1800.0
MAX_SPEECH_TEXT_CHARS = min(MAX_TEXT_CHARS, 1500)

_PRIVACY_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r'(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])'), '身份证号'),
    (re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)'), '手机号'),
    (re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+'), '邮箱地址'),
    (re.compile(r'(?<!\d)\d{6,}(?!\d)'), '长数字串（可能是工号/卡号）'),
)

_SPEECH_SYSTEM_PROMPT = (
    '你是 CaosBioGuard 的现场语音表达层。请根据给出的【目的】与【情境】，'
    '现场生成一段可以直接念给现场人员听的中文口头发言。\n'
    '硬性要求：\n'
    '1. 只输出发言正文本身：不要引号、标题、解释、括号舞台说明，也不要给出多种方案。\n'
    '2. 控制在 {max_chars} 字以内，短句、口语化、清楚可听懂。\n'
    '3. 不冒充任何真实个人或机构，不声称“我已报警 / 我已通知某人”等未提供的事实。\n'
    '4. 不透露任何人的姓名、人脸、身份证号、手机号、账号、门禁记录等隐私信息。\n'
    '5. 不威胁、不辱骂、不歧视，不涉及政治内容；遇到不确定的情况用礼貌询问或请对方联系管理员。'
)


# ---------------------------------------------------------------------------
# 发言文本自检与小工具
# ---------------------------------------------------------------------------

def check_speech_text(text: str, max_chars: int = MAX_SPEECH_TEXT_CHARS) -> Tuple[bool, str]:
    """合成前自检：非空、长度上限、不含明显个人隐私。返回 ``(ok, text_or_reason)``。"""
    value = str(text or '').strip()
    if not value:
        return False, '发言文本为空'
    if len(value) > int(max_chars):
        return False, f'发言文本超过上限 {int(max_chars)} 字'
    for pattern, label in _PRIVACY_PATTERNS:
        if pattern.search(value):
            return False, f'发言文本疑似包含{label}，已拒绝播报（请改写为不含个人隐私的内容）'
    return True, value


def _clean_generated(raw: str) -> str:
    """清理模型输出里的代码围栏、成对引号与「发言：」之类前缀。"""
    text = str(raw or '').strip()
    if text.startswith('```'):
        text = '\n'.join(ln for ln in text.splitlines() if not ln.strip().startswith('```'))
    text = re.sub(r'\s+', ' ', text).strip()
    pairs = (('"', '"'), ('“', '”'), ('「', '」'), ('『', '』'), ("'", "'"))
    changed = True
    while changed and len(text) >= 2:
        changed = False
        for left, right in pairs:
            if text.startswith(left) and text.endswith(right):
                text = text[1:-1].strip()
                changed = True
    text = re.sub(r'^(发言|播报|回应|台词|正文)\s*[：:]\s*', '', text).strip()
    return text


def _fit_length(text: str, max_chars: int) -> Tuple[str, bool]:
    """超出上限时尽量在句读处截断；截断后仍返回正文并标记 truncated。"""
    if len(text) <= max_chars:
        return text, False
    window = text[:max_chars]
    cut = max(window.rfind(ch) for ch in '。！？!?；;，,、')
    if cut >= max(8, max_chars // 2):
        window = window[:cut + 1]
    return window.strip(), True


# ---------------------------------------------------------------------------
# 系统音量：快照、调整、恢复（后端不可用时明确返回 supported=False）
# ---------------------------------------------------------------------------

_CSHARP_CORE_AUDIO = r'''
using System;
using System.Runtime.InteropServices;

[Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface ICaosAudioEndpointVolume {
    int f1(); int f2(); int f3(); int f4();
    int SetMasterVolumeLevelScalar(float fLevel, Guid pguidEventContext);
    int f6();
    int GetMasterVolumeLevelScalar(out float pfLevel);
    int f8(); int f9(); int f10(); int f11();
    int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, Guid pguidEventContext);
    int GetMute(out bool pbMute);
}

[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface ICaosMMDevice {
    int Activate(ref Guid id, int clsCtx, int activationParams, out ICaosAudioEndpointVolume aev);
}

[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface ICaosMMDeviceEnumerator {
    int f();
    int GetDefaultAudioEndpoint(int dataFlow, int role, out ICaosMMDevice endpoint);
}

[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
public class CaosMMDeviceEnumeratorComObject { }

public class CaosAudio {
    static ICaosAudioEndpointVolume Vol() {
        var enumerator = (ICaosMMDeviceEnumerator)(new CaosMMDeviceEnumeratorComObject());
        ICaosMMDevice dev;
        int hr = enumerator.GetDefaultAudioEndpoint(0, 1, out dev);
        if (hr != 0 || dev == null) throw new COMException("no default audio endpoint", hr);
        Guid iid = typeof(ICaosAudioEndpointVolume).GUID;
        ICaosAudioEndpointVolume vol;
        hr = dev.Activate(ref iid, 23, 0, out vol);
        if (hr != 0 || vol == null) throw new COMException("activate failed", hr);
        return vol;
    }
    public static string Get() {
        var v = Vol();
        float level; bool muted;
        int hr = v.GetMasterVolumeLevelScalar(out level);
        if (hr != 0) throw new COMException("get level failed", hr);
        hr = v.GetMute(out muted);
        if (hr != 0) throw new COMException("get mute failed", hr);
        return "{\"level\":" + ((int)Math.Round(level * 100.0)) + ",\"muted\":" + (muted ? "true" : "false") + "}";
    }
    public static void SetLevel(int level) {
        var v = Vol();
        float scalar = Math.Max(0f, Math.Min(1f, level / 100f));
        int hr = v.SetMasterVolumeLevelScalar(scalar, Guid.Empty);
        if (hr != 0) throw new COMException("set level failed", hr);
    }
    public static void SetMuteState(int mute) {
        var v = Vol();
        int hr = v.SetMute(mute != 0, Guid.Empty);
        if (hr != 0) throw new COMException("set mute failed", hr);
    }
    public static void Apply(int level, int mute) {
        SetLevel(level);
        SetMuteState(mute);
    }
}
'''


def _windows_audio_call(call: str, *, timeout: float = 15.0) -> Dict[str, Any]:
    """在 Windows 上用 PowerShell + CoreAudio 互操作读写默认输出设备的主音量。"""
    script = "$ErrorActionPreference = 'Stop'\n$src = @'\n" + _CSHARP_CORE_AUDIO + "\n'@\nAdd-Type -TypeDefinition $src\n" + call + "\n"
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    try:
        proc = _run_cmd(['powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                        timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - subprocess 超时/缺失统一降级
        return {'ok': False, 'error': f'PowerShell 音量控制失败：{str(exc)[:120]}'}
    out = (proc.stdout or b'').decode('utf-8', 'replace').strip()
    err = (proc.stderr or b'').decode('utf-8', 'replace').strip()
    if proc.returncode != 0:
        return {'ok': False, 'error': f'CoreAudio 调用失败：{str(err or out or proc.returncode)[:120]}'}
    return {'ok': True, 'stdout': out}


class SystemVolume:
    """本机主音量/静音的快照与恢复；后端按平台探测，不可用时明确返回 ``supported=False``。

    Windows 用 CoreAudio（PowerShell 内联 C#，不依赖第三方包）；Linux / 树莓派依次尝试
    ``amixer`` → ``pactl`` → ``wpctl``。测试可注入假实现，避免触碰真实音量。
    """

    def __init__(self, *, runner: Optional[Callable[..., Any]] = None, platform_name: Optional[str] = None) -> None:
        self._runner = runner or _run_cmd
        self._platform = platform_name or os.name
        self._backend: Optional[str] = None

    def backend(self) -> str:
        if self._backend is not None:
            return self._backend
        if self._platform == 'nt':
            self._backend = 'windows_coreaudio'
        elif shutil.which('amixer'):
            self._backend = 'amixer'
        elif shutil.which('pactl'):
            self._backend = 'pactl'
        elif shutil.which('wpctl'):
            self._backend = 'wpctl'
        else:
            self._backend = ''
        return self._backend

    # -- 内部调用 -------------------------------------------------------
    def _run(self, cmd: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
        proc = self._runner(cmd, timeout=timeout)
        out = (proc.stdout or b'').decode('utf-8', 'replace').strip()
        err = (proc.stderr or b'').decode('utf-8', 'replace').strip()
        return int(proc.returncode or 0), out, err

    def _win(self, call: str) -> Dict[str, Any]:
        if self._runner is not _run_cmd:
            # 注入 runner 时走同一命令行路径，便于单测断言实际发出的调用
            script = "$ErrorActionPreference = 'Stop'\n$src = @'\n" + _CSHARP_CORE_AUDIO + "\n'@\nAdd-Type -TypeDefinition $src\n" + call + "\n"
            encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
            cmd = ['powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded]
            try:
                rc, out, err = self._run(cmd, timeout=15.0)
            except Exception as exc:  # noqa: BLE001
                return {'ok': False, 'error': str(exc)[:120]}
            if rc != 0:
                return {'ok': False, 'error': (err or out or f'rc={rc}')[:160]}
            return {'ok': True, 'stdout': out}
        return _windows_audio_call(call)

    # -- 读数 -----------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        backend = self.backend()
        base: Dict[str, Any] = {'supported': False, 'backend': backend, 'level': None, 'muted': None}
        if not backend:
            base['error'] = '未检测到可控的系统音量后端（Windows CoreAudio / amixer / pactl / wpctl）'
            return base
        try:
            if backend == 'windows_coreaudio':
                res = self._win('[CaosAudio]::Get()')
                if not res.get('ok'):
                    base['error'] = res.get('error') or 'CoreAudio 读取失败'
                    return base
                data = json.loads(res.get('stdout') or '{}')
                base.update({'supported': True, 'level': int(data.get('level', 0)),
                             'muted': bool(data.get('muted'))})
                return base
            if backend == 'amixer':
                rc, out, _ = self._run(['amixer', 'get', 'Master'])
                if rc != 0:
                    base['error'] = 'amixer 读取 Master 失败'
                    return base
                levels = re.findall(r'\[(\d+)%\]', out)
                if not levels:
                    base['error'] = 'amixer 输出中没有音量百分比'
                    return base
                base.update({'supported': True, 'level': int(levels[-1]), 'muted': '[off]' in out})
                return base
            if backend == 'pactl':
                _, vol_out, _ = self._run(['pactl', 'get-sink-volume', '@DEFAULT_SINK@'])
                _, mute_out, _ = self._run(['pactl', 'get-sink-mute', '@DEFAULT_SINK@'])
                m = re.search(r'(\d+)%', vol_out)
                if not m:
                    base['error'] = 'pactl 输出中没有音量百分比'
                    return base
                base.update({'supported': True, 'level': int(m.group(1)),
                             'muted': 'Mute: yes' in mute_out})
                return base
            if backend == 'wpctl':
                rc, out, _ = self._run(['wpctl', 'get-volume', '@DEFAULT_AUDIO_SINK@'])
                if rc != 0:
                    base['error'] = 'wpctl 读取默认输出失败'
                    return base
                m = re.search(r'Volume:\s*([\d.]+)', out)
                if not m:
                    base['error'] = 'wpctl 输出中没有音量'
                    return base
                base.update({'supported': True, 'level': int(round(float(m.group(1)) * 100)),
                             'muted': '[MUTED]' in out})
                return base
        except Exception as exc:  # noqa: BLE001
            base['error'] = f'读取系统音量失败：{str(exc)[:120]}'
            return base
        return base

    # -- 调整 -----------------------------------------------------------
    def set_level(self, level: int) -> Dict[str, Any]:
        level = max(0, min(100, int(level)))
        backend = self.backend()
        if not backend:
            return {'ok': False, 'error': '未检测到可控的系统音量后端'}
        try:
            if backend == 'windows_coreaudio':
                res = self._win(f'[CaosAudio]::SetLevel({level})')
                return {'ok': bool(res.get('ok')), 'level': level, **({'error': res['error']} if res.get('error') else {})}
            if backend == 'amixer':
                rc, _, err = self._run(['amixer', '-q', 'sset', 'Master', f'{level}%'])
                return {'ok': rc == 0, 'level': level, **({'error': err[:120]} if rc else {})}
            if backend == 'pactl':
                rc, _, err = self._run(['pactl', 'set-sink-volume', '@DEFAULT_SINK@', f'{level}%'])
                return {'ok': rc == 0, 'level': level, **({'error': err[:120]} if rc else {})}
            if backend == 'wpctl':
                rc, _, err = self._run(['wpctl', 'set-volume', '@DEFAULT_AUDIO_SINK@', f'{level / 100:.2f}'])
                return {'ok': rc == 0, 'level': level, **({'error': err[:120]} if rc else {})}
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'level': level, 'error': f'调整音量失败：{str(exc)[:120]}'}
        return {'ok': False, 'error': '不支持的音量后端'}

    def set_muted(self, muted: bool) -> Dict[str, Any]:
        backend = self.backend()
        if not backend:
            return {'ok': False, 'error': '未检测到可控的系统音量后端'}
        try:
            if backend == 'windows_coreaudio':
                res = self._win(f'[CaosAudio]::SetMuteState({1 if muted else 0})')
                return {'ok': bool(res.get('ok')), 'muted': bool(muted), **({'error': res['error']} if res.get('error') else {})}
            if backend == 'amixer':
                rc, _, err = self._run(['amixer', '-q', 'sset', 'Master', 'mute' if muted else 'unmute'])
                return {'ok': rc == 0, 'muted': bool(muted), **({'error': err[:120]} if rc else {})}
            if backend == 'pactl':
                rc, _, err = self._run(['pactl', 'set-sink-mute', '@DEFAULT_SINK@', '1' if muted else '0'])
                return {'ok': rc == 0, 'muted': bool(muted), **({'error': err[:120]} if rc else {})}
            if backend == 'wpctl':
                rc, _, err = self._run(['wpctl', 'set-mute', '@DEFAULT_AUDIO_SINK@', '1' if muted else '0'])
                return {'ok': rc == 0, 'muted': bool(muted), **({'error': err[:120]} if rc else {})}
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'muted': bool(muted), 'error': f'设置静音失败：{str(exc)[:120]}'}
        return {'ok': False, 'error': '不支持的音量后端'}

    def restore(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """把音量与静音恢复为快照记录的状态。"""
        snap = snapshot if isinstance(snapshot, dict) else {}
        if not snap.get('supported'):
            return {'ok': None, 'skipped': True, 'detail': '快照没有可恢复的音量状态'}
        level = snap.get('level')
        muted = bool(snap.get('muted'))
        if level is None:
            return {'ok': False, 'error': '快照缺少音量值'}
        backend = self.backend()
        try:
            if backend == 'windows_coreaudio':
                res = self._win(f'[CaosAudio]::Apply({int(level)}, {1 if muted else 0})')
            elif backend == 'amixer':
                rc1, _, e1 = self._run(['amixer', '-q', 'sset', 'Master', f'{int(level)}%'])
                rc2, _, e2 = self._run(['amixer', '-q', 'sset', 'Master', 'mute' if muted else 'unmute'])
                res = {'ok': rc1 == 0 and rc2 == 0, **({'error': (e1 or e2)[:120]} if (rc1 or rc2) else {})}
            elif backend == 'pactl':
                rc1, _, e1 = self._run(['pactl', 'set-sink-volume', '@DEFAULT_SINK@', f'{int(level)}%'])
                rc2, _, e2 = self._run(['pactl', 'set-sink-mute', '@DEFAULT_SINK@', '1' if muted else '0'])
                res = {'ok': rc1 == 0 and rc2 == 0, **({'error': (e1 or e2)[:120]} if (rc1 or rc2) else {})}
            elif backend == 'wpctl':
                rc1, _, e1 = self._run(['wpctl', 'set-volume', '@DEFAULT_AUDIO_SINK@', f'{int(level) / 100:.2f}'])
                rc2, _, e2 = self._run(['wpctl', 'set-mute', '@DEFAULT_AUDIO_SINK@', '1' if muted else '0'])
                res = {'ok': rc1 == 0 and rc2 == 0, **({'error': (e1 or e2)[:120]} if (rc1 or rc2) else {})}
            else:
                return {'ok': False, 'error': f'未知音量后端：{backend}'}
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'error': f'恢复音量失败：{str(exc)[:120]}'}
        if res.get('ok'):
            return {'ok': True, 'backend': backend, 'level': int(level), 'muted': muted}
        return {'ok': False, 'backend': backend, 'level': int(level), 'muted': muted,
                'error': res.get('error') or '恢复音量失败'}


# ---------------------------------------------------------------------------
# 行动服务
# ---------------------------------------------------------------------------

class ActionService:
    """认知运行时的行动层：受控执行 L1（通知）与 L2（语音播报），全部入动作账本。"""

    def __init__(self, service: Any, *, speech: Any = None, volume: Any = None,
                 notify_center: Any = None, clock: Optional[Callable[[], float]] = None) -> None:
        self.service = service
        self.store = service.store
        self._speech = speech
        self._volume = volume
        self._notify_center = notify_center
        self._clock = clock or getattr(service, '_clock', time.time)
        self._volume_lock = threading.Lock()

    # -- 依赖解析 -------------------------------------------------------
    def _setting(self, key: str, default: Any = None) -> Any:
        try:
            value = self.service._get(key)
        except Exception:  # noqa: BLE001
            value = None
        return default if value is None else value

    def _speech_service(self) -> Any:
        if self._speech is not None:
            return self._speech
        voice = str(self._setting('tts_voice', '') or '')
        return SpeechService(getattr(self.service, 'assistant_store', None), voice=voice)

    def _volume_controller(self) -> Any:
        if self._volume is None:
            self._volume = SystemVolume()
        return self._volume

    def _notify(self) -> Any:
        if self._notify_center is not None:
            return self._notify_center
        try:
            from notify import get_notify_center  # noqa: PLC0415
            return get_notify_center()
        except Exception:  # noqa: BLE001
            return None

    def _new_id(self, prefix: str) -> str:
        return f'{prefix}-{uuid.uuid4().hex[:12]}'

    # -- 文本：现场生成 ------------------------------------------------
    def generate_text(self, purpose: str = 'announce', situation: str = '', *,
                      context: str = '', max_chars: Optional[int] = None) -> Dict[str, Any]:
        """让模型按情境现场生成一段口头发言（不查任何预设话术）。"""
        purpose_key = str(purpose or 'announce').strip().lower()
        if purpose_key not in SPEECH_PURPOSES:
            purpose_key = 'announce'
        situation_text = str(situation or '').strip()[:600]
        if not situation_text:
            return {'ok': False, 'code': 'invalid', 'error': '缺少情境描述 situation，无法现场生成发言文本'}
        limit = int(max_chars or self._setting('speech_max_chars', DEFAULT_SPEECH_MAX_CHARS))
        limit = max(20, min(500, limit))
        system = _SPEECH_SYSTEM_PROMPT.format(max_chars=limit)
        user = (f'目的：{SPEECH_PURPOSES[purpose_key]}（{purpose_key}）\n'
                f'情境：{situation_text}\n'
                f'补充约束：{str(context or "无")[:300]}')
        try:
            raw = str(self.service._call_llm(system, user, max_tokens=260) or '').strip()
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'code': 'llm_failed', 'error': f'模型生成发言文本失败：{str(exc)[:120]}'}
        text = _clean_generated(raw)
        if len(text) < 2:
            return {'ok': False, 'code': 'llm_failed',
                    'error': '模型未返回可用的发言文本：请检查模型服务配置，或直接填写 text'}
        text, truncated = _fit_length(text, limit)
        ok, detail = check_speech_text(text)
        if not ok:
            return {'ok': False, 'code': 'llm_failed', 'error': f'模型生成的发言未通过自检：{detail}'}
        return {'ok': True, 'text': text, 'purpose': purpose_key,
                'chars': len(text), 'truncated': truncated}

    # -- 动作：语音播报（L2） -------------------------------------------
    def speak(self, *, text: str = '', situation: str = '', purpose: str = 'announce',
              node: str = '', loud: bool = False, ttl_seconds: Optional[float] = None,
              requested_by: str = 'admin', allow_provider: bool = True,
              player: Optional[Callable[[bytes], Dict[str, Any]]] = None) -> Dict[str, Any]:
        """现场生成（或使用给定文本）→ TTS 合成 → 租约播放 → 恢复音量 → 入账。"""
        spec = ACTION_CATALOG['speak']
        risk = spec['risk']
        now = float(self._clock())
        node_key = str(node or 'local').strip() or 'local'
        action_id = self._new_id('act')
        text_in = str(text or '').strip()
        source = 'provided' if text_in else 'llm'
        params = {'purpose': str(purpose), 'loud': bool(loud),
                  'source': source, 'node': node_key}

        # 1) 急停：拒绝执行，但入账
        if self.service.paused:
            rec = self.store.create_action(
                action_id, 'speak', risk, node_key, status='denied', text=text_in,
                params=params, requested_by=requested_by, ts=now,
                error='认知运行时已暂停（急停），不执行动作',
            )
            return {'ok': False, 'code': 'paused', 'action_id': action_id,
                    'error': '认知运行时已暂停（急停），不执行动作', 'action': rec}

        # 2) 没有给定文本 → 让模型按情境现场生成（绝无预设话术）
        if not text_in:
            gen = self.generate_text(purpose=purpose, situation=situation)
            if not gen.get('ok'):
                rec = self.store.create_action(
                    action_id, 'speak', risk, node_key, status='failed', text='',
                    params=params, requested_by=requested_by, ts=now,
                    error=str(gen.get('error') or '生成发言文本失败'),
                )
                return {'ok': False, 'code': str(gen.get('code') or 'llm_failed'),
                        'action_id': action_id, 'error': gen.get('error'), 'action': rec}
            text_in = gen['text']

        # 3) 合成前自检
        ok, detail = check_speech_text(text_in, max_chars=MAX_SPEECH_TEXT_CHARS)
        if not ok:
            rec = self.store.create_action(
                action_id, 'speak', risk, node_key, status='failed', text=text_in[:200],
                params=params, requested_by=requested_by, ts=now, error=detail,
            )
            return {'ok': False, 'code': 'invalid', 'action_id': action_id,
                    'error': detail, 'action': rec}

        # 4) 音量快照 + 设备租约（同一设备同时只允许一个持有者）
        volume = self._volume_controller()
        try:
            snapshot = volume.snapshot()
        except Exception as exc:  # noqa: BLE001
            snapshot = {'supported': False, 'backend': '', 'level': None, 'muted': None,
                        'error': str(exc)[:120]}
        lease_id = self._new_id('lease')
        if ttl_seconds in (None, '', 0, 0.0):
            ttl = min(MAX_SPEECH_LEASE_TTL, max(DEFAULT_SPEECH_LEASE_TTL, 30.0 + len(text_in) * 0.4))
        else:
            ttl = max(5.0, min(MAX_SPEECH_LEASE_TTL, float(ttl_seconds)))
        lease = self.store.acquire_lease(
            lease_id, node_key, holder='mind', purpose=f'speak:{action_id}',
            ttl_seconds=ttl,
            snapshot={'action_id': action_id, 'volume': snapshot, 'loud': bool(loud),
                      'text_chars': len(text_in)},
            now=now,
        )
        if lease is None:
            error = f'设备 {node_key} 的扬声器租约正被占用，请稍后再试'
            rec = self.store.create_action(
                action_id, 'speak', risk, node_key, status='blocked', text=text_in,
                params=params, snapshot={'volume': snapshot}, requested_by=requested_by,
                ts=now, error=error,
            )
            return {'ok': False, 'code': 'lease_busy', 'action_id': action_id,
                    'error': error, 'action': rec}

        params['ttl_seconds'] = ttl
        self.store.create_action(
            action_id, 'speak', risk, node_key, status='executing', text=text_in,
            params=params, snapshot={'volume': snapshot}, lease_id=lease_id,
            requested_by=requested_by, ts=now,
        )

        # 5) 播放（失败也必须在 finally 里恢复现场并释放租约）
        changed_volume = bool(loud and snapshot.get('supported'))
        loud_result: Optional[Dict[str, Any]] = None
        speak_res: Dict[str, Any] = {'ok': False, 'stage': 'init', 'error': '未执行'}
        restore: Dict[str, Any] = {'ok': None, 'skipped': True, 'detail': '未调整音量，无需恢复'}
        try:
            if changed_volume:
                loud_level = int(self._setting('speech_loud_level', DEFAULT_SPEECH_LOUD_LEVEL) or DEFAULT_SPEECH_LOUD_LEVEL)
                loud_level = max(1, min(100, loud_level))
                loud_result = self._apply_loud(volume, snapshot, loud_level)
            timeout = float(self._setting('speech_timeout_seconds', DEFAULT_SPEECH_TIMEOUT_SECONDS) or DEFAULT_SPEECH_TIMEOUT_SECONDS)
            try:
                speak_res = self._speech_service().speak(
                    text_in, allow_provider=allow_provider, timeout=timeout, player=player,
                )
            except Exception as exc:  # noqa: BLE001
                speak_res = {'ok': False, 'stage': 'exception', 'error': str(exc)[:160]}
        finally:
            if changed_volume:
                try:
                    restore = volume.restore(snapshot)
                except Exception as exc:  # noqa: BLE001
                    restore = {'ok': False, 'error': f'恢复音量失败：{str(exc)[:120]}'}
                if not isinstance(restore, dict):
                    restore = {'ok': False, 'error': '恢复音量返回了异常结果'}
                restore.setdefault('backend', snapshot.get('backend'))
                restore.setdefault('level', snapshot.get('level'))
                restore.setdefault('muted', snapshot.get('muted'))
            elif loud and not snapshot.get('supported'):
                restore = {'ok': None, 'skipped': True,
                           'detail': '未检测到可控音量后端，未提高音量，无需恢复'}
            try:
                self.store.set_lease_restore(lease_id, restore)
                self.store.release_lease(lease_id, 'finished')
            except Exception:  # noqa: BLE001
                logger.warning('释放扬声器租约失败', exc_info=True)

        finished = float(self._clock())
        ok = bool(speak_res.get('ok'))
        status = 'done' if ok else 'failed'
        error = '' if ok else str(speak_res.get('error') or '播报失败')
        result = {
            'engine': speak_res.get('engine'),
            'device': speak_res.get('device'),
            'bytes': speak_res.get('bytes'),
            'text_chars': int(speak_res.get('text_chars') or len(text_in)),
            'stage': str(speak_res.get('stage') or ''),
            'attempts': list(speak_res.get('attempts') or [])[:4],
            'loud': bool(loud),
            'loud_applied': changed_volume,
            'loud_result': loud_result,
            'duration_ms': int(max(0.0, finished - now) * 1000),
        }
        rec = self.store.update_action(
            action_id, status=status, result=result, restore=restore, error=error,
            finished_at=finished,
        )

        if ok:
            try:
                self.service.ingest(
                    'speech.spoken',
                    {'text': text_in[:120], 'engine': result.get('engine'), 'chars': len(text_in),
                     'loud': bool(loud), 'action_id': action_id, 'source': source,
                     'restore_ok': restore.get('ok')},
                    node=node_key, source='action', dedupe_key=f'speech:{action_id}',
                )
            except Exception:  # noqa: BLE001
                logger.debug('语音事件入总线失败', exc_info=True)

        code = 'ok' if ok else ('synthesize' if result['stage'] == 'synthesize'
                                else 'play' if result['stage'] == 'play' else 'failed')
        return {
            'ok': ok, 'code': code, 'status': status, 'action_id': action_id,
            'text': text_in, 'source': source, 'engine': result.get('engine'),
            'device': result.get('device'), 'restore': restore, 'loud': bool(loud),
            'loud_result': loud_result, 'lease_id': lease_id, 'ttl_seconds': ttl,
            'volume_snapshot': {k: snapshot.get(k) for k in ('supported', 'backend', 'level', 'muted')},
            'duration_ms': result['duration_ms'], 'error': error or None, 'action': rec,
        }

    def _apply_loud(self, volume: Any, snapshot: Dict[str, Any], level: int) -> Dict[str, Any]:
        """播报前临时把音量提到 ``level``，快照为静音时同时取消静音（播完由 restore 还原）。"""
        detail: Dict[str, Any] = {}
        try:
            detail['level'] = volume.set_level(level)
        except Exception as exc:  # noqa: BLE001
            detail['level'] = {'ok': False, 'error': str(exc)[:120]}
        if snapshot.get('muted'):
            try:
                detail['unmute'] = volume.set_muted(False)
            except Exception as exc:  # noqa: BLE001
                detail['unmute'] = {'ok': False, 'error': str(exc)[:120]}
        return detail

    # -- 过期租约恢复（慢循环调用） --------------------------------------
    def recover_expired_leases(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """租约到期仍未归还（例如进程在播报中途崩溃）：按快照恢复现场并记账。"""
        now = float(now if now is not None else self._clock())
        try:
            expired = self.store.expire_leases(now)
        except Exception:  # noqa: BLE001
            logger.warning('检查过期租约失败', exc_info=True)
            return []
        recovered: List[Dict[str, Any]] = []
        for lease in expired:
            if not isinstance(lease, dict) or lease.get('restore_result'):
                continue
            snapshot = lease.get('snapshot') if isinstance(lease.get('snapshot'), dict) else {}
            volume_snap = snapshot.get('volume')
            if not snapshot.get('loud') or not isinstance(volume_snap, dict) or not volume_snap.get('supported'):
                continue
            with self._volume_lock:
                try:
                    restore = self._volume_controller().restore(volume_snap)
                except Exception as exc:  # noqa: BLE001
                    restore = {'ok': False, 'error': str(exc)[:120]}
            if not isinstance(restore, dict):
                restore = {'ok': False, 'error': '恢复音量返回了异常结果'}
            try:
                self.store.set_lease_restore(lease.get('id') or '', restore)
            except Exception:  # noqa: BLE001
                logger.warning('记录租约恢复结果失败', exc_info=True)
            action_id = str(snapshot.get('action_id') or '')
            if action_id:
                try:
                    self.store.update_action(
                        action_id, status='recovered', restore=restore, finished_at=now,
                        error='租约到期，已由慢循环按快照恢复现场音量',
                    )
                except Exception:  # noqa: BLE001
                    logger.warning('更新被恢复动作账本失败', exc_info=True)
            recovered.append({'lease_id': lease.get('id'), 'action_id': action_id, 'restore': restore})
        return recovered

    # -- 动作：通知管理员（L1） -----------------------------------------
    def notify_admin(self, *, title: str = '', content: str = '', level: str = 'warning',
                     meta: Optional[Dict[str, Any]] = None, requested_by: str = 'admin',
                     event_type: str = 'mind_alert') -> Dict[str, Any]:
        """把一条带证据的通知交给通知中心（订阅规则为 ``mind_alert`` 的启用渠道）。"""
        spec = ACTION_CATALOG['notify.admin']
        title = str(title or '').strip()[:120]
        content = str(content or '').strip()[:1500]
        level = str(level or 'warning').strip().lower()
        if level not in ('info', 'warning', 'critical'):
            level = 'warning'
        event_type = str(event_type or 'mind_alert').strip() or 'mind_alert'
        action_id = self._new_id('act')
        now = float(self._clock())
        params = {'title': title, 'level': level, 'event_type': event_type,
                  'content_chars': len(content)}
        if not title or not content:
            error = '通知缺少标题或正文'
            rec = self.store.create_action(
                action_id, 'notify.admin', spec['risk'], '', status='failed', text=title,
                params=params, requested_by=requested_by, ts=now, error=error,
            )
            return {'ok': False, 'code': 'invalid', 'action_id': action_id, 'error': error, 'action': rec}
        if self.service.paused:
            error = '认知运行时已暂停（急停），不执行动作'
            rec = self.store.create_action(
                action_id, 'notify.admin', spec['risk'], '', status='denied', text=title,
                params=params, requested_by=requested_by, ts=now, error=error,
            )
            return {'ok': False, 'code': 'paused', 'action_id': action_id, 'error': error, 'action': rec}

        center = self._notify()
        channels: Dict[str, bool] = {}
        error = ''
        if center is None:
            error = '通知中心未初始化，无法发送通知'
        else:
            try:
                try:
                    from notify import Event  # noqa: PLC0415
                except Exception:  # noqa: BLE001
                    from notify.base import Event  # noqa: PLC0415
                dispatched = center.dispatch(Event(
                    type=event_type, level=level, title=title, content=content,
                    meta=dict(meta or {}),
                ))
                channels = dict(dispatched or {})
            except Exception as exc:  # noqa: BLE001
                error = f'通知分发异常：{str(exc)[:160]}'
            if not error and not channels:
                error = f'没有匹配到启用的通知渠道：请在通知设置中为事件类型 {event_type} 配置订阅并启用渠道'
            elif not error and not any(channels.values()):
                error = '通知渠道均发送失败'
        ok = bool(channels) and any(channels.values()) and not error
        finished = float(self._clock())
        result = {'channels': channels, 'level': level, 'event_type': event_type,
                  'duration_ms': int(max(0.0, finished - now) * 1000)}
        rec = self.store.create_action(
            action_id, 'notify.admin', spec['risk'], '', status='done' if ok else 'failed',
            text=title, params=params, result=result, requested_by=requested_by,
            ts=now, error=error,
        )
        rec = self.store.update_action(action_id, finished_at=finished)
        return {'ok': ok, 'code': 'ok' if ok else 'failed', 'action_id': action_id,
                'status': 'done' if ok else 'failed', 'channels': channels,
                'error': error or None, 'action': rec}
