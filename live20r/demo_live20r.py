#!/usr/bin/env python3
"""Live 20R 命令行演示（纯标准库）：枚举设备 / 采集存图 / 建档 / 1:N 识别 / 1:1 比对。

用法示例（树莓派 aarch64，库在 /usr/local/lib/zkfinger 或由 LIVE20R_LIB_DIR 指定）::

    python3 -m live20r.demo_live20r list
    python3 live20r/demo_live20r.py --lib-dir /usr/local/lib/zkfinger capture -o fp.bmp
    python3 live20r/demo_live20r.py --lib-dir ./libs/aarch64 enroll --id 1 -d ./templates
    python3 live20r/demo_live20r.py --lib-dir ./libs/aarch64 identify -d ./templates

未把 lib 目录放进 LD_LIBRARY_PATH / ldconfig 时，脚本会自动带 LD_LIBRARY_PATH 重新 exec 自己。
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time
from pathlib import Path

if __package__ in (None, ""):  # 直接 python3 live20r/demo_live20r.py 运行
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from live20r import Live20R, ZKFingerError, VERIFY_THRESHOLD, default_lib_dir
else:
    from . import Live20R, ZKFingerError, VERIFY_THRESHOLD, default_lib_dir


def write_bmp_gray(path: Path, data: bytes, width: int, height: int) -> None:
    """把 8bit 灰度 RAW（top-down）写成标准灰度 BMP。"""
    stride = (width + 3) & ~3
    pad = b"\0" * (stride - width)
    rows = [data[y * width:(y + 1) * width] + pad for y in range(height - 1, -1, -1)]
    pixels = b"".join(rows)
    palette = b"".join(bytes((i, i, i, 0)) for i in range(256))
    offset = 14 + 40 + len(palette)
    ppm = int(round(500 / 0.0254))  # 500 dpi -> 像素/米
    header = struct.pack("<2sIHHI", b"BM", offset + len(pixels), 0, 0, offset)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 8, 0, len(pixels),
                       ppm, ppm, 256, 256)
    Path(path).write_bytes(header + info + palette + pixels)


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


def cmd_list(args: argparse.Namespace) -> int:
    fp = Live20R(args.lib_dir)
    devs = fp.enum_devices()
    print(f"发现 {len(devs)} 台设备（VID/PID 参考：Live 20R = 1b55:0120）")
    for i, d in enumerate(devs):
        print(f"  [{i}] vid=0x{d.vid:04x} pid=0x{d.pid:04x} serial={d.serial!r} "
              f"bus={d.bus_number} addr={d.device_address} live20r={d.is_live20r}")
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    with Live20R(args.lib_dir) as fp:
        fp.open(args.index)
        print(f"已打开：{fp.width}x{fp.height}，序列号={fp.serial_number()!r}，固件={fp.firmware_version()}")
        print("请把手指按在传感器上…")
        img = fp.wait_capture(timeout=None if args.timeout <= 0 else args.timeout)
        if img is None:
            print("超时：未采集到指纹")
            return 1
        print(f"采集成功：{len(img)} 字节")
        if args.out:
            write_bmp_gray(Path(args.out), img, fp.width, fp.height)
            print(f"图像已保存：{args.out}")
        if args.raw:
            Path(args.raw).write_bytes(img)
            print(f"RAW 已保存：{args.raw}")
        tpl = fp.extract(img)
        if tpl is None:
            print("模板提取失败（手指不完整或图像质量差）")
            return 1
        print(f"模板提取成功：{len(tpl)} 字节，质量={fp.quality()}（0~100）")
        if args.template:
            Path(args.template).write_bytes(tpl)
            print(f"模板已保存：{args.template}")
    return 0


def _wait_one(fp: Live20R, timeout: float) -> tuple[bytes, bytes] | None:
    img = fp.wait_capture(timeout=None if timeout <= 0 else timeout)
    if img is None:
        return None
    tpl = fp.extract(img)
    if tpl is None:
        return None
    return img, tpl


def cmd_enroll(args: argparse.Namespace) -> int:
    out_dir = Path(args.dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with Live20R(args.lib_dir) as fp:
        fp.open(args.index)
        tpls: list[bytes] = []
        while len(tpls) < args.count:
            print(f"第 {len(tpls) + 1}/{args.count} 次：请按压同一根手指…")
            got = _wait_one(fp, args.timeout)
            if got is None:
                print("  没取到有效指纹，请重按")
                continue
            _, tpl = got
            if tpls:
                score = fp.verify(tpls[0], tpl)
                print(f"  与第 1 次比对分数={score}（阈值 {VERIFY_THRESHOLD}）")
                if score < VERIFY_THRESHOLD:
                    print("  不是同一根手指，请按回同一根手指")
                    continue
            tpls.append(tpl)
            print(f"  采集成功，本次质量={fp.quality()}")
        reg = fp.gen_template(tpls)
        if reg is None:
            print("BIOKEY_GENTEMPLATE 生成登记模板失败")
            return 1
        if not fp.db_add(args.id, reg):
            print(f"BIOKEY_DB_ADD 失败（id={args.id}）")
            return 1
        target = out_dir / f"{args.id}.bin"
        target.write_bytes(reg)
        print(f"登记成功：id={args.id}，登记模板 {len(reg)} 字节，已写入 {target}")
    return 0


def _load_templates(folder: Path) -> list[tuple[int, bytes]]:
    items = []
    for p in sorted(folder.glob("*.bin")):
        try:
            tid = int(p.stem)
        except ValueError:
            continue
        items.append((tid, p.read_bytes()))
    return items


def cmd_identify(args: argparse.Namespace) -> int:
    items = _load_templates(Path(args.dir))
    if not items:
        print(f"{args.dir} 下没有 <id>.bin 模板")
        return 1
    with Live20R(args.lib_dir) as fp:
        fp.open(args.index)
        for tid, tpl in items:
            fp.db_add(tid, tpl)
        print(f"已载入 {fp.db_count()} 枚模板。请按压要识别的手指…")
        got = _wait_one(fp, args.timeout)
        if got is None:
            print("没取到有效指纹")
            return 1
        _, tpl = got
        hit = fp.identify(tpl)
        if hit is None:
            print("未识别（1:N 无命中）")
            return 2
        tid, score = hit
        print(f"识别成功：id={tid} score={score}（参考阈值 70）")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    tpl1 = Path(args.tpl1).read_bytes()
    tpl2 = Path(args.tpl2).read_bytes()
    with Live20R(args.lib_dir) as fp:
        fp.open(args.index)   # 手册：算法初始化必须在 sensorOpen 成功之后
        score = fp.verify(tpl1, tpl2)
        print(f"1:1 比对分数={score}（0~1000，阈值 {VERIFY_THRESHOLD}） -> "
              f"{'同一手指' if score >= VERIFY_THRESHOLD else '不是同一手指'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ZKTeco Live 20R 指纹采集器演示")
    parser.add_argument("--lib-dir", default=None,
                        help="SDK .so 所在目录（默认 $LIVE20R_LIB_DIR 或 live20r/libs/<arch>）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="枚举设备")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("capture", help="采集一帧并存图/提模板")
    p.add_argument("--index", type=int, default=0)
    p.add_argument("--timeout", type=float, default=20.0, help="等待手指超时秒数，<=0 一直等")
    p.add_argument("-o", "--out", default=None, help="保存灰度 BMP 路径")
    p.add_argument("--raw", default=None, help="保存 RAW 灰度图路径")
    p.add_argument("--template", default=None, help="保存单次模板路径")
    p.set_defaults(func=cmd_capture)

    p = sub.add_parser("enroll", help="按压 3 次生成登记模板并入库")
    p.add_argument("--id", type=int, required=True, help="指纹 ID（必须 > 0）")
    p.add_argument("--count", type=int, default=3)
    p.add_argument("--index", type=int, default=0)
    p.add_argument("--timeout", type=float, default=20.0)
    p.add_argument("-d", "--dir", default="templates")
    p.set_defaults(func=cmd_enroll)

    p = sub.add_parser("identify", help="载入模板目录做 1:N 识别")
    p.add_argument("-d", "--dir", default="templates")
    p.add_argument("--index", type=int, default=0)
    p.add_argument("--timeout", type=float, default=20.0)
    p.set_defaults(func=cmd_identify)

    p = sub.add_parser("verify", help="比对两个模板文件（1:1，需要接着设备）")
    p.add_argument("tpl1")
    p.add_argument("tpl2")
    p.add_argument("--index", type=int, default=0)
    p.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    lib_dir = args.lib_dir or default_lib_dir()
    if not os.path.isdir(lib_dir):
        print(f"lib 目录不存在：{lib_dir}\n请用 --lib-dir 指定，或设置环境变量 LIVE20R_LIB_DIR", file=sys.stderr)
        return 2
    args.lib_dir = lib_dir
    ensure_ld_path(lib_dir) if os.name != "nt" else None
    try:
        return args.func(args)
    except ZKFingerError as exc:
        print(f"[ZKFingerError] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
