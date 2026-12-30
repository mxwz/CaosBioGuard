"""Linux 子进程防孤儿保护：prctl(PR_SET_PDEATHSIG) + 轻量父进程存活巡检。

用途：Qt C++ abort()、SIGKILL 或段错误等导致 Python ``finally`` 来不及执行时，
内核立即向子进程投递 ``SIGKILL``（或调用方指定信号）；同时用极低频（默认 2 秒一次）
``getppid()`` 检查兜底非 Linux / prctl 不可用 / 父进程被 PID 1 收养等边界场景。

只在受控子进程显式调用 ``arm_parent_death_signal`` 时启用（由环境变量开关触发），
pytest 直接 import 模块不会注册任何退出钩子或后台线程。
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys
import threading

_PR_SET_PDEATHSIG = 1


def arm_parent_death_signal(expected_ppid: int | None = None,
                            sig: int | None = None,
                            monitor_interval: float = 2.0) -> bool:
    """为当前子进程挂载父死信号，并启动轻量 PPid 存活巡检（非 Linux 安全返回 False）。

    ``sig`` 默认取 ``SIGKILL``（Windows 无 ``SIGKILL`` 常量，回退 9 保证模块跨平台可导入）。
    """
    if not sys.platform.startswith('linux'):
        return False
    if sig is None:
        sig = int(getattr(signal, 'SIGKILL', 9))
    target_ppid = int(expected_ppid or 0)
    armed = False
    try:
        libc = ctypes.CDLL('libc.so.6', use_errno=True)
        rc = libc.prctl(_PR_SET_PDEATHSIG, int(sig), 0, 0, 0)
        armed = (int(rc) == 0)
    except Exception:
        armed = False

    # 竞态检查：prctl 设置前后父进程若已死亡，getppid 会变成 1 或与预期不符
    if target_ppid > 0 and os.getppid() != target_ppid:
        os._exit(1)

    # 轻量巡检兜底：即便 prctl 不可用，或父进程死后 1 秒内无人回收，也能在 interval 内退出
    if monitor_interval and monitor_interval > 0 and target_ppid > 0:
        def _watch() -> None:
            while True:
                try:
                    import time
                    time.sleep(float(monitor_interval))
                    ppid = os.getppid()
                    if ppid == 1 or ppid != target_ppid:
                        os._exit(1)
                except Exception:
                    continue

        t = threading.Thread(target=_watch, name='parent-liveness-watch', daemon=True)
        t.start()
    return armed
