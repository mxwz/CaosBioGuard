"""厂商指纹算法（ZKFinger SDK）可选比对后端。

背景：Live 20R 的 ``libzkfinger10.so``（Linux）/ ``libzkfp.dll``（Windows）除设备采集外，
也提供主机 CPU 上的模板提取与 1:1 比对接口（树莓派 5 实测提取 ~51ms、比对 ~4ms/模板，
显著快于本机 OpenCV 细节点算法）。注意这是**主机 CPU 上的厂商算法**，不是传感器芯片内
硬件比对。

安全隔离：树莓派实测厂商算法库在主进程直接初始化容易因动态库搜索路径/加载顺序触发
原生段错误。因此本模块把所有厂商算法调用都放进**独立工作进程**（启动时显式设置
``LD_LIBRARY_PATH=live20r/libs/<arch>``，通过 stdin/stdout 帧协议通信）：即使工作进程
初始化失败或崩溃，主进程也只记录原因并自动回退本机 OpenCV 算法，绝不崩溃。
是否启用由指纹采集器注册参数 ``match_backend = local | sdk`` 决定。

设备采集子进程 ``live20r/capture_one.py`` 在已打开设备的上下文中产出的 ``template_b64``
是真实厂商 SDK 模板，会随样本 meta 传给服务端保存，可用于后续 SDK 比对。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import queue
import sys
import threading
from pathlib import Path
from typing import Optional

_LOCK = threading.RLock()


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_lib_dir() -> Path:
    root = _repo_root()
    cands = []
    env = os.environ.get('LIVE20R_LIB_DIR')
    if env:
        cands.append(Path(env))
    if sys.platform.startswith('linux'):
        cands += [root / 'live20r' / 'libs' / 'aarch64', root / 'live20r' / 'libs' / 'x86_64']
    elif sys.platform == 'win32':
        cands += [root / 'live20r' / 'libs' / 'x86_64', root / 'live20r' / 'libs' / 'win64']
    for c in cands:
        if c.is_dir():
            return c
    return cands[0] if cands else root / 'live20r' / 'libs'


class _LinuxAlg:
    """直接绑定 libzkfinger10.so 的 BIOKEY_* 算法接口（无需打开 USB 设备）。"""

    def __init__(self, lib_dir: Path):
        lib_path = lib_dir / 'libzkfinger10.so'
        if not lib_path.is_file():
            raise FileNotFoundError(str(lib_path))
        # 主进程（Web/终端）启动时通常没有 LD_LIBRARY_PATH=live20r/libs/<arch>。
        # 树莓派实测：不预加载依赖库直接 dlopen 会在 BIOKEY_INIT_SIMPLE 段错误；
        # 先以 RTLD_GLOBAL 显式预加载同目录依赖库后，无需环境变量即可安全初始化。
        for dep in ('libzkalg12.so', 'libzksensorcore.so', 'libidfprcap.so',
                    'libsilkidcap.so', 'libzkfpcap.so', 'libzkfpmodulecap.so'):
            dep_path = lib_dir / dep
            if dep_path.is_file():
                try:
                    ctypes.CDLL(str(dep_path), mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass
        alg = ctypes.CDLL(str(lib_path))
        self._alg = alg
        init = alg.BIOKEY_INIT_SIMPLE
        init.restype = ctypes.c_void_p
        init.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        self._extract = alg.BIOKEY_EXTRACT_GRAYSCALEDATA
        self._extract.restype = ctypes.c_int
        self._extract.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte),
                                  ctypes.c_int, ctypes.c_int,
                                  ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int, ctypes.c_int]
        self._verify = alg.BIOKEY_VERIFY
        self._verify.restype = ctypes.c_int
        self._verify.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte),
                                 ctypes.POINTER(ctypes.c_ubyte)]
        close = alg.BIOKEY_CLOSE
        close.restype = ctypes.c_int
        close.argtypes = [ctypes.c_void_p]
        self._close = close
        self._handles = {}
        # 预初始化常用 300x400；其他尺寸按需初始化
        self._get_handle(300, 400)

    def _get_handle(self, w: int, h: int):
        key = (int(w), int(h))
        hnd = self._handles.get(key)
        if hnd:
            return hnd
        hnd = self._alg.BIOKEY_INIT_SIMPLE(0, int(w), int(h), None)
        if not hnd:
            raise RuntimeError('BIOKEY_INIT_SIMPLE 失败')
        self._handles[key] = hnd
        return hnd

    def extract(self, gray: bytes, w: int, h: int) -> Optional[bytes]:
        hnd = self._get_handle(w, h)
        buf = (ctypes.c_ubyte * len(gray)).from_buffer_copy(gray)
        out = (ctypes.c_ubyte * 2048)()
        n = int(self._extract(hnd, buf, int(w), int(h), out, 2048, 0))
        if n <= 0 or n > 2048:
            return None
        return bytes(out[:n])

    def verify(self, t1: bytes, t2: bytes) -> int:
        # 用默认 300x400 句柄即可（算法句柄仅用于算法上下文）
        hnd = self._handles.get((300, 400)) or next(iter(self._handles.values()))
        b1 = (ctypes.c_ubyte * len(t1)).from_buffer_copy(t1)
        b2 = (ctypes.c_ubyte * len(t2)).from_buffer_copy(t2)
        return int(self._verify(hnd, b1, b2))


class _WindowsAlg:
    """Windows 下使用 bundled libzkfp.dll 的 ZKFPM_* 算法接口（不打开设备）。"""

    def __init__(self, lib_dir: Path):
        from live20r.zkfinger_live20r import Live20RPortable, _gray_raw_to_bmp, MAX_TEMPLATE_SIZE
        self._bp = _gray_raw_to_bmp
        self._max = MAX_TEMPLATE_SIZE
        p = Live20RPortable(str(lib_dir), check_ld_path=False)
        p._ensure_inited()
        db = p._db_create()
        if not db:
            try:
                p._term()
            except Exception:
                pass
            raise RuntimeError('ZKFPM_CreateDBCache 失败')
        p._h_db = db
        self._p = p

    def extract(self, gray: bytes, w: int, h: int) -> Optional[bytes]:
        import tempfile
        p = self._p
        bmp = self._bp(gray, int(w), int(h))
        fd, path = tempfile.mkstemp(prefix='caos_fp_sdk_', suffix='.bmp')
        try:
            with os.fdopen(fd, 'wb') as fh:
                fh.write(bmp)
            out = (ctypes.c_ubyte * self._max)()
            cb = ctypes.c_uint(self._max)
            ret = int(p._extract_img(p._h_db, path.encode('mbcs', 'replace'), 500,
                                     out, ctypes.byref(cb)))
            n = int(cb.value)
            if ret == 0 and 0 < n <= self._max:
                return bytes(out[:n])
            return None
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def verify(self, t1: bytes, t2: bytes) -> int:
        p = self._p
        b1 = (ctypes.c_ubyte * len(t1)).from_buffer_copy(t1)
        b2 = (ctypes.c_ubyte * len(t2)).from_buffer_copy(t2)
        return int(p._match(p._h_db, b1, len(t1), b2, len(t2)))


_BACKEND = None
_BACKEND_INIT_DONE = False
_LAST_ERROR = ''
_PROBE_DONE = False
_PROBE_AVAILABLE = False
_WORKER = None


def _get_backend():
    global _BACKEND, _BACKEND_INIT_DONE, _LAST_ERROR
    with _LOCK:
        if _BACKEND_INIT_DONE:
            return _BACKEND
        _BACKEND_INIT_DONE = True
        try:
            lib_dir = default_lib_dir()
            if sys.platform.startswith('linux'):
                _BACKEND = _LinuxAlg(lib_dir)
            elif sys.platform == 'win32':
                _BACKEND = _WindowsAlg(lib_dir)
            else:
                _BACKEND = None
                _LAST_ERROR = f'不支持的操作系统: {sys.platform}'
        except Exception as exc:  # noqa: BLE001
            _BACKEND = None
            _LAST_ERROR = str(exc)
        return _BACKEND


def _read_exact(stream, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _frame_bytes(obj: dict) -> bytes:
    import struct
    raw = json.dumps(obj).encode('utf-8')
    return struct.pack('>I', len(raw)) + raw


def _worker_main() -> int:
    """独立 SDK 算法工作进程：通过帧协议在 stdin/stdout 上收发请求。"""
    import base64
    import json as _json
    import struct
    # 保存协议输出 fd，把 fd 1 重定向到 stderr：厂商库初始化会往 stdout 打印调试行，
    # 不能污染帧协议；原生库即使段错误也只杀掉本工作进程，主进程安全回退本机算法。
    proto_fd = os.dup(1)
    try:
        os.dup2(2, 1)
    except Exception:
        pass
    proto = os.fdopen(proto_fd, 'wb', buffering=0)
    inp = sys.stdin.buffer

    def send(obj: dict) -> None:
        data = _frame_bytes(obj)
        view = memoryview(data)
        while view:
            n = proto.write(view)
            if not n:
                raise BrokenPipeError('worker protocol pipe closed')
            view = view[n:]

    backend = None
    init_done = False
    while True:
        hdr = _read_exact(inp, 4)
        if hdr is None:
            break
        (size,) = struct.unpack('>I', hdr)
        if size <= 0 or size > 4 * 1024 * 1024:
            break
        body = _read_exact(inp, size)
        if body is None:
            break
        try:
            req = _json.loads(body.decode('utf-8'))
            op = str(req.get('op') or '')
            if not init_done:
                backend = _get_backend()
                init_done = True
            if backend is None:
                send({'ok': False, 'error': _LAST_ERROR or '厂商 SDK 算法初始化失败'})
                continue
            if op == 'ping':
                send({'ok': True, 'result': True})
            elif op == 'extract':
                gray = base64.b64decode(req.get('gray') or '', validate=True)
                w, h = int(req.get('width') or 0), int(req.get('height') or 0)
                if w <= 0 or h <= 0 or len(gray) != w * h:
                    send({'ok': False, 'error': '图像尺寸无效'})
                    continue
                tpl = backend.extract(gray, w, h)
                send({'ok': True, 'result': base64.b64encode(tpl).decode('ascii') if tpl else ''})
            elif op == 'verify':
                t1 = base64.b64decode(req.get('t1') or '', validate=True)
                t2 = base64.b64decode(req.get('t2') or '', validate=True)
                if not t1 or not t2:
                    send({'ok': False, 'error': '空模板'})
                    continue
                send({'ok': True, 'result': int(backend.verify(t1, t2))})
            else:
                send({'ok': False, 'error': f'未知操作: {op}'})
        except Exception as exc:  # noqa: BLE001
            try:
                send({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
            except Exception:
                break
    return 0


class _WorkerClient:
    """父进程侧的 SDK 工作进程客户端（后台读线程 + 队列，跨平台可用）。"""

    def __init__(self) -> None:
        self._proc = None
        self._q = None
        self._reader = None
        self.last_error = ''

    def start(self) -> None:
        import subprocess
        root = str(_repo_root())
        lib_dir = str(default_lib_dir())
        env = dict(os.environ)
        env['PYTHONPATH'] = root + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
        env['PYTHONIOENCODING'] = 'utf-8'
        if sys.platform.startswith('linux'):
            env['LD_LIBRARY_PATH'] = lib_dir + (
                os.pathsep + env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else '')
        kwargs: dict = {}
        if os.name == 'nt':
            kwargs['creationflags'] = int(getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self._proc = subprocess.Popen(
            [sys.executable, '-m', 'biometrics.fingerprint_sdk', '--worker'],
            cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, **kwargs)
        q: queue.Queue = queue.Queue()
        self._q = q
        proc = self._proc

        def _reader() -> None:
            out = proc.stdout
            try:
                while True:
                    hdr = _read_exact(out, 4)
                    if hdr is None:
                        break
                    import struct
                    (size,) = struct.unpack('>I', hdr)
                    body = _read_exact(out, size)
                    if body is None:
                        break
                    q.put(json.loads(body.decode('utf-8')))
            except Exception:
                pass
            finally:
                q.put(None)

        self._reader = threading.Thread(target=_reader, name='fp-sdk-reader', daemon=True)
        self._reader.start()

    def request(self, payload: dict, timeout: float = 6.0) -> Optional[dict]:
        import struct
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self.last_error = '厂商 SDK 工作进程已退出'
            return None
        try:
            proc.stdin.write(_frame_bytes(payload))
            proc.stdin.flush()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f'厂商 SDK 工作进程写入失败：{exc}'
            return None
        try:
            resp = self._q.get(timeout=timeout)
        except queue.Empty:
            self.last_error = '厂商 SDK 工作进程响应超时'
            return None
        if resp is None:
            rc = proc.poll()
            self.last_error = f'厂商 SDK 工作进程异常退出（code={rc}）'
            return None
        return resp

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.5)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass


def _ensure_worker_locked() -> _WorkerClient:
    global _WORKER
    if _WORKER is None:
        c = _WorkerClient()
        c.start()
        _WORKER = c
    return _WORKER


def _drop_worker_locked(reason: str = '') -> None:
    global _WORKER, _PROBE_AVAILABLE, _LAST_ERROR
    if reason:
        _LAST_ERROR = reason
    _PROBE_AVAILABLE = False
    c = _WORKER
    _WORKER = None
    if c is not None:
        c.close()


def reset_backend_for_test() -> None:
    global _BACKEND, _BACKEND_INIT_DONE, _LAST_ERROR, _PROBE_DONE, _PROBE_AVAILABLE, _WORKER
    with _LOCK:
        c = _WORKER
        _WORKER = None
        _BACKEND = None
        _BACKEND_INIT_DONE = False
        _LAST_ERROR = ''
        _PROBE_DONE = False
        _PROBE_AVAILABLE = False
    if c is not None:
        c.close()


def available() -> bool:
    global _PROBE_DONE, _PROBE_AVAILABLE, _LAST_ERROR
    with _LOCK:
        if _PROBE_DONE:
            return _PROBE_AVAILABLE
        _PROBE_DONE = True
        try:
            c = _ensure_worker_locked()
            resp = c.request({'op': 'ping'}, timeout=8.0)
            if resp and resp.get('ok'):
                _PROBE_AVAILABLE = True
                _LAST_ERROR = ''
            else:
                _LAST_ERROR = (resp or {}).get('error') or c.last_error or '厂商 SDK 算法初始化失败'
                _drop_worker_locked(_LAST_ERROR)
                _PROBE_AVAILABLE = False
        except Exception as exc:  # noqa: BLE001
            _LAST_ERROR = f'厂商 SDK 工作进程启动失败：{exc}'
            _PROBE_AVAILABLE = False
        return _PROBE_AVAILABLE


def last_error() -> str:
    return _LAST_ERROR


def _worker_call(payload: dict, timeout: float = 6.0):
    with _LOCK:
        if not available():
            return None
        c = _WORKER
        if c is None:
            return None
        resp = c.request(payload, timeout=timeout)
        if resp is None:
            _drop_worker_locked(c.last_error or '厂商 SDK 工作进程异常退出，已回退本机算法')
            return None
        if not resp.get('ok'):
            _LAST_ERROR = str(resp.get('error') or '厂商 SDK 调用失败')
            return None
        return resp.get('result')


def extract_from_gray(gray: bytes, width: int, height: int) -> Optional[bytes]:
    """从 8bit 灰度原始字节提取厂商模板；不可用或失败返回 None。"""
    try:
        if len(gray) != int(width) * int(height):
            return None
        res = _worker_call({
            'op': 'extract', 'gray': base64.b64encode(bytes(gray)).decode('ascii'),
            'width': int(width), 'height': int(height),
        }, timeout=8.0)
        if not res:
            return None
        return base64.b64decode(res, validate=True) or None
    except Exception:
        return None


def extract_from_bgr(img) -> Optional[bytes]:
    """从 OpenCV BGR/灰度 ndarray 提取厂商模板；失败返回 None。"""
    try:
        import cv2
        arr = img
        if getattr(arr, 'ndim', 0) == 3:
            arr = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        h, w = int(arr.shape[0]), int(arr.shape[1])
        return extract_from_gray(arr.tobytes(), w, h)
    except Exception:
        return None


def extract_from_image_file(path: str) -> Optional[bytes]:
    try:
        import cv2
        img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if img is None:
            return None
        return extract_from_bgr(img)
    except Exception:
        return None


def verify(t1: bytes, t2: bytes) -> int:
    """返回 0~1000 的厂商比对分（推荐阈值 50）；失败返回 -1。"""
    try:
        if not t1 or not t2:
            return -1
        res = _worker_call({
            'op': 'verify',
            't1': base64.b64encode(bytes(t1)).decode('ascii'),
            't2': base64.b64encode(bytes(t2)).decode('ascii'),
        }, timeout=6.0)
        return int(res) if res is not None else -1
    except Exception:
        return -1


def b64decode_template(value: str) -> Optional[bytes]:
    if not value:
        return None
    try:
        raw = base64.b64decode(str(value), validate=True)
        return raw if 0 < len(raw) <= 2048 else None
    except Exception:
        return None


def b64encode_template(tpl: Optional[bytes]) -> str:
    if not tpl:
        return ''
    return base64.b64encode(bytes(tpl)).decode('ascii')


def active_match_backend() -> str:
    """当前激活的指纹采集器注册参数 match_backend：'sdk' 或 'local'（默认 local）。"""
    try:
        from biometrics.fingerprint_collectors import registry as fp_reg
        fn = getattr(fp_reg, 'active_or_first_params', None)
        if callable(fn):
            params = fn() or {}
            if str(params.get('match_backend', 'local') or 'local').strip().lower() == 'sdk':
                return 'sdk'
    except Exception:
        pass
    return 'local'


if __name__ == '__main__':
    if '--worker' in sys.argv:
        raise SystemExit(_worker_main())
