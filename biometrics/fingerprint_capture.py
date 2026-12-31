"""指纹采集桥：把「当前选用的指纹采集器」接到 CaosBioGuard 生物特征链路。

拔插式架构（见 ``biometrics/fingerprint_collectors/``）::

    采集器注册表（edge.ini [Fingerprint]：collectors / selected）
        → 选定/自动解析当前生效采集器（resolve_active）
        → 驱动（如 zkteco_live20r）
        → 子进程 live20r/capture_one.py（原生 SDK 崩溃/卡死不影响主程序）
        → 本模块还原成 numpy uint8 灰度图
        → biometrics.engines.fingerprint.FingerprintEngine（方向场增强 + 细节点）
        → enroll_with_capture 原子入库（模板 + 加密原始图像）

支持多台采集器同时插入：注册项带稳定设备 key（USB 序列号优先），选用哪台就采哪台；
未选用时自动挑第一台在线设备（即插即用）。

为什么采集必须走子进程（而不是在 PySide6/Flask 主进程里直接 ctypes 调库）：

1. ZKFinger SDK 的 .so 之间会按裸文件名互相 dlopen，要求 lib 目录在**进程启动时**
   就在动态链接器搜索路径里（LD_LIBRARY_PATH 或 ldconfig）；主进程起来之后再改
   ``os.environ`` 没用。子进程 ``capture_one.py`` 会自己把 lib 目录拼进
   ``LD_LIBRARY_PATH`` 再 exec 自己，因此无需改系统 ``/etc/ld.so.conf.d``。
2. 第三方原生 SDK 可能段错误 / 卡死，放子进程里最多牺牲这一次采集，不会带崩主程序。
3. Windows 下 ``capture_one.py`` 走官方 ``libzkfp.dll`` 的 ZKFPM_* 高层接口（便携态
   DLL 目录 ``live20r/libs/x86_64/``），主程序统一通过本模块调用，不关心平台差异。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _ensure_repo_on_path() -> None:
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)


def _python_executable() -> str:
    """Windows 下宿主若是 pythonw.exe（无控制台），改用它旁边的 python.exe 跑采集子进程。"""
    exe = sys.executable or 'python'
    if os.name == 'nt' and os.path.basename(exe).lower() == 'pythonw.exe':
        cand = os.path.join(os.path.dirname(exe), 'python.exe')
        if os.path.isfile(cand):
            return cand
    return exe


def _required_libs() -> Tuple[str, ...]:
    if os.name == 'nt':
        # 官方 ZKFinger SDK 5.0 Windows x64 运行库（ZKFPM_* 高层接口 + 算法 + 依赖）
        return ('libzkfp.dll', 'ZKFPCap.dll', 'fpslib.dll', 'zkfpslibLow.dll',
                'fppswsk12.dll', 'libiomp5md.dll')
    return ('libzkfpcap.so', 'libzkfinger10.so')


def driver_status() -> Tuple[bool, str]:
    """采集驱动是否就绪：``live20r`` 包可导入 + 当前架构的 SDK 库文件存在（不探测 USB 设备）。

    注意：这里只检查默认驱动的库是否齐全；是否「有采集器可用」由注册表
    （``fingerprint_collectors.registry.resolve_active``）结合所有驱动综合判断。
    """
    _ensure_repo_on_path()
    try:
        from live20r import default_lib_dir
    except Exception as exc:  # noqa: BLE001
        return False, f'未找到 live20r 驱动包（{exc}）'
    lib_dir = default_lib_dir()
    if not os.path.isdir(lib_dir):
        return False, (
            f'SDK 库目录不存在：{lib_dir}（请把 ZKFinger SDK 对应架构的 .so/.dll 拷入 '
            'live20r/libs/<arch>/，或设置环境变量 LIVE20R_LIB_DIR）'
        )
    need = _required_libs()
    missing = [n for n in need if not os.path.isfile(os.path.join(lib_dir, n))]
    if missing:
        return False, f'SDK 库不完整：{lib_dir} 缺少 {"、".join(missing)}'
    return True, f'驱动就绪（{lib_dir}）'


def fingerprint_live_support(config_manager: Any = None, *, force: bool = False) -> Tuple[bool, str]:
    """本机是否具备「边缘端现场实时采集 + 核验指纹」的条件。

    优先走拔插式采集器注册表：当前选用的采集器（或自动模式第一台在线设备）在线且
    其驱动就绪即放行——这样接入其他型号采集器驱动后无需改本函数，也不要求必须装有
    ZKTeco 的 SDK。
    若注册表没有可用设备，再检查默认 ZKTeco 驱动库并用 ``hardware.probe_fingerprint``
    给出精确原因（SDK 缺失 / 非 ZKTeco USB 采集器 / 节点无权限 / 设备不在线）。
    """
    try:
        from biometrics import hardware as _hw
        if force:
            _hw.clear_probe_cache()
    except Exception as exc:  # noqa: BLE001
        return False, f'指纹硬件探测异常：{exc}'
    try:
        from biometrics.fingerprint_collectors import registry as _reg
        act = _reg.resolve_active(force=force)
    except Exception as exc:  # noqa: BLE001
        act = {'ok': False, 'reason': f'采集器注册表异常：{exc}', 'code': 'no_device'}
    if act.get('ok'):
        coll = act.get('collector') or {}
        return True, f"{coll.get('name') or '指纹采集器'} 在线可采集"
    # 已明确选用某台采集器但它离线/驱动缺失：严格按选用结果报错，不回退放行别的设备
    if act.get('code') in ('selected_missing', 'selected_offline', 'driver_missing'):
        return False, str(act.get('reason') or '已选用的指纹采集器不可用')
    ok, reason = driver_status()
    if not ok:
        return False, reason
    try:
        hp = _hw.probe_fingerprint(config_manager) or {}
    except Exception as exc:  # noqa: BLE001
        return False, f'指纹硬件探测异常：{exc}'
    if not hp.get('ok'):
        return False, str(hp.get('detail') or act.get('reason') or '未检测到指纹采集器')
    if hp.get('vendor') != 'zkteco':
        return False, (
            '检测到的不是 ZKTeco Live 20R 系列 USB 采集器（当前实时采集驱动只支持 '
            'Live 20R 1b55:0120 / Live 10R 1b55:0124）'
        )
    if hp.get('node_accessible') is False:
        return False, (
            'ZKTeco 指纹采集器在线，但当前用户对 USB 设备节点无读写权限'
            '（需安装 udev 规则 90-zkfinger.rules，见 docs/hardware-selection-and-pairing.md）'
        )
    return True, f"{hp.get('device') or 'ZKTeco Live 20R'} 在线可采集"


def _parse_result_json(stdout: str) -> Optional[Dict[str, Any]]:
    """从子进程 stdout 里倒着找最后一行结果 JSON（前面是 SDK 的调试打印）。"""
    for line in reversed((stdout or '').splitlines()):
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            data = json.loads(line)
        except Exception:
            continue
        if isinstance(data, dict) and 'ok' in data:
            return data
    return None


def run_capture_subprocess(extra_args: List[str], timeout: float = 15.0,
                           raw_out: Optional[str] = None, *,
                           include_lib_dir: bool = True) -> Dict[str, Any]:
    """在独立子进程执行 ``live20r/capture_one.py`` 并解析结果。

    ``extra_args`` 只能由内置驱动代码构造（设备定位参数如 ``--serial``/``--bus``/``--mode``），
    不得直接拼接来自 HTTP 请求的任意字符串。
    """
    ok, reason = driver_status()
    if not ok:
        return {'ok': False, 'image': None, 'error': reason}
    script = os.path.join(_REPO_ROOT, 'live20r', 'capture_one.py')
    if not os.path.isfile(script):
        return {'ok': False, 'image': None, 'error': f'缺少采集脚本：{script}'}

    clean_args: List[str] = []
    if not isinstance(extra_args, (list, tuple)):
        return {'ok': False, 'image': None, 'error': '采集参数格式错误'}
    for item in extra_args:
        s = str(item)
        if '\x00' in s or '\n' in s or '\r' in s or len(s) > 120:
            return {'ok': False, 'image': None, 'error': '采集参数包含非法字符'}
        clean_args.append(s)

    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = 15.0
    timeout = max(0.0, min(300.0, timeout))
    tmpdir = '' if raw_out else tempfile.mkdtemp(prefix='caos_fp_')
    raw_path = raw_out or os.path.join(tmpdir, 'fp.raw')
    cmd = [_python_executable(), script, '--raw', raw_path,
           '--timeout', f'{timeout:g}'] + clean_args
    if include_lib_dir:
        lib_env = os.environ.get('LIVE20R_LIB_DIR', '').strip()
        if lib_env:
            cmd += ['--lib-dir', lib_env]
    env = os.environ.copy()
    env['PYTHONPATH'] = _REPO_ROOT + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    env['PYTHONIOENCODING'] = 'utf-8'
    kwargs: Dict[str, Any] = {}
    if os.name == 'nt':
        kwargs['creationflags'] = int(getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        proc = subprocess.run(
            cmd, cwd=_REPO_ROOT, env=env, capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=timeout + 25.0, **kwargs)
        payload = _parse_result_json(proc.stdout)
        if payload is None:
            tail = [ln for ln in ((proc.stderr or '') + '\n' + (proc.stdout or '')).splitlines() if ln.strip()]
            detail = tail[-1].strip() if tail else f'退出码 {proc.returncode}'
            return {'ok': False, 'image': None,
                    'error': f'采集子进程没有返回结果：{detail}'}
        if not payload.get('ok'):
            return {'ok': False, 'image': None,
                    'error': str(payload.get('error') or '指纹采集失败'), 'raw_result': payload}
        w, h = int(payload.get('width') or 0), int(payload.get('height') or 0)
        try:
            with open(raw_path, 'rb') as fh:
                raw = fh.read()
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'image': None, 'error': f'读取采集 RAW 失败：{exc}'}
        if w <= 0 or h <= 0 or len(raw) != w * h:
            return {'ok': False, 'image': None,
                    'error': f'采集图像尺寸异常：{len(raw)} 字节 vs {w}x{h}'}
        import numpy as np
        img = np.frombuffer(raw, dtype=np.uint8).reshape((h, w)).copy()
        out = dict(payload)
        out['image'] = img
        out['raw'] = raw
        return out
    except subprocess.TimeoutExpired:
        return {'ok': False, 'image': None, 'error': '采集子进程超时（采集器无响应，可尝试重新插拔采集器）'}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'image': None, 'error': f'指纹采集异常：{exc}'}
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def capture_fingerprint(timeout: float = 15.0, index: int = 0,
                        raw_out: Optional[str] = None) -> Dict[str, Any]:
    """按当前选用的采集器阻塞采集一帧指纹（等待手指按下，最长 ``timeout`` 秒）。

    返回 dict：
    - 成功：``{'ok': True, 'image': np.ndarray(H,W) uint8, 'raw': bytes, 'width': 300,
      'height': 400, 'quality': 0~100, 'template_len': int, 'serial': str, 'firmware': int}``
    - 失败：``{'ok': False, 'image': None, 'error': '原因'}``（超时 / 权限 / 设备占用 / 驱动缺失）

    ``index`` 仅为兼容旧调用保留：当生效采集器没有可用的设备寻址参数时作为设备序号兜底。
    注意：本函数阻塞，Qt 界面里必须放在后台线程调用（见 ``mfa_widgets.FingerprintCapturePanel``）。
    """
    try:
        from biometrics.fingerprint_collectors import registry as _reg
        act = _reg.resolve_active(force=True)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'image': None, 'error': f'采集器注册表异常：{exc}'}
    if not act.get('ok'):
        return {'ok': False, 'image': None, 'error': str(act.get('reason') or '未检测到可用的指纹采集器')}
    drv = act.get('driver')
    coll = dict(act.get('collector') or {})
    if drv is None:
        return {'ok': False, 'image': None, 'error': '采集器驱动缺失'}
    params = dict(coll.get('params') or {})
    # 旧调用传 index 且采集器未显式配置 device_index 时，用 index 兜底
    if index and not params.get('device_index'):
        params['device_index'] = int(index)
    try:
        # 驱动参数 timeout_sec 仅在调用方未显式给 timeout 时生效；这里 timeout 已由调用方决定
        res = drv.capture(coll, float(timeout), params, raw_out=raw_out)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'image': None, 'error': f'指纹采集异常：{exc}'}
    if not isinstance(res, dict):
        return {'ok': False, 'image': None, 'error': '采集器驱动返回了无效结果'}
    if not res.get('ok'):
        res.setdefault('image', None)
        res.setdefault('error', '指纹采集失败')
    return res
