"""X2000 命令行调试工具。

用法示例::

    python -m x2000 --port COM3 version
    python -m x2000 --port COM3 status
    python -m x2000 --port COM3 verify --timeout 10
    python -m x2000 --port COM3 enroll-face --name 张三
    python -m x2000 --port COM3 enroll-palm --name 张三
    python -m x2000 --port COM3 list
    python -m x2000 --port COM3 delete --user-id 1
    python -m x2000 --port COM3 capture --number 0
    python -m x2000 --port COM3 doctor
    python -m x2000 --port COM3 watch --seconds 30
"""

from __future__ import annotations

import argparse
import sys
import time

from . import constants as C
from .client import X2000Client, parse_face_state
from .config import X2000Settings
from .errors import X2000Error
from .events import EVENT_FACE_STATE
from .service import X2000Service


def _print_note(nid, payload):
    if nid == C.NID_FACE_STATE:
        st = parse_face_state(payload)
        if st:
            print('  [NOTE] 识别状态: %s (left=%d top=%d right=%d bottom=%d yaw=%d pitch=%d roll=%d)'
                  % (st.state_name, st.left, st.top, st.right, st.bottom, st.yaw, st.pitch, st.roll))
        return
    if nid == C.NID_READY:
        print('  [NOTE] 模块已就绪')
        return
    if nid == C.NID_OTA_DONE:
        print('  [NOTE] OTA 完成')
        return
    if nid == C.NID_EYE_STATE:
        print('  [NOTE] 睁闭眼状态: %s' % (payload[0] if payload else ''))
        return
    print('  [NOTE] nid=0x%02X data=%s' % (nid if nid is not None else 0, payload.hex()))


def _cmd_version(client, args):
    print('软件版本:', client.get_version())
    print('库版本:', client.get_library_version())


def _cmd_status(client, args):
    st = client.get_status()
    print('模块状态: %s (code=%d)' % (C.MODULE_STATUS_NAMES.get(st, '未知'), st))


def _cmd_verify(client, args):
    print('开始鉴权（%ds 内请对准模组）...' % args.timeout)
    r = client.verify(timeout=args.timeout, verify_mode=args.mode, on_note=_print_note)
    if r.success:
        print('识别成功: user_id=%d name=%s admin=%d unlock_status=%d'
              % (r.user_id, r.user_name, r.admin, r.unlock_status))
    else:
        print('识别失败: %s' % C.result_name(r.result))


def _cmd_enroll_face(client, args):
    print('录入人脸（方向=%s）...' % args.direction)
    r = client.enroll_face(args.name, admin=args.admin, face_direction=args.direction,
                           timeout=args.timeout, on_note=_print_note)
    if r.success:
        print('录入成功: user_id=%d face_direction=0x%02X' % (r.user_id, r.face_direction))
    else:
        print('录入失败: %s' % C.result_name(r.result))


def _cmd_enroll_palm(client, args):
    print('录入掌静脉...')
    r = client.enroll_palm(args.name, admin=args.admin, timeout=args.timeout, on_note=_print_note)
    if r.success:
        print('录入成功: user_id=%d' % r.user_id)
    else:
        print('录入失败: %s' % C.result_name(r.result))


def _cmd_list(client, args):
    ids = client.get_all_user_ids(fmt=0)
    print('已注册用户数: %d' % len(ids))
    for uid in ids:
        info = client.get_user_info(uid)
        print('  user_id=%d name=%s admin=%d' % (info.user_id, info.user_name, info.admin))


def _cmd_delete(client, args):
    client.delete_user(args.user_id, user_type=args.user_type)
    print('已删除 user_id=%d' % args.user_id)


def _cmd_delete_all(client, args):
    client.delete_all(delete_type=args.type)
    print('已批量删除 (type=%d)' % args.type)


def _cmd_capture(client, args):
    data = client.capture_image(image_number=args.number, width=args.width, height=args.height)
    if not data:
        print('未获取到图片')
        return
    out = args.output or ('x2000_%d.jpg' % args.number)
    with open(out, 'wb') as f:
        f.write(data)
    print('已保存图片: %s (%d 字节)' % (out, len(data)))


# ----------------------------------------------------------------------
# 常驻模块命令：doctor / watch
# ----------------------------------------------------------------------
def _settings_from_args(args) -> X2000Settings:
    return X2000Settings.from_section({
        'port': args.port,
        'baudrate': args.baudrate,
        'encoding': args.encoding,
    })


def _run_module_command(args) -> int:
    service = X2000Service(_settings_from_args(args))
    try:
        service.start(wait_ready=True, timeout=service.settings.ready_timeout + 2.0)
        if not service.connected:
            print('串口连接失败: %s' % service.device.last_error, file=sys.stderr)
            return 1
        if args.command == 'doctor':
            return _cmd_doctor(service, args)
        return _cmd_watch(service, args)
    except X2000Error as exc:
        print('错误: %s' % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        service.stop()


def _cmd_doctor(service: X2000Service, args) -> int:
    health = service.health(probe=True)
    print('串口:', health.get('port'), '@', health.get('baudrate'))
    print('连接:', '已连接' if health.get('connected') else '未连接',
          '| READY:', '是' if health.get('ready') else '否')
    print('模块状态:', health.get('status_text', health.get('status_error', '未知')))
    print('软件版本:', health.get('version', health.get('version_error', '未知')))
    print('已注册用户数:', health.get('users', health.get('users_error', '未知')))
    if health.get('last_error'):
        print('最近错误:', health['last_error'])
    return 0


def _cmd_watch(service: X2000Service, args) -> int:
    def on_event(event):
        if event.kind == EVENT_FACE_STATE:
            data = event.data
            print('[人脸] %s left=%s top=%s right=%s bottom=%s yaw=%s pitch=%s roll=%s'
                  % (data.get('state_name'), data.get('left'), data.get('top'),
                     data.get('right'), data.get('bottom'), data.get('yaw'),
                     data.get('pitch'), data.get('roll')), flush=True)
            return
        if event.kind.startswith('device.') and event.kind not in (
                'device.note', 'device.reply', 'device.image'):
            print('[设备] %s %s' % (event.kind, event.data), flush=True)

    service.add_listener(on_event)
    seconds = float(getattr(args, 'seconds', 0) or 0)
    print('开始监听（Ctrl+C 退出）...' if seconds <= 0 else '监听 %.0f 秒...' % seconds, flush=True)
    deadline = time.monotonic() + seconds if seconds > 0 else None
    try:
        while deadline is None or time.monotonic() < deadline:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    service.remove_listener(on_event)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='X2000 模组串口调试工具')
    parser.add_argument('--port', '-p', required=True, help='串口设备，如 COM3 / /dev/ttyUSB0')
    parser.add_argument('--baudrate', '-b', type=int, default=115200, help='波特率，默认 115200')
    parser.add_argument('--encoding', default='utf-8', help='用户名编码，默认 utf-8')
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser('version', help='获取版本').set_defaults(func=_cmd_version)
    sub.add_parser('status', help='获取模块状态').set_defaults(func=_cmd_status)

    p = sub.add_parser('verify', help='鉴权解锁')
    p.add_argument('--timeout', type=int, default=10)
    p.add_argument('--mode', type=int, default=C.VERIFY_MODE_STANDARD)
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser('enroll-face', help='录入人脸（交互式单方向）')
    p.add_argument('--name', required=True)
    p.add_argument('--admin', type=int, default=0, choices=[0, 1])
    p.add_argument('--direction', type=int, default=C.FACE_DIRECTION_MIDDLE)
    p.add_argument('--timeout', type=int, default=30)
    p.set_defaults(func=_cmd_enroll_face)

    p = sub.add_parser('enroll-palm', help='录入掌静脉')
    p.add_argument('--name', required=True)
    p.add_argument('--admin', type=int, default=0, choices=[0, 1])
    p.add_argument('--timeout', type=int, default=30)
    p.set_defaults(func=_cmd_enroll_palm)

    sub.add_parser('list', help='列出已注册用户').set_defaults(func=_cmd_list)

    p = sub.add_parser('delete', help='删除单个用户')
    p.add_argument('--user-id', type=int, required=True)
    p.add_argument('--user-type', type=int, default=C.USER_TYPE_FACE, choices=[0, 1])
    p.set_defaults(func=_cmd_delete)

    p = sub.add_parser('delete-all', help='批量删除用户')
    p.add_argument('--type', type=int, default=C.DELALL_TYPE_ALL)
    p.set_defaults(func=_cmd_delete_all)

    p = sub.add_parser('capture', help='抓拍并下载图片')
    p.add_argument('--number', type=int, default=0)
    p.add_argument('--width', type=int, default=0)
    p.add_argument('--height', type=int, default=0)
    p.add_argument('--output', '-o', default='')
    p.set_defaults(func=_cmd_capture)

    sub.add_parser('doctor', help='自检串口 / 状态 / 版本 / 用户数').set_defaults(func=None)

    p = sub.add_parser('watch', help='常驻监听设备事件（人脸状态 / 连接状态）')
    p.add_argument('--seconds', type=float, default=0, help='监听时长，0 表示一直监听')
    p.set_defaults(func=None)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ('doctor', 'watch'):
        return _run_module_command(args)

    client = X2000Client(args.port, baudrate=args.baudrate, name_encoding=args.encoding)
    try:
        client.connect(wait_ready=False)
        args.func(client, args)
    except X2000Error as e:
        print('错误: %s' % e, file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
