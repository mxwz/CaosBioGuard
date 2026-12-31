"""边缘终端主屏「无感认证」状态机与被动采集监听。

设计目标：
- 单一因子（仅指纹 / 仅人脸 / 仅 NFC 等）与嵌套组合（如 ``NFC 且（人脸 或 指纹）``）都无需
  点击按钮或逐个弹窗确认：主屏常驻感知摄像头人脸、Live 20R 指纹采集器与 NFC 读卡器，
  按策略任意顺序刷脸 / 按指纹 / 贴 NFC，条件满足即自动放行；
- 只做「被动可采集」因子（face / nfc / fingerprint）的无感自动判定；含签名 / 声纹口令
  的策略仍回落到显式核验面板（这些因子必须签字或朗读，本质上无法无感）；
  （动态码 TOTP 仅用于云端 Web 管理后台登录二次验证，不参与门禁通行策略/边缘主屏核验）
- 同一时刻只跟随一个人：换了主体立即清空上一个人的已通过因子，绝不跨人拼凑；
- 失败不缓存、可重试；会话超时自动清空，避免半截因子长期悬挂被他人续用。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from biometrics import mfa as mfa_mod
from biometrics import nfc_reader
from biometrics.mfa import (
    PolicyStore,
    describe_expr,
    evaluate_factors,
    expr_mentions,
    factor_label,
    flatten_factors,
    options_hint,
    policy_expr,
    remaining_options,
)

PASSIVE_FACTORS = ('face', 'nfc', 'fingerprint')
ACTIVE_FACTORS = ('signature', 'voice_challenge')


def passive_policy_expr(policy: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """返回仅含被动可采集因子的策略表达式；不适用（未配置/已停用/含签名或声纹）返回 None。"""
    if not isinstance(policy, dict) or not policy.get('configured', True):
        return None
    if not policy.get('enabled') or not policy.get('factors'):
        return None
    try:
        expr = policy_expr(policy)
    except Exception:
        return None
    leaves = flatten_factors(expr)
    if not leaves or any(f not in PASSIVE_FACTORS for f in leaves):
        return None
    return expr


def policy_needs_passive_factor(policy: Optional[Dict[str, Any]], factor: str) -> bool:
    """该策略是否包含某被动因子（用于决定主屏是否启动对应采集监听）。"""
    if not isinstance(policy, dict) or not policy.get('enabled') or not policy.get('factors'):
        return False
    try:
        return expr_mentions(policy_expr(policy), factor)
    except Exception:
        return False


class HidBurstDecoder:
    """USB-HID 键盘读卡器输入解码器（纯逻辑，便于单测）。

    刷卡器会在几十毫秒内连续「敲」十六进制卡号并回车；人手敲键盘间隔远大于此。
    只有整段十六进制字符满足「首尾跨度 <= 0.35s 且相邻间隔中位数 <= 25ms」才在回车时输出 UID。
    """

    MAX_SPAN = 0.35
    MAX_MEDIAN_GAP = 0.025
    MIN_HEX = 4
    MAX_HEX = 32
    RESET_GAP = 0.6

    def __init__(self) -> None:
        self._chars: List[str] = []
        self._times: List[float] = []
        self._dirty_until = 0.0
        self._last_seen = 0.0

    def reset(self) -> None:
        self._chars = []
        self._times = []
        self._dirty_until = 0.0
        self._last_seen = 0.0

    def _drop(self) -> None:
        self._chars = []
        self._times = []

    def feed_char(self, ch: str, now: Optional[float] = None) -> Optional[str]:
        """喂入一个字符；回车且判定为刷卡器高速突发时返回大写 UID，否则返回 None。"""
        now = time.monotonic() if now is None else float(now)
        if self._last_seen and (now - self._last_seen) > self.RESET_GAP:
            # 静默超过阈值：开启新的一段突发，清空上一段与污染屏蔽
            self._chars = []
            self._times = []
            self._dirty_until = 0.0
        self._last_seen = now
        c = str(ch or '')
        if now < self._dirty_until:
            # 本段突发混入了非十六进制字符：整段作废，直到静默间隔后再重新识别
            return None
        if c in ('\r', '\n'):
            if len(self._chars) < self.MIN_HEX:
                self._drop()
                return None
            recent_t = self._times[-len(self._chars):]
            span = recent_t[-1] - recent_t[0]
            diffs = sorted(max(0.0, b - a) for a, b in zip(recent_t, recent_t[1:]))
            med = diffs[len(diffs) // 2] if diffs else 999.0
            uid = ''.join(self._chars[-self.MAX_HEX:]).upper()
            self._drop()
            if span <= self.MAX_SPAN and med <= self.MAX_MEDIAN_GAP and self.MIN_HEX <= len(uid) <= self.MAX_HEX:
                return uid
            return None
        if c and c.upper() in '0123456789ABCDEF':
            self._chars.append(c.upper())
            self._times.append(now)
            if len(self._chars) > self.MAX_HEX:
                cut = len(self._chars) - self.MAX_HEX
                self._chars = self._chars[cut:]
                self._times = self._times[cut:]
        elif c:
            # 混入非十六进制可见字符：不是纯卡号突发，立刻丢弃本段并屏蔽直到静默
            self._drop()
            self._dirty_until = now + self.RESET_GAP
        return None


class SeamlessAuthState:
    """无感核验会话状态（主体 + 已通过因子 + 失败因子 + 超时）。"""

    def __init__(self, timeout_sec: float = 35.0, clock: Callable[[], float] = time.monotonic):
        self.timeout_sec = max(5.0, float(timeout_sec))
        self._clock = clock
        self.subject = ''
        self.passed: Dict[str, Dict[str, Any]] = {}
        self.failed: Dict[str, str] = {}
        self.updated_at = 0.0

    @property
    def active(self) -> bool:
        return bool(self.subject and (self.passed or self.failed))

    def is_expired(self) -> bool:
        return bool(self.subject) and (self._clock() - self.updated_at) > self.timeout_sec

    def reset(self) -> None:
        self.subject = ''
        self.passed = {}
        self.failed = {}
        self.updated_at = 0.0

    def expire_if_needed(self) -> bool:
        if self.is_expired():
            self.reset()
            return True
        return False

    def start_or_switch(self, subject: str) -> bool:
        """开始或切换到指定主体；换人时清空上一个人的全部因子。返回是否发生换人。"""
        subject = str(subject or '').strip()
        switched = bool(self.subject and subject and subject != self.subject)
        if switched or not self.subject:
            self.subject = subject
            self.passed = {}
            self.failed = {}
        elif self.is_expired():
            self.passed = {}
            self.failed = {}
        self.updated_at = self._clock()
        return switched

    def record_passed(self, subject: str, factor: str, result: Dict[str, Any]) -> None:
        self.start_or_switch(subject)
        item = dict(result or {})
        item['passed'] = True
        item['factor'] = factor
        self.passed[factor] = item
        self.failed.pop(factor, None)
        self.updated_at = self._clock()

    def record_failed(self, subject: str, factor: str, reason: str = '') -> bool:
        """记录失败；若该因子此前已通过则不降级。返回是否记录。"""
        self.start_or_switch(subject)
        self.updated_at = self._clock()
        if factor in self.passed:
            return False
        self.failed[factor] = str(reason or '核验未通过')[:160]
        return True


class SeamlessAuthEngine:
    """无感认证判定引擎：只做窄逻辑（策略校验、评估、进度/放行结果），不依赖 Qt。"""

    def __init__(self, store: Any, service: Any, policy_store: Optional[PolicyStore] = None,
                 config_manager: Any = None, timeout_sec: float = 35.0,
                 clock: Callable[[], float] = time.monotonic,
                 device_context_fn: Optional[Callable[[], Any]] = None):
        self.store = store
        self.service = service
        self.policy_store = policy_store or PolicyStore(store)
        self.config_manager = config_manager
        self.clock = clock
        self.state = SeamlessAuthState(timeout_sec=timeout_sec, clock=clock)
        self.device_context_fn = device_context_fn
        self._last_progress: Dict[str, Any] = {}

    # ---- 设备上下文 ----
    def _device_context(self):
        if callable(self.device_context_fn):
            try:
                dev = self.device_context_fn() or ('', {})
                return dev[0] if isinstance(dev, (tuple, list)) and dev else '', (
                    dev[1] if isinstance(dev, (tuple, list)) and len(dev) > 1 else {})
            except Exception:
                return '', {}
        try:
            from biometrics.device_scope import local_device_context
            dev = local_device_context(self.config_manager, getattr(self.store, 'db_path', None))
            return (dev[0] or '', dev[1] or {})
        except Exception:
            return '', {}

    def policy_for(self, subject: str) -> Dict[str, Any]:
        return self.policy_store.effective(subject)

    def reset(self) -> None:
        self.state.reset()
        self._last_progress = {}

    def expire_if_needed(self) -> bool:
        changed = self.state.expire_if_needed()
        if changed:
            self._last_progress = {}
        return changed

    def _evaluate(self, subject: str, policy: Dict[str, Any]) -> Dict[str, Any]:
        device_id, aliases = self._device_context()
        try:
            return evaluate_factors(
                self.service, self.store, subject, {}, policy=policy,
                config_manager=self.config_manager, require_face_liveness=None,
                pre_results=dict(self.state.passed),
                device_id=(device_id or None), device_aliases=aliases,
            )
        except Exception as exc:  # noqa: BLE001
            return {
                'subject': subject, 'configured': True, 'passed': False, 'done': False,
                'missing': flatten_factors(policy_expr(policy)) if policy else [],
                'results': {}, 'reason': f'核验异常：{exc}', 'remaining_options': [], 'remaining_hint': '',
            }

    def _progress_payload(self, subject: str, policy: Dict[str, Any], out: Dict[str, Any],
                          *, last_factor: str = '', last_passed: bool = True,
                          failed_reason: str = '', switched: bool = False) -> Dict[str, Any]:
        leaves = flatten_factors(policy_expr(policy))
        passed_keys = [f for f in leaves if f in self.state.passed]
        failed_keys = [f for f in leaves if f in self.state.failed and f not in self.state.passed]
        expr = policy_expr(policy)
        opts = out.get('remaining_options') if out else []
        if not isinstance(opts, list) or not opts:
            opts = remaining_options(expr, passed_keys) if not out.get('passed') else []
        hint = options_hint(opts) if opts else ''
        parts: List[str] = []
        if last_factor and not last_passed:
            parts.append(f'{factor_label(last_factor)}未通过，请重试')
        if passed_keys:
            parts.append('已通过 ' + '、'.join(factor_label(k) for k in passed_keys))
        if hint:
            parts.append('还需 ' + hint)
        guide = ' · '.join(parts) if parts else (out.get('reason') or '请按策略完成核验')
        payload = {
            'subject': subject, 'configured': True,
            'expr_text': describe_expr(expr),
            'passed_factors': passed_keys,
            'failed_factors': failed_keys,
            'remaining_options': opts, 'remaining_hint': hint,
            'guide': guide,
            'last_factor': last_factor, 'last_passed': bool(last_passed),
            'reason': out.get('reason') or '',
            'switched': bool(switched),
            'evaluation': out,
        }
        return payload

    def submit_factor(self, subject: str, factor: str, result: Dict[str, Any],
                      *, policy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """提交一个已由对应引擎核验过的因子结果。

        ``action``：
        - ``ignore``：该人员未配置策略、策略含主动因子（非无感）或不含此因子；
        - ``progress``：条件尚未满足，继续等待其余因子（返回 guide / remaining_hint）；
        - ``grant``：组合条件全部满足，可以放行（返回 summary/score/results）；
        - ``failed``：本次因子失败且当前表达式已无其他可完成路径（或仅剩失败因子重试），
          仍保留会话允许用户重试。
        """
        subject = str(subject or '').strip()
        factor = str(factor or '').strip()
        if not subject or factor not in PASSIVE_FACTORS:
            return {'action': 'ignore', 'subject': subject, 'factor': factor, 'reason': '非无感因子'}
        pol = policy if isinstance(policy, dict) else self.policy_for(subject)
        expr = passive_policy_expr(pol)
        if expr is None:
            return {'action': 'ignore', 'subject': subject, 'factor': factor,
                    'reason': '该人员策略含需交互因子或未配置，不走无感认证'}
        if not expr_mentions(expr, factor):
            return {'action': 'ignore', 'subject': subject, 'factor': factor, 'reason': '策略未要求该因子'}
        switched = self.state.start_or_switch(subject)
        res = dict(result or {})
        if not res.get('passed'):
            reason = str(res.get('reason') or '核验未通过')
            self.state.record_failed(subject, factor, reason)
            out = self._evaluate(subject, pol)
            payload = self._progress_payload(subject, pol, out, last_factor=factor,
                                             last_passed=False, failed_reason=reason, switched=switched)
            payload.update({'action': 'failed' if not payload['remaining_options'] else 'progress',
                            'factor': factor, 'factor_passed': False})
            self._last_progress = dict(payload)
            return payload
        self.state.record_passed(subject, factor, res)
        out = self._evaluate(subject, pol)
        if out.get('passed'):
            passed = dict(self.state.passed)
            factors = out.get('factors') or flatten_factors(expr)
            summary = ' + '.join(factor_label(k) for k in factors if k in passed)
            scores = [float(passed[k].get('score') or 0.0) for k in factors if k in passed]
            avg_score = float(sum(scores) / len(scores)) if scores else 1.0
            payload = {
                'action': 'grant', 'subject': subject, 'summary': summary,
                'score': avg_score, 'results': passed,
                'factor': factor, 'factor_passed': True, 'switched': switched,
                'expr_text': describe_expr(expr), 'evaluation': out,
                'passed_factors': [k for k in factors if k in passed],
                'failed_factors': [], 'remaining_options': [], 'remaining_hint': '',
            }
            self.reset()
            return payload
        payload = self._progress_payload(subject, pol, out, last_factor=factor,
                                         last_passed=True, switched=switched)
        payload.update({'action': 'progress', 'factor': factor, 'factor_passed': True})
        self._last_progress = dict(payload)
        return payload

    def _grant_payload(self, subject: str, factor: str, expr: Dict[str, Any],
                       out: Dict[str, Any], switched: bool) -> Dict[str, Any]:
        passed = dict(self.state.passed)
        factors = out.get('factors') or flatten_factors(expr)
        summary = ' + '.join(factor_label(k) for k in factors if k in passed)
        scores = [float(passed[k].get('score') or 0.0) for k in factors if k in passed]
        avg_score = float(sum(scores) / len(scores)) if scores else 1.0
        payload = {
            'action': 'grant', 'subject': subject, 'summary': summary,
            'score': avg_score, 'results': passed,
            'factor': factor, 'factor_passed': True, 'switched': switched,
            'expr_text': describe_expr(expr), 'evaluation': out,
            'passed_factors': [k for k in factors if k in passed],
            'failed_factors': [], 'remaining_options': [], 'remaining_hint': '',
        }
        self.reset()
        return payload

    def submit_sample(self, subject: str, factor: str, sample: Any, *,
                      nfc_live_secret: Optional[bytes] = None,
                      policy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """用原始采集样本提交 NFC 等需 1:1 比对的被动因子（内部跑 evaluate_factors）。"""
        subject = str(subject or '').strip()
        factor = str(factor or '').strip()
        if not subject or factor not in PASSIVE_FACTORS:
            return {'action': 'ignore', 'subject': subject, 'factor': factor, 'reason': '非无感因子'}
        pol = policy if isinstance(policy, dict) else self.policy_for(subject)
        expr = passive_policy_expr(pol)
        if expr is None:
            return {'action': 'ignore', 'subject': subject, 'factor': factor,
                    'reason': '该人员策略含需交互因子或未配置，不走无感认证'}
        if not expr_mentions(expr, factor):
            return {'action': 'ignore', 'subject': subject, 'factor': factor, 'reason': '策略未要求该因子'}
        switched = self.state.start_or_switch(subject)
        device_id, aliases = self._device_context()
        try:
            out = evaluate_factors(
                self.service, self.store, subject, {factor: sample}, policy=pol,
                config_manager=self.config_manager, require_face_liveness=None,
                pre_results=dict(self.state.passed),
                nfc_live_secret=nfc_live_secret,
                device_id=(device_id or None), device_aliases=aliases,
            )
        except Exception as exc:  # noqa: BLE001
            out = {'subject': subject, 'configured': True, 'passed': False, 'done': False,
                   'missing': [], 'results': {}, 'reason': f'核验异常：{exc}',
                   'remaining_options': [], 'remaining_hint': ''}
        r = dict((out.get('results') or {}).get(factor) or {})
        if r.get('passed'):
            self.state.record_passed(subject, factor, r)
            if out.get('passed'):
                return self._grant_payload(subject, factor, expr, out, switched)
            payload = self._progress_payload(subject, pol, out, last_factor=factor,
                                             last_passed=True, switched=switched)
            payload.update({'action': 'progress', 'factor': factor, 'factor_passed': True})
            self._last_progress = dict(payload)
            return payload
        reason = str(r.get('reason') or out.get('reason') or '核验未通过')
        self.state.record_failed(subject, factor, reason)
        payload = self._progress_payload(subject, pol, out, last_factor=factor,
                                         last_passed=False, failed_reason=reason, switched=switched)
        payload.update({'action': 'failed' if not payload['remaining_options'] else 'progress',
                        'factor': factor, 'factor_passed': False})
        self._last_progress = dict(payload)
        return payload

    def current_progress(self) -> Dict[str, Any]:
        """返回当前会话（未过期时）的最近进度快照，供横幅恢复/重绘。"""
        if self.expire_if_needed():
            return {}
        if not self.state.subject:
            return {}
        return dict(self._last_progress)


# ---------------------------------------------------------------------------
# Qt 后台监听线程（仅在边缘主屏使用；纯逻辑类可在无 Qt 环境单独导入）
# ---------------------------------------------------------------------------

try:  # pragma: no cover - 无 Qt 环境只使用上面的纯逻辑
    from PySide6.QtCore import QThread, Signal
    _QT_AVAILABLE = True
except Exception:  # noqa: BLE001
    _QT_AVAILABLE = False

    class _DummySignal:
        def __init__(self, *args, **kwargs):
            self._slots = []

        def connect(self, fn):
            self._slots.append(fn)

        def emit(self, *args, **kwargs):
            for fn in list(self._slots):
                try:
                    fn(*args, **kwargs)
                except Exception:
                    pass

    class QThread:  # type: ignore[no-redef]
        def __init__(self, parent=None):
            self._parent = parent

        def start(self):
            pass

        def isRunning(self):
            return False

        def wait(self, ms=0):
            return True

    class Signal:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs):
            pass

        def __set_name__(self, owner, name):
            self._name = name

        def __get__(self, obj, objtype=None):
            if obj is None:
                return self
            sig = obj.__dict__.get('_sig_' + self._name)
            if sig is None:
                sig = _DummySignal()
                obj.__dict__['_sig_' + self._name] = sig
            return sig


def _repo_root() -> str:
    return str(Path(__file__).resolve().parents[2])


class FingerprintWatchThread(QThread):
    """常驻 Live 20R 指纹监听线程：启动一次采集子进程，每采到一帧发 ``capture_ready``。"""

    capture_ready = Signal(dict)
    watch_error = Signal(str)

    def __init__(self, python_exe: Optional[str] = None, repo_root: Optional[str] = None,
                 extra_args: Optional[List[str]] = None, parent=None):
        super().__init__(parent)
        self._python = python_exe or sys.executable
        self._repo = repo_root or _repo_root()
        self._extra = list(extra_args or [])
        self._stop_evt = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._raw_path = os.path.join(tempfile.gettempdir(), f'caos_fp_watch_{os.getpid()}.raw')
        self.last_error = ''

    def stop(self) -> None:
        self._stop_evt.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _cleanup_proc(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        self._proc = None

    def run(self) -> None:  # noqa: C901
        script = os.path.join(self._repo, 'live20r', 'capture_one.py')
        if not os.path.isfile(script):
            self.last_error = f'缺少指纹采集脚本：{script}'
            self.watch_error.emit(self.last_error)
            return
        cmd = [self._python, script, '--watch', '--raw', self._raw_path] + self._extra
        env = os.environ.copy()
        env['PYTHONPATH'] = self._repo + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
        env['PYTHONIOENCODING'] = 'utf-8'
        kwargs: Dict[str, Any] = {}
        if os.name == 'nt':
            kwargs['creationflags'] = int(getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        else:
            # Linux/树莓派：父进程被 pkill/SIGKILL 异常终止时内核向采集子进程补发 SIGTERM，
            # 防止留下孤儿 watch 进程一直占用 Live 20R USB 设备。
            def _set_pdeathsig() -> None:
                try:
                    import ctypes
                    import signal as _signal
                    libc = ctypes.CDLL('libc.so.6', use_errno=True)
                    libc.prctl(1, int(_signal.SIGTERM))  # PR_SET_PDEATHSIG
                except Exception:
                    pass
            kwargs['preexec_fn'] = _set_pdeathsig
        try:
            if os.path.exists(self._raw_path):
                try:
                    os.remove(self._raw_path)
                except Exception:
                    pass
            proc = subprocess.Popen(
                cmd, cwd=self._repo, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding='utf-8', errors='replace', bufsize=1, **kwargs)
            self._proc = proc
            if self._stop_evt.is_set():
                try:
                    proc.terminate()
                except Exception:
                    pass
            for line in (proc.stdout or []):
                if self._stop_evt.is_set():
                    break
                s = str(line or '').strip()
                if not s.startswith('{'):
                    continue
                try:
                    data = json.loads(s)
                except Exception:
                    continue
                if data.get('event') == 'ready':
                    continue
                if not data.get('ok'):
                    err = str(data.get('error') or '').strip()
                    if err:
                        self.last_error = err
                    continue
                w, h = int(data.get('width') or 0), int(data.get('height') or 0)
                try:
                    with open(self._raw_path, 'rb') as fh:
                        raw = fh.read()
                except Exception:
                    continue
                if w <= 0 or h <= 0 or len(raw) != w * h:
                    continue
                self.capture_ready.emit({
                    'ok': True, 'raw': raw, 'width': w, 'height': h,
                    'quality': int(data.get('quality') or 0),
                    'serial': str(data.get('serial') or ''),
                    'template_b64': str(data.get('template_b64') or ''),
                })
            rc = None
            try:
                rc = proc.wait(timeout=1.0)
            except Exception:
                rc = None
            if not self._stop_evt.is_set():
                self.last_error = self.last_error or f'指纹监听进程已退出（code={rc}）'
                self.watch_error.emit(self.last_error)
        except Exception as exc:  # noqa: BLE001
            if not self._stop_evt.is_set():
                self.last_error = f'指纹监听启动失败：{exc}'
                self.watch_error.emit(self.last_error)
        finally:
            self._cleanup_proc()
            try:
                if os.path.exists(self._raw_path):
                    os.remove(self._raw_path)
            except Exception:
                pass


class NfcPollThread(QThread):
    """NFC 自动读卡轮询线程（PC/SC 或 PN532 串口；HID 键盘读卡器由主窗口事件过滤器解码）。"""

    uid_read = Signal(str)

    def __init__(self, config_manager: Any = None, timeout_sec: float = 1.5,
                 debounce_sec: float = 2.5, parent=None):
        super().__init__(parent)
        self.config_manager = config_manager
        self.timeout_sec = max(0.2, float(timeout_sec))
        self.debounce_sec = max(0.5, float(debounce_sec))
        self._stop_evt = threading.Event()
        self._recent: Dict[str, float] = {}

    def stop(self) -> None:
        self._stop_evt.set()

    def run(self) -> None:
        while not self._stop_evt.is_set():
            try:
                res = nfc_reader.read_card_once(timeout_sec=self.timeout_sec,
                                                config_manager=self.config_manager)
            except Exception as exc:  # noqa: BLE001
                res = {'ok': False, 'error': str(exc)}
            if self._stop_evt.is_set():
                break
            if isinstance(res, dict) and res.get('ok') and res.get('uid'):
                try:
                    from biometrics import nfc as nfc_mod
                    uid = nfc_mod.normalize_uid(res.get('uid'))
                except Exception:
                    uid = str(res.get('uid') or '').strip().upper()
                now = time.monotonic()
                last = self._recent.get(uid, 0.0)
                if uid and now - last >= self.debounce_sec:
                    self._recent[uid] = now
                    self.uid_read.emit(uid)
                self._stop_evt.wait(0.45)
            else:
                code = str((res or {}).get('error_code') or '') if isinstance(res, dict) else ''
                self._stop_evt.wait(0.35 if code == 'reader_busy' else 0.8)


__all__ = [
    'PASSIVE_FACTORS', 'ACTIVE_FACTORS', 'passive_policy_expr', 'policy_needs_passive_factor',
    'HidBurstDecoder', 'SeamlessAuthState', 'SeamlessAuthEngine',
    'FingerprintWatchThread', 'NfcPollThread',
]
