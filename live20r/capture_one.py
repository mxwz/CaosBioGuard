#!/usr/bin/env python3
"""Live 20R 单帧采集助手（子进程入口，供 CaosBioGuard 等宿主程序调用）。

用法::

    python3 live20r/capture_one.py --raw /tmp/fp.raw --timeout 15 [--index 0] [--lib-dir DIR]
    python3 live20r/capture_one.py --watch --raw /tmp/fp.raw   # 常驻监听，每采到一帧输出一行 JSON

- 普通模式退出码：0 采集成功；1 采集失败（stdout 最后一行的 JSON 里 ``error`` 说明原因）。
- ``--watch`` 常驻模式：打开一次设备持续监听，每采到一帧输出一行 ``{"ok": true, ...}`` JSON
  （同时原子更新 ``--raw`` 文件），收到 SIGTERM/SIGINT 后关闭设备退出；供边缘主屏无感认证使用，
  避免每帧重新加载 SDK。
- stdout 里其他多行是 SDK 自带调试打印，调用方只解析以 ``{`` 开头的 JSON 行。
- Linux 下若 lib 目录不在 ``LD_LIBRARY_PATH``，脚本会带着该目录重新 ``exec`` 自己
  （与 ``demo_live20r.ensure_ld_path`` 同理），所以宿主进程无需改系统 ldconfig。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
from pathlib import Path

if __package__ in (None, ""):  # 直接 python3 live20r/capture_one.py 运行
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from live20r import Live20R, ZKFingerError, default_lib_dir
else:
    from . import Live20R, ZKFingerError, default_lib_dir


def ensure_ld_path(lib_dir: str) -> None:
    """linux 下若 LD_LIBRARY_PATH 缺 lib_dir，带该路径重新 exec 当前脚本。"""
    if os.name == "nt":
        return
    dirs = {os.path.abspath(p) for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p}
    if os.path.abspath(lib_dir) in dirs:
        return
    env = dict(os.environ)
    old = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = os.path.abspath(lib_dir) + (os.pathsep + old if old else "")
    os.execvpe(sys.executable, [sys.executable] + sys.argv, env)


def _write_raw_atomic(path: str, data: bytes) -> None:
    p = Path(path)
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, p)


def _base_result(fp: Live20R) -> dict:
    return {
        "ok": False, "width": int(fp.width), "height": int(fp.height), "quality": 0,
        "template_len": 0, "template_b64": "", "serial": "", "firmware": 0, "error": "",
    }


def _capture_once(fp: Live20R, args: argparse.Namespace, timeout: float | None) -> dict:
    result = _base_result(fp)
    img = fp.wait_capture(timeout=timeout)
    if img is None:
        result["error"] = "等待指纹超时" if timeout is not None else "未检测到手指"
        return result
    # 先原子落盘再输出 JSON，父进程读到 JSON 后即可安全读取完整 RAW
    if args.raw:
        _write_raw_atomic(args.raw, img)
    tpl = fp.extract(img)
    if not tpl:
        result["error"] = "指纹模板提取失败：请重新按压手指（保持指腹平整覆盖采集窗）"
        return result
    result["ok"] = True
    result["template_len"] = len(tpl)
    result["template_b64"] = base64.b64encode(bytes(tpl)).decode("ascii")
    try:
        result["quality"] = int(fp.quality()) if tpl else 0
    except Exception:
        result["quality"] = 0
    try:
        result["serial"] = fp.serial_number()
        result["firmware"] = int(fp.firmware_version())
    except Exception:
        pass
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live 20R 单帧采集助手（输出 JSON）")
    parser.add_argument("--timeout", type=float, default=15.0,
                        help="等待手指按下的超时秒数（<=0 表示一直等；watch 模式自动使用短轮询）")
    parser.add_argument("--index", type=int, default=0, help="多台采集器时的设备序号（兜底）")
    parser.add_argument("--serial", default="", help="按采集器序列号定位设备（多台时优先）")
    parser.add_argument("--bus", type=int, default=None, help="按 USB 总线号定位设备（Linux 兜底）")
    parser.add_argument("--addr", type=int, default=None, help="按 USB 设备地址定位设备（Linux 兜底）")
    parser.add_argument("--mode", type=int, default=None,
                        help="取像模式（code=5）：0 探测模式（默认） / 1 流模式")
    parser.add_argument("--backend", default="auto", choices=("auto", "cap", "zkfpm"),
                        help="SDK 后端：auto（Windows→zkfpm，Linux→cap）/ cap / zkfpm")
    parser.add_argument("--raw", default="", help="把 8bit 灰度 RAW（w*h 字节，top-down）写到该路径")
    parser.add_argument("--lib-dir", default=None,
                        help="SDK .so/.dll 所在目录（默认 $LIVE20R_LIB_DIR 或 live20r/libs/<arch>）")
    parser.add_argument("--watch", action="store_true",
                        help="常驻监听模式：每采到一帧输出一行 JSON（无感核验监听进程用）")
    parser.add_argument("--release-sec", type=float, default=2.0,
                        help="watch 模式采到一帧后等待手指离开的最长秒数（防抖；<=0 关闭等待）")
    args = parser.parse_args(argv)

    lib_dir = os.path.abspath(args.lib_dir or default_lib_dir())
    if not os.path.isdir(lib_dir):
        print(json.dumps({
            "ok": False,
            "error": (
                f"lib 目录不存在：{lib_dir}；请把 ZKFinger SDK 对应架构的 .so 放进 live20r/libs/<arch>/，"
                "或用 --lib-dir / 环境变量 LIVE20R_LIB_DIR 指定"
            ),
        }, ensure_ascii=False), flush=True)
        return 1

    ensure_ld_path(lib_dir)

    if args.watch:
        import signal
        stop = {"v": False}

        def _on_stop(_signum, _frame):
            stop["v"] = True

        for _sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
            if _sig is not None:
                try:
                    signal.signal(_sig, _on_stop)
                except Exception:
                    pass
        try:
            with Live20R(lib_dir, backend=args.backend) as fp:
                fp.open(args.index, serial=(args.serial or None),
                        busnum=args.bus, devnum=args.addr)
                if args.mode is not None:
                    try:
                        fp.set_parameter(5, int(args.mode))
                    except Exception:
                        pass
                ready = _base_result(fp)
                ready.update({"ok": True, "event": "ready"})
                try:
                    ready["serial"] = fp.serial_number()
                    ready["firmware"] = int(fp.firmware_version())
                except Exception:
                    pass
                print(json.dumps(ready, ensure_ascii=False), flush=True)
                # 常驻模式使用短超时轮询，保证 SIGTERM 后 0.35s 内退出并释放 USB 设备
                poll_timeout = 0.35
                while not stop["v"]:
                    res = _capture_once(fp, args, poll_timeout)
                    if res.get("ok"):
                        print(json.dumps(res, ensure_ascii=False), flush=True)
                        # 等手指离开采集窗再继续上报，避免同一根手指一直按着被连续判定成多次按压；
                        # 等待时长由 --release-sec（[Biometrics] fingerprint_watch_release_sec）控制，0 关闭。
                        release_sec = float(getattr(args, "release_sec", 2.0) or 0.0)
                        if release_sec > 0:
                            release_deadline = time.monotonic() + release_sec
                            while not stop["v"] and time.monotonic() < release_deadline:
                                try:
                                    still = fp.wait_capture(timeout=0.25)
                                except Exception:
                                    still = None
                                if still is None:
                                    break
                                time.sleep(0.04)
                    # 超时不输出；模板提取失败偶发时也不刷屏，继续监听
        except ZKFingerError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), flush=True)
            return 1
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), flush=True)
            return 1
        return 0

    result = {"ok": False, "width": 0, "height": 0, "quality": 0, "template_len": 0,
              "serial": "", "firmware": 0, "error": ""}
    try:
        with Live20R(lib_dir, backend=args.backend) as fp:
            fp.open(args.index, serial=(args.serial or None),
                    busnum=args.bus, devnum=args.addr)
            if args.mode is not None:
                try:
                    fp.set_parameter(5, int(args.mode))
                except Exception:
                    pass
            result = _capture_once(fp, args, None if args.timeout <= 0 else args.timeout)
            if not result.get("ok") and not result.get("error"):
                result["error"] = "指纹采集失败"
    except ZKFingerError as exc:
        result["error"] = str(exc)
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"

    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
