"""行动层：风险分级、权限模型、动作账本、租约与快照恢复、生成式语音播报、常设规则与审批、通知管理员。

对应设计文档 ``docs/cognitive-runtime-design.md`` 第 9–11 节。硬约束：

- **权限模型**：认知运行时默认是**普通用户权限**（``user``），只能做 L0–L2；管理员可在页面
  「授权并持久启用管理员权限」，授权写入设置跨重启保留、可随时收回、全程入账。L3 动作需要
  ``admin`` 授权，且仍须命中常设规则或经人工审批；另会如实报告进程的操作系统权限（``os.elevated``），
  涉及系统级操作而进程未提权时明确拒绝，不尝试绕过系统权限；
- **L0/L1** 只读或轻可逆：权限内直接做，写账本；
- **L2** 有影响但可逆：必须「先快照 + 租约 + 自动恢复 + 审计」；
- **L3** 不可逆 / 高影响：默认需人工批准，或仅命中管理员事先建立的**常设规则**才自动放行；
  无预设话术：规则只保存「情境描述」，发言文本仍由模型按当下情境现场生成；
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

from .events import event_label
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
        'required_privilege': 'user', 'auto_allowed': False,
        'side_effects': ['扬声器播放（现场可听见）', 'loud=True 时临时调整本机音量/取消静音，播完恢复'],
        'audit_fields': ['text', 'engine', 'lease_id', 'snapshot', 'restore', 'duration_ms'],
    },
    'notify.admin': {
        'risk': 'L1', 'label': '经通知中心向管理员订阅渠道发送通知（附证据）',
        'reversible': True, 'requires_lease': False, 'implemented': True,
        'required_privilege': 'user', 'auto_allowed': True,
        'side_effects': ['向通知中心为 mind_alert 配置的启用渠道推送消息'],
        'audit_fields': ['title', 'level', 'channels'],
    },
    'speak.warn': {
        'risk': 'L3', 'label': '常设规则 / 人工批准下的现场警示或驱离喊话（现场生成文本 + TTS）',
        'reversible': True, 'requires_lease': True, 'implemented': True,
        'required_privilege': 'admin', 'auto_allowed': True,
        'side_effects': ['扬声器现场喊话（现场可听见）', '默认临时提高音量并取消静音，播完恢复原状态'],
        'audit_fields': ['text', 'engine', 'lease_id', 'snapshot', 'restore', 'rule_id', 'approved_by'],
    },
    'speak.live': {
        'risk': 'L3', 'label': '与现场人员实时对话 / 驱离喊话',
        'reversible': False, 'requires_lease': True, 'implemented': False,
        'required_privilege': 'admin', 'auto_allowed': False,
        'side_effects': ['现场扩音对话', '需要现场语音采集、常设规则授权与人工交回机制（阶段 3）'],
        'audit_fields': ['turns', 'recording', 'lease_id'],
    },
}

# ---------------------------------------------------------------------------
# 权限模型：默认普通用户；管理员可授权并持久启用管理员权限（可收回、入账）
# ---------------------------------------------------------------------------

PRIVILEGE_LEVELS: Dict[str, int] = {'user': 0, 'admin': 1}
PRIVILEGE_LABELS: Dict[str, str] = {'user': '普通用户', 'admin': '管理员（已授权）'}
ADMIN_GRANT_SETTING_KEY = 'admin_grant'


def detect_os_privilege() -> Dict[str, Any]:
    """报告当前进程的操作系统权限（Windows: IsUserAnAdmin；POSIX: euid==0）。"""
    info: Dict[str, Any] = {'elevated': False, 'platform': os.name, 'user': '', 'detail': '普通用户'}
    try:
        import getpass  # noqa: PLC0415
        info['user'] = getpass.getuser()
    except Exception:  # noqa: BLE001
        pass
    try:
        if os.name == 'nt':
            import ctypes  # noqa: PLC0415
            info['elevated'] = bool(ctypes.windll.shell32.IsUserAnAdmin())
        else:
            info['elevated'] = bool(os.geteuid() == 0)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        info['error'] = str(exc)[:120]
    info['detail'] = '管理员' if info['elevated'] else '普通用户'
    return info


_RULE_PLACEHOLDER = re.compile(r'\{(\w+)\}')


def _format_rule_text(template: str, fields: Dict[str, Any]) -> str:
    """把常设规则情境/通知模板里的 {node} {subject} {event_label} {hour} {salience} 占位符替换为事实值。"""
    def repl(match: re.Match) -> str:
        key = match.group(1)
        return str(fields.get(key, '')) if key in fields else match.group(0)
    return _RULE_PLACEHOLDER.sub(repl, str(template or ''))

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
    """认知运行时的行动层：权限闸门、L1 通知 / L2 播报 / L3 规则与审批、全部入动作账本。"""

    def __init__(self, service: Any, *, speech: Any = None, volume: Any = None,
                 notify_center: Any = None, clock: Optional[Callable[[], float]] = None,
                 os_privilege: Optional[Dict[str, Any]] = None) -> None:
        self.service = service
        self.store = service.store
        self._speech = speech
        self._volume = volume
        self._notify_center = notify_center
        self._clock = clock or getattr(service, '_clock', time.time)
        self._volume_lock = threading.Lock()
        self._os_privilege = dict(os_privilege) if isinstance(os_privilege, dict) else None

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

    # -- 权限模型：默认普通用户；用户可授权并持久启用管理员权限 -----------
    def os_privilege(self) -> Dict[str, Any]:
        """当前进程的操作系统权限（只读报告，不等同于 Mind 的授权级别）。"""
        if self._os_privilege is not None:
            return dict(self._os_privilege)
        return detect_os_privilege()

    def admin_grant(self) -> Dict[str, Any]:
        grant = self._setting(ADMIN_GRANT_SETTING_KEY, {})
        return dict(grant) if isinstance(grant, dict) else {}

    def privilege_level(self) -> str:
        return 'admin' if self.admin_grant().get('granted') else 'user'

    def privilege_status(self) -> Dict[str, Any]:
        grant = self.admin_grant()
        level = self.privilege_level()
        return {
            'level': level,
            'label': PRIVILEGE_LABELS.get(level, level),
            'granted': bool(grant.get('granted')),
            'granted_by': str(grant.get('granted_by') or ''),
            'granted_at': float(grant.get('granted_at') or 0),
            'revoked_by': str(grant.get('revoked_by') or ''),
            'revoked_at': float(grant.get('revoked_at') or 0),
            'note': str(grant.get('note') or ''),
            'levels': dict(PRIVILEGE_LABELS),
            'os': self.os_privilege(),
            'policy': (
                '默认普通用户权限：只能执行 L0–L2（通知、单次播报）。'
                '管理员授权后持久获得管理员权限（跨重启保留，可随时收回）：可执行 L3 动作，'
                '或命中常设规则自动处置；L3 仍需审批或规则放行，且不会绕过操作系统的权限限制。'
            ),
        }

    def configure_privilege(self, *, grant: bool, requested_by: str = 'admin',
                            note: str = '') -> Dict[str, Any]:
        """管理员授权 / 收回 Mind 的管理员权限；持久保存于设置并写入动作账本。"""
        now = float(self._clock())
        grant = bool(grant)
        previous = self.admin_grant()
        value: Dict[str, Any] = {
            'granted': grant,
            'granted_by': str(requested_by or 'admin') if grant else str(previous.get('granted_by') or ''),
            'granted_at': now if grant else float(previous.get('granted_at') or 0),
            'updated_at': now,
            'note': str(note or '')[:200],
        }
        if not grant:
            value['revoked_by'] = str(requested_by or 'admin')
            value['revoked_at'] = now
        try:
            self.service._set(ADMIN_GRANT_SETTING_KEY, value)
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'code': 'failed', 'error': f'保存授权失败：{str(exc)[:120]}'}
        action_id = self._new_id('act')
        action_key = 'privilege.grant' if grant else 'privilege.revoke'
        summary = ('授权认知运行时持久使用管理员权限' if grant else '收回认知运行时的管理员权限')
        if str(note or '').strip():
            summary += f'：{str(note).strip()[:80]}'
        self.store.create_action(
            action_id, action_key, 'L3', 'local', status='done', text=summary,
            params={'granted': grant, 'requested_by': str(requested_by or 'admin')},
            result={'level': self.privilege_level()}, requested_by=str(requested_by or 'admin'), ts=now,
        )
        self.store.update_action(action_id, finished_at=now)
        return {'ok': True, 'action_id': action_id, 'privilege': self.privilege_status()}

    def _privilege_denied(self, action_key: str) -> Optional[Dict[str, Any]]:
        """检查 Mind 当前授权级别是否满足动作要求；不满足返回拒绝结果，不满足时为 None。"""
        spec = ACTION_CATALOG.get(action_key) or {}
        need = str(spec.get('required_privilege') or 'user')
        level = self.privilege_level()
        if PRIVILEGE_LEVELS.get(level, 0) >= PRIVILEGE_LEVELS.get(need, 0):
            return None
        return {
            'ok': False, 'code': 'privilege_required',
            'error': (f'动作 {action_key} 需要管理员权限（当前为{PRIVILEGE_LABELS.get(level, level)}）；'
                      '请管理员在「认知运行时」页面授权并持久启用管理员权限后再试'),
        }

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

    # -- 动作：语音播报（L2 手动 / L3 规则与审批） ------------------------
    def speak(self, *, text: str = '', situation: str = '', purpose: str = 'announce',
              node: str = '', loud: bool = False, ttl_seconds: Optional[float] = None,
              requested_by: str = 'admin', allow_provider: bool = True,
              player: Optional[Callable[[bytes], Dict[str, Any]]] = None,
              rule_id: str = '', approved_by: str = '') -> Dict[str, Any]:
        """L2 生成式语音播报：管理员手动触发（普通用户权限即可），现场生成文本 + TTS + 租约/快照/恢复。"""
        return self._run_speak('speak', text=text, situation=situation, purpose=purpose,
                               node=node, loud=loud, ttl_seconds=ttl_seconds,
                               requested_by=requested_by, allow_provider=allow_provider,
                               player=player, rule_id=rule_id, approved_by=approved_by)

    def speak_warn(self, *, text: str = '', situation: str = '', purpose: str = 'warn',
                   node: str = '', loud: bool = True, ttl_seconds: Optional[float] = None,
                   requested_by: str = 'admin', allow_provider: bool = True,
                   player: Optional[Callable[[bytes], Dict[str, Any]]] = None,
                   rule_id: str = '', approved_by: str = '') -> Dict[str, Any]:
        """L3 现场警示 / 驱离喊话：需要管理员权限，仅限常设规则自动触发或人工审批后执行。

        文本仍然不预置：只传情境描述，由模型现场生成；默认提高音量并在播完恢复。
        """
        return self._run_speak('speak.warn', text=text, situation=situation, purpose=purpose,
                               node=node, loud=loud, ttl_seconds=ttl_seconds,
                               requested_by=requested_by, allow_provider=allow_provider,
                               player=player, rule_id=rule_id, approved_by=approved_by)

    def _run_speak(self, action_key: str, *, text: str = '', situation: str = '',
                   purpose: str = 'announce', node: str = '', loud: bool = False,
                   ttl_seconds: Optional[float] = None, requested_by: str = 'admin',
                   allow_provider: bool = True,
                   player: Optional[Callable[[bytes], Dict[str, Any]]] = None,
                   rule_id: str = '', approved_by: str = '', action_id: str = '') -> Dict[str, Any]:
        """现场生成（或使用给定文本）→ TTS 合成 → 租约播放 → 恢复音量 → 入账。"""
        spec = ACTION_CATALOG.get(action_key) or ACTION_CATALOG['speak']
        risk = spec['risk']
        now = float(self._clock())
        node_key = str(node or 'local').strip() or 'local'
        action_id = str(action_id or '') or self._new_id('act')
        text_in = str(text or '').strip()
        source = 'provided' if text_in else 'llm'
        params = {'purpose': str(purpose), 'loud': bool(loud),
                  'source': source, 'node': node_key}
        if rule_id:
            params['rule_id'] = str(rule_id)

        # 0) 权限闸门：默认普通用户只能做 L2；L3（speak.warn）需要管理员持久授权
        denied = self._privilege_denied(action_key)
        if denied is not None:
            rec = self.store.create_action(
                action_id, action_key, risk, node_key, status='denied', text=text_in,
                params=params, requested_by=requested_by, rule_id=rule_id, ts=now,
                error=denied['error'],
            )
            return {'ok': False, 'code': 'privilege_required', 'action_id': action_id,
                    'error': denied['error'], 'action': rec}

        # 1) 急停：拒绝执行，但入账
        if self.service.paused:
            rec = self.store.create_action(
                action_id, action_key, risk, node_key, status='denied', text=text_in,
                params=params, requested_by=requested_by, rule_id=rule_id, ts=now,
                error='认知运行时已暂停（急停），不执行动作',
            )
            return {'ok': False, 'code': 'paused', 'action_id': action_id,
                    'error': '认知运行时已暂停（急停），不执行动作', 'action': rec}

        # 2) 没有给定文本 → 让模型按情境现场生成（绝无预设话术）
        if not text_in:
            gen = self.generate_text(purpose=purpose, situation=situation)
            if not gen.get('ok'):
                rec = self.store.create_action(
                    action_id, action_key, risk, node_key, status='failed', text='',
                    params=params, requested_by=requested_by, rule_id=rule_id, ts=now,
                    error=str(gen.get('error') or '生成发言文本失败'),
                )
                return {'ok': False, 'code': str(gen.get('code') or 'llm_failed'),
                        'action_id': action_id, 'error': gen.get('error'), 'action': rec}
            text_in = gen['text']

        # 3) 合成前自检
        ok, detail = check_speech_text(text_in, max_chars=MAX_SPEECH_TEXT_CHARS)
        if not ok:
            rec = self.store.create_action(
                action_id, action_key, risk, node_key, status='failed', text=text_in[:200],
                params=params, requested_by=requested_by, rule_id=rule_id, ts=now, error=detail,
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
                action_id, action_key, risk, node_key, status='blocked', text=text_in,
                params=params, snapshot={'volume': snapshot}, requested_by=requested_by,
                rule_id=rule_id, ts=now, error=error,
            )
            return {'ok': False, 'code': 'lease_busy', 'action_id': action_id,
                    'error': error, 'action': rec}

        params['ttl_seconds'] = ttl
        self.store.create_action(
            action_id, action_key, risk, node_key, status='executing', text=text_in,
            params=params, snapshot={'volume': snapshot}, lease_id=lease_id,
            requested_by=requested_by, rule_id=rule_id, ts=now,
        )
        if approved_by:
            self.store.update_action(action_id, approved_by=str(approved_by), approved_at=now)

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
                     event_type: str = 'mind_alert', rule_id: str = '') -> Dict[str, Any]:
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
                params=params, requested_by=requested_by, rule_id=rule_id, ts=now, error=error,
            )
            return {'ok': False, 'code': 'invalid', 'action_id': action_id, 'error': error, 'action': rec}
        if self.service.paused:
            error = '认知运行时已暂停（急停），不执行动作'
            rec = self.store.create_action(
                action_id, 'notify.admin', spec['risk'], '', status='denied', text=title,
                params=params, requested_by=requested_by, rule_id=rule_id, ts=now, error=error,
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
            rule_id=rule_id, ts=now, error=error,
        )
        rec = self.store.update_action(action_id, finished_at=finished)
        return {'ok': ok, 'code': 'ok' if ok else 'failed', 'action_id': action_id,
                'status': 'done' if ok else 'failed', 'channels': channels,
                'error': error or None, 'action': rec}

    # -- L3 审批流：提出 → 待批准 → 批准执行 / 拒绝 ------------------------
    def propose(self, action_key: str, *, situation: str = '', text: str = '',
                purpose: str = '', loud: Optional[bool] = None, node: str = '',
                reason: str = '', requested_by: str = 'mind', rule_id: str = '') -> Dict[str, Any]:
        """提出一个需人工批准的 L3 动作请求（目前为 speak.warn）。"""
        spec = ACTION_CATALOG.get(str(action_key or ''))
        if not spec:
            return {'ok': False, 'code': 'invalid', 'error': f'未知动作：{action_key}'}
        if not spec.get('implemented'):
            return {'ok': False, 'code': 'invalid', 'error': f'动作 {action_key} 尚未接入执行器（阶段 3）'}
        if spec.get('risk') != 'L3':
            return {'ok': False, 'code': 'invalid', 'error': '只有 L3 动作需要审批；L1/L2 动作可直接执行'}
        if str(action_key) != 'speak.warn':
            return {'ok': False, 'code': 'invalid', 'error': f'动作 {action_key} 暂不支持审批流'}
        text_in = str(text or '').strip()
        situation_text = str(situation or '').strip()[:600]
        if not text_in and not situation_text:
            return {'ok': False, 'code': 'invalid', 'error': '需要提供情境描述 situation 或直接提供 text'}
        now = float(self._clock())
        action_id = self._new_id('act')
        params = {'situation': situation_text, 'text': text_in[:MAX_SPEECH_TEXT_CHARS],
                  'purpose': str(purpose or 'warn'), 'loud': bool(True if loud is None else loud),
                  'node': str(node or ''), 'reason': str(reason or '')[:300]}
        rec = self.store.create_action(
            action_id, 'speak.warn', 'L3', str(node or 'local'), status='pending',
            text=text_in[:MAX_SPEECH_TEXT_CHARS], params=params, requested_by=requested_by,
            rule_id=rule_id, ts=now,
        )
        return {'ok': True, 'action_id': action_id, 'status': 'pending', 'action': rec}

    def approve(self, action_id: str, approver: str = 'admin', *, note: str = '') -> Dict[str, Any]:
        """批准一条待批准的 L3 动作并立即执行（权限不足时拒绝并入账）。"""
        rec = self.store.get_action(str(action_id or ''))
        if rec is None:
            return {'ok': False, 'code': 'not_found', 'error': '动作记录不存在'}
        if rec.get('status') != 'pending':
            return {'ok': False, 'code': 'invalid', 'error': f"动作状态为 {rec.get('status')}，不可审批"}
        now = float(self._clock())
        denied = self._privilege_denied(str(rec.get('action') or ''))
        if denied is not None:
            self.store.update_action(
                action_id, status='denied', approved_by=str(approver or 'admin'), approved_at=now,
                finished_at=now, error=denied['error'],
            )
            return {'ok': False, 'action_id': action_id, 'code': 'privilege_required',
                    'error': denied['error'], 'action': self.store.get_action(action_id)}
        params = rec.get('params') or {}
        if rec.get('action') != 'speak.warn':
            return {'ok': False, 'code': 'invalid', 'error': f"动作 {rec.get('action')} 暂不支持审批执行"}
        note_text = str(note or '').strip()[:200]
        result = self._run_speak(
            'speak.warn', text=str(params.get('text') or ''),
            situation=str(params.get('situation') or ''),
            purpose=str(params.get('purpose') or 'warn'), node=str(params.get('node') or ''),
            loud=bool(params.get('loud', True)), requested_by=str(rec.get('requested_by') or approver),
            rule_id=str(rec.get('rule_id') or ''), approved_by=str(approver or 'admin'),
            action_id=action_id,
        )
        if note_text and result.get('action_id'):
            # _run_speak 会以执行时的参数覆盖同一动作记录，这里把审批备注补回去
            current = self.store.get_action(action_id) or {}
            merged = dict(current.get('params') or {})
            merged['approve_note'] = note_text
            self.store.update_action(action_id, params=merged)
            if isinstance(result.get('action'), dict):
                result['action'] = self.store.get_action(action_id) or result['action']
        return result

    def deny(self, action_id: str, approver: str = 'admin', *, note: str = '') -> Dict[str, Any]:
        rec = self.store.get_action(str(action_id or ''))
        if rec is None:
            return {'ok': False, 'code': 'not_found', 'error': '动作记录不存在'}
        if rec.get('status') != 'pending':
            return {'ok': False, 'code': 'invalid', 'error': f"动作状态为 {rec.get('status')}，不可审批"}
        now = float(self._clock())
        error = '审批人拒绝' + (f'：{str(note).strip()[:120]}' if str(note or '').strip() else '')
        updated = self.store.update_action(
            action_id, status='denied', approved_by=str(approver or 'admin'), approved_at=now,
            finished_at=now, error=error,
        )
        return {'ok': True, 'action_id': action_id, 'status': 'denied', 'action': updated}

    # -- 常设规则：管理员事先建立的授权策略（可审计、可停用、可删除） -------
    _RULE_ALLOWED_PARAMS = {
        'speak.warn': ('situation', 'purpose', 'loud', 'node'),
        'notify.admin': ('title', 'content', 'level'),
    }
    _RULE_FORBIDDEN_PARAMS = ('text',)

    def create_rule(self, *, name: str = '', event_type: str = '', action: str = '',
                    conditions: Optional[Dict[str, Any]] = None,
                    action_params: Optional[Dict[str, Any]] = None,
                    cooldown_seconds: float = 300, max_per_hour: int = 3,
                    enabled: bool = True, requested_by: str = 'admin') -> Dict[str, Any]:
        event_type = str(event_type or '').strip()
        action_key = str(action or '').strip()
        if not event_type:
            return {'ok': False, 'code': 'invalid', 'error': '常设规则缺少事件类型 event_type'}
        spec = ACTION_CATALOG.get(action_key)
        if not spec or not spec.get('auto_allowed') or not spec.get('implemented'):
            return {'ok': False, 'code': 'invalid',
                    'error': '该动作不支持由常设规则自动触发（支持：speak.warn、notify.admin）'}
        if action_key not in self._RULE_ALLOWED_PARAMS:
            return {'ok': False, 'code': 'invalid', 'error': f'动作 {action_key} 暂不支持常设规则'}
        raw_params = action_params if isinstance(action_params, dict) else {}
        for bad in self._RULE_FORBIDDEN_PARAMS:
            if bad in raw_params:
                return {'ok': False, 'code': 'invalid',
                        'error': '常设规则不允许预设发言文本（无预设话术）：请只填写情境描述 situation，由模型现场生成'}
        clean_params: Dict[str, Any] = {}
        for key in self._RULE_ALLOWED_PARAMS[action_key]:
            if key in raw_params and raw_params[key] not in (None, ''):
                clean_params[key] = raw_params[key]
        if action_key == 'speak.warn':
            situation = str(clean_params.get('situation') or '').strip()[:500]
            if not situation:
                return {'ok': False, 'code': 'invalid',
                        'error': '现场喊话规则需要情境描述 situation（模型据此现场生成发言，不存固定话术）'}
            clean_params['situation'] = situation
            clean_params['purpose'] = str(clean_params.get('purpose') or 'warn')
            clean_params['loud'] = bool(clean_params.get('loud', True))
        else:  # notify.admin
            title = str(clean_params.get('title') or '').strip()[:120]
            content = str(clean_params.get('content') or '').strip()[:1000]
            if not content:
                return {'ok': False, 'code': 'invalid', 'error': '通知规则需要正文模板 content'}
            clean_params['title'] = title or f'认知运行时告警：{event_label(event_type)}'
            clean_params['content'] = content
            level = str(clean_params.get('level') or 'warning').strip().lower()
            clean_params['level'] = level if level in ('info', 'warning', 'critical') else 'warning'
        cond_in = conditions if isinstance(conditions, dict) else {}
        cond: Dict[str, Any] = {}
        if cond_in.get('min_salience') not in (None, ''):
            try:
                cond['min_salience'] = max(0.0, min(1.0, float(cond_in['min_salience'])))
            except (TypeError, ValueError):
                return {'ok': False, 'code': 'invalid', 'error': 'min_salience 必须是 0–1 的数字'}
        node = str(cond_in.get('node') or '').strip()
        if node:
            cond['node'] = node
        hours = cond_in.get('hours')
        if isinstance(hours, (list, tuple)) and hours:
            try:
                clean_hours = sorted({int(h) for h in hours if 0 <= int(h) <= 23})
            except (TypeError, ValueError):
                return {'ok': False, 'code': 'invalid', 'error': 'hours 必须是 0–23 的整数列表'}
            if clean_hours:
                cond['hours'] = clean_hours
        payload = cond_in.get('payload')
        if isinstance(payload, dict) and payload:
            cond['payload'] = {str(k): v for k, v in payload.items() if isinstance(v, (str, int, float, bool))}
        try:
            cooldown = max(0.0, min(86400.0, float(cooldown_seconds)))
        except (TypeError, ValueError):
            cooldown = 300.0
        try:
            cap = max(1, min(100, int(max_per_hour)))
        except (TypeError, ValueError):
            cap = 3
        rule_id = self._new_id('rule')
        now = float(self._clock())
        rec = self.store.create_rule(
            rule_id, str(name or '').strip()[:80] or f'{event_label(event_type)} → {spec["label"]}',
            event_type, action_key, conditions=cond, action_params=clean_params,
            cooldown_seconds=cooldown, max_per_hour=cap, enabled=bool(enabled),
            created_by=str(requested_by or 'admin'), now=now,
        )
        return {'ok': True, 'rule': rec}

    def toggle_rule(self, rule_id: str, enabled: bool) -> Dict[str, Any]:
        rec = self.store.set_rule_enabled(str(rule_id or ''), bool(enabled), now=float(self._clock()))
        if rec is None:
            return {'ok': False, 'code': 'not_found', 'error': '常设规则不存在'}
        return {'ok': True, 'rule': rec}

    def delete_rule(self, rule_id: str) -> Dict[str, Any]:
        if not self.store.delete_rule(str(rule_id or '')):
            return {'ok': False, 'code': 'not_found', 'error': '常设规则不存在'}
        return {'ok': True, 'rule_id': str(rule_id)}

    @staticmethod
    def _rule_skip_reason(rule: Dict[str, Any], event: Any, salience: Any) -> str:
        if str(rule.get('event_type') or '') != event.type:
            return 'event_type'
        cond = rule.get('conditions') or {}
        node = str(cond.get('node') or '').strip()
        if node and event.node != node:
            return 'node'
        hours = cond.get('hours')
        if isinstance(hours, list) and hours:
            try:
                if event.hour not in {int(h) for h in hours}:
                    return 'hours'
            except (TypeError, ValueError):
                return 'hours'
        payload_cond = cond.get('payload')
        if isinstance(payload_cond, dict):
            for key, expected in payload_cond.items():
                if (event.payload or {}).get(key) != expected:
                    return f'payload.{key}'
        if cond.get('min_salience') is not None:
            try:
                score = float(getattr(salience, 'score', salience))
            except (TypeError, ValueError):
                score = 0.0
            if score < float(cond['min_salience']):
                return 'min_salience'
        return ''

    def evaluate_rules(self, event: Any, salience: Any = None,
                       context: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """在一条事件完成审议后评估常设规则；命中则按规则自动执行动作（带权限、冷却与频次限制）。"""
        if getattr(event, 'source', '') == 'action':
            return []  # 动作自身回写的事件不再触发规则，防止递归
        try:
            rules = self.store.list_rules(enabled_only=True)
        except Exception:  # noqa: BLE001
            logger.warning('读取常设规则失败', exc_info=True)
            return []
        now = float(self._clock())
        results: List[Dict[str, Any]] = []
        for rule in rules:
            skip = self._rule_skip_reason(rule, event, salience)
            if skip:
                continue
            rule_id = str(rule.get('id') or '')
            try:
                cooldown = float(rule.get('cooldown_seconds') or 0)
                if cooldown > 0 and self.store.count_rule_actions(rule_id, since=now - cooldown) > 0:
                    continue
                cap = int(rule.get('max_per_hour') or 1)
                if self.store.count_rule_actions(rule_id, since=now - 3600) >= cap:
                    continue
                outcome = self._execute_rule_action(rule, event, salience, context or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning('常设规则执行失败：%s', rule_id, exc_info=True)
                outcome = {'ok': False, 'code': 'failed', 'error': str(exc)[:160]}
            entry = {'rule_id': rule_id, 'rule_name': rule.get('name') or '',
                     'action': rule.get('action') or '',
                     'outcome': {k: outcome.get(k) for k in
                                 ('ok', 'code', 'action_id', 'status', 'text', 'error')
                                 if outcome.get(k) is not None}}
            if outcome.get('action_id'):
                entry['action_id'] = outcome.get('action_id')
            results.append(entry)
        return results

    def _execute_rule_action(self, rule: Dict[str, Any], event: Any, salience: Any,
                             context: Dict[str, Any]) -> Dict[str, Any]:
        action_key = str(rule.get('action') or '')
        params = rule.get('action_params') or {}
        rule_id = str(rule.get('id') or '')
        try:
            score = float(getattr(salience, 'score', salience))
        except (TypeError, ValueError):
            score = 0.0
        fields = {
            'node': event.node or '云端/本机', 'event_type': event.type,
            'event_label': event_label(event.type),
            'subject': str((event.payload or {}).get('subject') or ''),
            'hour': f'{event.hour:02d}', 'salience': f'{score:.2f}',
            'thought': str(context.get('thought') or '')[:200],
        }
        if action_key == 'speak.warn':
            template = str(params.get('situation') or '').strip()
            if not template:
                template = '{event_label}：节点 {node}（显著度 {salience}）'
            situation = _format_rule_text(template, fields)[:600]
            return self.speak_warn(
                text='', situation=situation,
                purpose=str(params.get('purpose') or 'warn'),
                node=str(params.get('node') or event.node or ''),
                loud=bool(params.get('loud', True)),
                requested_by=f'rule:{rule_id}', rule_id=rule_id,
            )
        if action_key == 'notify.admin':
            title = _format_rule_text(str(params.get('title') or ''), fields) or f'认知运行时告警：{event_label(event.type)}'
            content = _format_rule_text(str(params.get('content') or ''), fields)
            if not content.strip():
                content = f'{event_label(event.type)} @ {fields["node"]}（显著度 {fields["salience"]}）'
            return self.notify_admin(
                title=title[:120], content=content[:1500],
                level=str(params.get('level') or 'warning'),
                meta={'rule_id': rule_id, 'event_id': event.event_id},
                requested_by=f'rule:{rule_id}', rule_id=rule_id,
            )
        return {'ok': False, 'code': 'invalid', 'error': f'动作 {action_key} 不支持由常设规则触发'}
