#!/usr/bin/env python3
"""Live 20R 单帧采集助手（子进程入口，供 CaosBioGuard 等宿主程序调用）。

用法::

    python3 live20r/capture_one.py --raw /tmp/fp.raw --timeout 15 [--index 0] [--lib-dir DIR]

- 退出码：0 采集成功；1 采集失败（stdout 最后一行的 JSON 里 ``error`` 说明原因）。
- stdout **最后一行**是结果 JSON：``{"ok": true, "width": 300, "height": 400, ...}``；
  它之前的多行是 SDK 自带的调试打印（Check sum data、LoadSensorCoreLib 等），调用方忽略即可。
- Linux 下若 lib 目录不在 ``LD_LIBRARY_PATH``，脚本会带着该目录重新 ``exec`` 自己
  （与 ``demo_live20r.ensure_ld_path`` 同理），所以宿主进程无需改系统 ldconfig。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live 20R 单帧采集助手（输出 JSON）")
    parser.add_argument("--timeout", type=float, default=15.0,
                        help="等待手指按下的超时秒数（<=0 表示一直等）")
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
    args = parser.parse_args(argv)

    lib_dir = os.path.abspath(args.lib_dir or default_lib_dir())
    result = {
        "ok": False, "width": 0, "height": 0, "quality": 0, "template_len": 0,
        "serial": "", "firmware": 0, "error": "",
    }
    if not os.path.isdir(lib_dir):
        result["error"] = (
            f"lib 目录不存在：{lib_dir}；请把 ZKFinger SDK 对应架构的 .so 放进 live20r/libs/<arch>/，"
            "或用 --lib-dir / 环境变量 LIVE20R_LIB_DIR 指定"
        )
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 1

    ensure_ld_path(lib_dir)
    try:
        with Live20R(lib_dir, backend=args.backend) as fp:
            fp.open(args.index, serial=(args.serial or None),
                    busnum=args.bus, devnum=args.addr)
            if args.mode is not None:
                try:
                    fp.set_parameter(5, int(args.mode))
                except Exception:
                    pass
            result["width"] = int(fp.width)
            result["height"] = int(fp.height)
            img = fp.wait_capture(timeout=None if args.timeout <= 0 else args.timeout)
            if img is None:
                result["error"] = f"等待 {args.timeout:g} 秒未检测到手指（请把手指按在采集器上再试）"
            else:
                if args.raw:
                    Path(args.raw).write_bytes(img)
                tpl = fp.extract(img)
                if not tpl:
                    result["error"] = "指纹模板提取失败：请重新按压手指（保持指腹平整覆盖采集窗）"
                else:
                    result["ok"] = True
                    result["template_len"] = len(tpl)
                    result["quality"] = int(fp.quality()) if tpl else 0
                    try:
                        result["serial"] = fp.serial_number()
                        result["firmware"] = int(fp.firmware_version())
                    except Exception:
                        pass
    except ZKFingerError as exc:
        result["error"] = str(exc)
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"

    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
