"""统一启动器：一个进程拉起 Web 管理后台 + 端侧 UI（Windows/Ubuntu/Debian/树莓派通用）。

为什么要它：开机自启、现场一键启动、以及“关掉 UI 就把后台一起收掉”这三件事，
如果各写一套 .bat/.sh/systemd 就会分叉。这里只保留一份 Python 实现：

- ``[UI] app``：``terminal``（生产端一体机，默认）或 ``kiosk``（演示/兼容形态，
  只为旧机器和演示保留，不再新增功能；设备类参数统一在 terminal 管理台写入）；
- ``[WebAdmin] port``：后台端口，默认 6100，监听 0.0.0.0（非回环）；
- ``--ui web``：只起后台，用于纯服务器部署；
- 退出 UI 时自动结束后台子进程，避免残留占端口。

用法::

    python deploy/launch.py                # 按 edge.ini / cloud.ini 起 UI + 后台
    python deploy/launch.py --ui kiosk     # 临时切回 Kiosk（演示/兼容，功能冻结）
    python deploy/launch.py --ui web       # 只起后台
    python deploy/launch.py --no-web       # 只起 UI
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime_lock import InstanceLock  # noqa: E402

LOG_DIR = ROOT / 'logs'

# 崩溃重启策略：退避 + 熔断，避免“一崩就重启”空转把 CPU 吃满
FAIL_WINDOW = 600          # 统计窗口：10 分钟
WEB_MAX_FAILS = 5          # 后台窗口内最多重启 5 次
UI_MAX_FAILS = 6           # 终端窗口内最多重启 6 次
BACKOFF = (3, 5, 10, 20, 40, 60)


def _port_open(port: int, host: str = '127.0.0.1', timeout: float = 0.4) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def _read_config():
    """只读节点/边缘配置，用标准库 configparser，避免启动器把 cv2/onnxruntime 拉起来。"""
    import configparser
    from config_paths import node_config_path
    parser = configparser.ConfigParser()
    path = node_config_path()
    if path.exists():
        parser.read(path, encoding='utf-8')
    return parser


def _read_cloud_config():
    import configparser
    from config_paths import cloud_config_path
    parser = configparser.ConfigParser()
    path = cloud_config_path()
    if path.exists():
        parser.read(path, encoding='utf-8')
    return parser


def _value(parser, section: str, key: str, default: str = '') -> str:
    try:
        return parser.get(section, key, fallback=default) or default
    except Exception:
        return default


def _face_store_mode_signature() -> tuple[bool, bool]:
    """返回 (Cloud.enabled, 是否使用云端 MySQL 人脸库)。

    face_store 在 web_admin 启动时绑定，运行中切模式必须重启后台才能生效。
    启动器用这个签名做“改完配置自动重启”，避免用户手工杀进程。
    """
    parser = _read_cloud_config()
    enabled = _value(parser, 'Cloud', 'enabled', 'false').strip().lower() in {
        '1', 'true', 'yes', 'on'
    }
    mode = _value(parser, 'Cloud', 'FaceStore', 'auto').strip().lower()
    password = _value(parser, 'MySQL', 'Password', '').strip()
    use_cloud = bool(enabled and (
        mode == 'cloud' or (mode != 'local' and bool(password))
    ))
    return enabled, use_cloud


def _ensure_dirs() -> None:
    for rel in ('logs', 'dd', 'sideUI/dd', 'sideUI/face_images', 'web_admin/uploads'):
        (ROOT / rel).mkdir(parents=True, exist_ok=True)


_EFFECTIVE_SERVICES = ''


def _node_services_label() -> str:
    config = _read_config()
    raw_services = _value(config, 'Deployment', 'services', '').strip()
    if raw_services:
        services = {s.strip().lower() for s in raw_services.split(',') if s.strip()}
    else:
        services = {'cloud', 'edge'}
    return ','.join(sorted(s for s in services if s in ('cloud', 'edge')))


def _is_orphan_project_web(pid: int) -> bool:
    """判断 /proc/<pid> 是否为本项目上一代启动器崩溃遗留的孤儿 web_admin 进程。

    严格条件（缺一不可，绝不错杀其他项目或其他用户手工启动的存活受管进程）：
    1. cmdline 含独立参数 ``web_admin.app``（匹配 ``python -m web_admin.app``）；
    2. 进程工作目录 realpath 等于本仓库 ROOT；
    3. PPid == 1，或其环境变量 ``CAOS_LAUNCHER_PID`` 指向的启动器进程已不存在。
    """
    if not sys.platform.startswith('linux') or pid <= 0 or pid == os.getpid():
        return False
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as fh:
            args = [a.decode('utf-8', errors='ignore') for a in fh.read().split(b'\x00') if a]
        if 'web_admin.app' not in args:
            return False
        cwd = os.path.realpath(os.readlink(f'/proc/{pid}/cwd'))
        if cwd != os.path.realpath(str(ROOT)):
            return False
        ppid = 0
        with open(f'/proc/{pid}/status', encoding='utf-8', errors='ignore') as fh:
            for line in fh:
                if line.startswith('PPid:'):
                    ppid = int(line.split()[1])
                    break
        if ppid == 1:
            return True
        with open(f'/proc/{pid}/environ', 'rb') as fh:
            env_pairs = fh.read().decode('utf-8', errors='ignore').split('\x00')
        env_map = {}
        for kv in env_pairs:
            if '=' in kv:
                k, v = kv.split('=', 1)
                env_map[k] = v
        launcher_pid_str = str(env_map.get('CAOS_LAUNCHER_PID') or '').strip()
        if launcher_pid_str.isdigit() and int(launcher_pid_str) > 0:
            lpid = int(launcher_pid_str)
            if not os.path.isdir(f'/proc/{lpid}'):
                return True
            # 启动器还在但子进程的 PPid 既不是它也不是 1（异常双重 fork），且启动器不是自己的父进程
            if lpid != ppid and not os.path.isdir(f'/proc/{ppid}'):
                return True
        return False
    except Exception:
        return False


def _cleanup_orphan_project_web() -> int:
    """启动 Web 子进程前清理上一代异常退出遗留的本项目孤儿后台，返回清理数量。"""
    if not sys.platform.startswith('linux'):
        return 0
    victims: list[int] = []
    try:
        pids = [int(name) for name in os.listdir('/proc') if name.isdigit()]
    except Exception:
        return 0
    for pid in pids:
        if _is_orphan_project_web(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                victims.append(pid)
            except Exception:
                continue
    if not victims:
        return 0
    deadline = time.time() + 3.0
    while time.time() < deadline:
        alive = [p for p in victims if os.path.isdir(f'/proc/{p}')]
        if not alive:
            return len(victims)
        time.sleep(0.1)
    for p in list(victims):
        if os.path.isdir(f'/proc/{p}'):
            try:
                os.kill(p, signal.SIGKILL)
            except Exception:
                pass
    time.sleep(0.2)
    return len(victims)


def start_web_admin(port: int, effective_services: str = '') -> subprocess.Popen | None:
    """后台已在跑就不重复拉；返回子进程句柄，用于退出时回收。"""
    cleaned = _cleanup_orphan_project_web()
    if cleaned:
        print(f'[launch] 已清理上一代异常退出遗留的孤儿 Web 后台进程 {cleaned} 个', flush=True)
    if _port_open(port):
        print(f'[launch] Web 后台已在 {port} 端口运行，跳过启动')
        return None
    global _EFFECTIVE_SERVICES
    services_label = (effective_services or _EFFECTIVE_SERVICES or _node_services_label()).strip()
    _EFFECTIVE_SERVICES = services_label
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOG_DIR / 'web_admin.log', 'a', encoding='utf-8', buffering=1)
    env = dict(os.environ)
    env['CAOS_SUPERVISED'] = '1'
    env['CAOS_PDEATHSIG'] = '1'
    env['CAOS_LAUNCHER_PID'] = str(os.getpid())
    # 运行模式跟配置走：[WebAdmin] debug=1 用 Flask 调试服务器，否则 Waitress 生产模式
    debug_mode = _value(_read_cloud_config(), 'WebAdmin', 'debug', '0').strip().lower() in {
        '1', 'true', 'yes', 'on'
    }
    env['FLASK_ENV'] = 'development' if debug_mode else 'production'
    env['FLASK_PORT'] = str(port)
    env['PYTHONUNBUFFERED'] = '1'
    from config_paths import cloud_config_path, edge_config_path
    env['CAOS_CONFIG_PATH'] = str(cloud_config_path())
    # 明确告知 Web 子进程本机实际角色与 edge.ini 位置（否则纯边缘 Web 会把 cloud.ini 默认角色当成云端）
    if services_label:
        env['CAOS_NODE_SERVICES'] = services_label
    env['CAOS_RUNTIME_SPLIT_INI'] = '1'
    if edge_config_path().exists():
        env['CAOS_EDGE_CONFIG'] = str(edge_config_path())
    proc = subprocess.Popen([sys.executable, '-m', 'web_admin.app'], cwd=str(ROOT),
                            env=env, stdout=log, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    # 等端口就绪，最多 20 秒；起不来也不阻塞 UI
    for _ in range(40):
        if _port_open(port):
            break
        if proc.poll() is not None:
            print('[launch] Web 后台启动失败，详见 logs/web_admin.log')
            break
        time.sleep(0.5)
    return proc


def stop_web_admin(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _watch_web_admin(port: int, holder: dict, stop: "threading.Event") -> None:
    """后台进程掉了就自动拉起；连续崩溃时退避并熔断，避免空转吃 CPU。"""
    fails: list[float] = []
    while not stop.wait(3.0):
        proc = holder.get('proc')
        if holder.get('restarting'):
            continue
        if proc is None:
            continue
        if proc.poll() is None:
            continue
        now = time.time()
        # Web 后台自己请求的重启（如切换开发/生产模式）：不算崩溃，不做退避
        marker = ROOT / 'dd' / '.web_restart_requested'
        if marker.exists():
            try:
                marker.unlink()
            except OSError:
                pass
            fails = []
            print('[launch] Web 后台请求重启（切换运行模式），立即拉起', flush=True)
            holder['proc'] = start_web_admin(port)
            continue
        fails = [t for t in fails if now - t < FAIL_WINDOW]
        fails.append(now)
        if len(fails) >= WEB_MAX_FAILS:
            _write_block(f'Web 后台 {int(FAIL_WINDOW / 60)} 分钟内连续崩溃 {len(fails)} 次，已停止自动重启')
            print('[launch] Web 后台反复崩溃，已停止自动重启（修复后执行 deploy/pi/wake.sh）',
                  flush=True)
            return
        delay = BACKOFF[min(len(fails) - 1, len(BACKOFF) - 1)]
        print(f'[launch] Web 后台进程已退出，{delay}s 后自动重启（本轮第 {len(fails)} 次）', flush=True)
        stop.wait(delay)
        if stop.is_set():
            return
        holder['proc'] = start_web_admin(port)
        print('[launch] Web 后台重启完成' if holder['proc'] else
              '[launch] Web 后台重启失败，下轮再试', flush=True)


def _restart_web_admin(port: int, holder: dict) -> None:
    """停止并重新拉起后台，让 face_store 按新配置重新绑定。"""
    holder['restarting'] = True
    try:
        stop_web_admin(holder.get('proc'))
        for _ in range(20):
            if not _port_open(port):
                break
            time.sleep(0.5)
        holder['proc'] = start_web_admin(port)
    finally:
        holder['restarting'] = False


def _watch_face_store_mode(port: int, holder: dict, stop: "threading.Event") -> None:
    """检测 Cloud.enabled / MySQL 人脸库配置变化，自动重启后台。

    `face_store`、MySQL 连接和 `_edge_command_loop` 都在 web_admin 启动时确定；
    运行中改模式后不重启，后台仍会拿旧后端。启动器负责兜底重启。
    """
    baseline = _face_store_mode_signature()
    while not stop.wait(3.0):
        try:
            signature = _face_store_mode_signature()
        except Exception:
            continue
        if signature == baseline:
            continue
        baseline = signature
        enabled, use_cloud = signature
        print(f'[launch] 检测到云边存储模式变化 enabled={enabled} cloud_store={use_cloud}，'
              '正在重启 Web 后台', flush=True)
        _restart_web_admin(port, holder)
        print('[launch] Web 后台已按新模式重启' if holder.get('proc') else
              '[launch] Web 后台重启失败，请查看 logs/web_admin.log', flush=True)


def _write_block(reason: str) -> None:
    try:
        (ROOT / 'dd').mkdir(parents=True, exist_ok=True)
        (ROOT / 'dd' / 'launcher_blocked.json').write_text(
            json.dumps({'reason': reason, 'blocked_at': time.time()}, ensure_ascii=False),
            encoding='utf-8')
    except Exception:
        pass


def _ensure_edge_sync_token(timeout: float = 8.0) -> None:
    """同机部署时，把云端生成的 token 复制到 edge.ini 的 [Sync] token。

    新装机器第一次启动时，cloud.ini 的 [WebAdmin] token 由 Web 后台生成；
    edge.ini 不能一直空着，否则边缘 probe 会 401。独立边缘机没有本机
    cloud.ini，仍需管理员手工填 token。
    """
    from config_paths import cloud_config_path, edge_config_path
    edge_path = edge_config_path()
    cloud_path = cloud_config_path()
    if not edge_path.exists() or not cloud_path.exists():
        return
    edge = configparser.ConfigParser()
    edge.read(edge_path, encoding='utf-8')
    if str(edge.get('Sync', 'token', fallback='')).strip():
        return

    deadline = time.time() + timeout
    while time.time() < deadline:
        cloud = configparser.ConfigParser()
        cloud.read(cloud_path, encoding='utf-8')
        token = str(cloud.get('WebAdmin', 'token', fallback='')).strip()
        if token:
            if not edge.has_section('Sync'):
                edge.add_section('Sync')
            edge.set('Sync', 'token', token)
            with open(edge_path, 'w', encoding='utf-8') as fh:
                edge.write(fh)
            print('[launch] 已把 cloud.ini 的 Web token 同步到 edge.ini [Sync] token', flush=True)
            return
        time.sleep(0.5)


def run_ui(kind: str, skip_layout_chooser: bool = False) -> int:
    # 只有开机自启（无人值守）才跳过“首次布局选择”；手动/部署启动保留首启向导，
    # 否则新设备第一次上电永远见不到布局选择页。
    if skip_layout_chooser:
        os.environ.setdefault('CAOS_SKIP_LAYOUT_CHOOSER', '1')
    if kind == 'kiosk':
        from sideUI.kiosk.app import main as ui_main
        return ui_main()
    from sideUI.terminal.app import main as ui_main
    # 显式传空参数：自启时命令行里带的是本启动器的参数，不能漏给终端
    return ui_main([])


def main() -> int:
    parser = argparse.ArgumentParser(description='Caos BioGuard 统一启动器')
    parser.add_argument('--ui', choices=('terminal', 'kiosk', 'web'), default='',
                        help='覆盖 [UI] app；web 表示只起后台')
    parser.add_argument('--no-web', action='store_true', help='只起 UI，不起后台')
    parser.add_argument('--autostart', action='store_true', help='自启入口（日志标记）')
    args = parser.parse_args()

    os.chdir(ROOT)
    _ensure_dirs()

    from config_paths import ensure_runtime_configs
    ensure_runtime_configs()
    config = _read_config()
    kind = (args.ui or _value(config, 'UI', 'app', 'terminal')).strip().lower()
    if kind not in ('terminal', 'kiosk', 'web'):
        kind = 'terminal'

    raw_services = _value(config, 'Deployment', 'services', '').strip()
    if raw_services:
        services = {s.strip().lower() for s in raw_services.split(',') if s.strip()}
    else:
        # 旧配置没有 services：沿用“UI + 本地后台”的行为
        services = {'cloud', 'edge'}
    has_edge = 'edge' in services
    has_cloud = 'cloud' in services
    if args.ui == 'web':
        has_edge, has_cloud = False, True
    if not has_edge and not has_cloud:
        print('[launch] [Deployment] services 为空或非法（cloud/edge）', flush=True)
        return 2
    if not has_edge:
        kind = 'web'
    eff_services = set()
    if has_cloud:
        eff_services.add('cloud')
    if has_edge:
        eff_services.add('edge')
    os.environ['CAOS_NODE_SERVICES'] = ','.join(sorted(eff_services))
    os.environ['CAOS_RUNTIME_SPLIT_INI'] = '1'
    try:
        port = int(_value(_read_cloud_config(), 'WebAdmin', 'port', '6100'))
    except ValueError:
        port = 6100

    print(f'[launch] root={ROOT} services={",".join(sorted(services))} '
          f'ui={kind} port={port} autostart={args.autostart}', flush=True)

    lock = InstanceLock(ROOT / 'dd' / 'instance.lock')
    device_id = _value(config, 'Sync', 'device_id', '')
    lock_meta = ','.join(sorted(services)) + (f';device={device_id}' if device_id else '')
    if not lock.acquire(lock_meta):
        print(f'[launch] 本机已有 CaosBioGuard 实例在运行：{lock.describe()}', flush=True)
        print('[launch] 一台机器只允许一个实例；先 stop_all/wake，或结束旧进程再启动。', flush=True)
        return 3
    os.environ['CAOS_INSTANCE_LOCKED'] = '1'

    # 云端服务需要后台；边缘服务需要本地后台（除非明确 --no-web）。
    need_web = has_cloud or (has_edge and not args.no_web)
    os.environ['CAOS_NODE_SERVICES'] = ','.join(sorted(eff_services))
    web_proc = start_web_admin(port, ','.join(sorted(eff_services))) if need_web else None
    if has_edge and web_proc is not None:
        _ensure_edge_sync_token()
    holder = {'proc': web_proc}
    stop = threading.Event()
    if web_proc is not None:
        threading.Thread(target=_watch_web_admin, args=(port, holder, stop),
                         name='web-watchdog', daemon=True).start()
        threading.Thread(target=_watch_face_store_mode, args=(port, holder, stop),
                         name='face-store-mode-watchdog', daemon=True).start()
    def _handle_sigterm(signum, frame):
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except Exception:
        pass

    if kind == 'web':
        print('[launch] 仅云端服务：后台已启动，无终端 UI', flush=True)
        try:
            while True:
                proc = holder.get('proc')
                if proc is None or proc.poll() is not None:
                    time.sleep(1.0)
                    continue
                time.sleep(1.0)
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            stop.set()
            stop_web_admin(holder.get('proc'))
            lock.release()
        return 0

    try:
        # 终端异常退出（崩溃/被杀）自动拉起；正常退出（返回 0）就真的退出。
        # 连续崩溃走退避，窗口内超限直接熔断，避免无限重启占满 CPU。
        fails: list[float] = []
        while True:
            try:
                code = run_ui(kind, skip_layout_chooser=bool(args.autostart))
            except Exception as exc:  # noqa: BLE001 - 现场兜底，不能让整栈一起死
                print(f'[launch] UI 异常退出：{exc!r}', flush=True)
                code = 1
            if code == 0:
                return 0
            now = time.time()
            fails = [t for t in fails if now - t < FAIL_WINDOW]
            fails.append(now)
            if len(fails) >= UI_MAX_FAILS:
                _write_block(f'终端 {int(FAIL_WINDOW / 60)} 分钟内连续崩溃 {len(fails)} 次，已停止自动重启')
                print('[launch] 终端反复崩溃，已停止自动重启（修复后执行 deploy/pi/wake.sh）',
                      flush=True)
                return code
            delay = BACKOFF[min(len(fails) - 1, len(BACKOFF) - 1)]
            print(f'[launch] UI 异常退出，{delay}s 后重启（本轮第 {len(fails)} 次）', flush=True)
            time.sleep(delay)
    finally:
        stop.set()
        stop_web_admin(holder.get('proc'))
        lock.release()


if __name__ == '__main__':
    raise SystemExit(main())
