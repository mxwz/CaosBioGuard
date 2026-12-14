#!/usr/bin/env python3
"""在本机重置 CaosBioGuard 的口令（Web 后台管理员密码 / 端侧管理员 PIN）。

为什么不做成 Web 页面上的「重置密码」按钮
----------------------------------------
后台的安全设置页要先登录才能进；真正忘记密码的人根本到不了那里。把重置放进
页面，等于给「已经拿到会话的人」一个免旧密码改密的入口，收益为零、风险为负。
所以重置坚持留在**能登进这台机器**（SSH / 物理键盘 / 云控制台）这条路径上：

    python scripts/reset_admin_password.py --config cloud.ini --random

它做的事：备份配置 → 写入 PBKDF2-SHA256 哈希（与 web_admin 的校验格式一致）
→ 随机密码只打印一次 → 提示重启。改完必须重启后台进程才生效，因为
``setup_auth()`` 只在进程启动时读一次 Token/Salt。

端侧 PIN 是另一套凭证（``edge.ini`` 的 ``[Terminal] admin_pin``），忘记时用
``--target pin`` 清空，重启终端后会重新走「第一次进入，设置 PIN」的流程。

用法
----
    # 随机生成 24 位新密码（推荐）
    python scripts/reset_admin_password.py --random

    # 自己指定（交互输入，不进 shell 历史）
    python scripts/reset_admin_password.py

    # 只看会改什么，不落盘
    python scripts/reset_admin_password.py --random --dry-run

    # 清空端侧 PIN（树莓派/一体机）
    python scripts/reset_admin_password.py --target pin

    # 指定配置文件
    python scripts/reset_admin_password.py --config /opt/caosguard/cloud.ini --random
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import secrets
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, Optional

ROOT = Path(__file__).resolve().parents[1]
ITERATIONS = 200_000
MIN_LENGTH = 8


# ---------------------------------------------------------------------------
# 哈希：格式与 web_admin/app.py 的 verify_password 保持一致
# ---------------------------------------------------------------------------
def hash_password_pbkdf2(password: str, iterations: int = ITERATIONS) -> str:
    """``pbkdf2_sha256$<iterations>$<salt>$<digest>``，salt 为 16 字节 hex。"""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        'sha256', password.encode('utf-8'), bytes.fromhex(salt), iterations
    ).hex()
    return f'pbkdf2_sha256${iterations}${salt}${digest}'


def verify_password(password: str, stored: str) -> bool:
    """只用于自检：脚本写完后确认落盘值能被同一套算法校验通过。"""
    if not stored.startswith('pbkdf2_sha256$'):
        return False
    try:
        _algorithm, iterations, salt, digest = stored.split('$')
        expected = hashlib.pbkdf2_hmac(
            'sha256', password.encode('utf-8'), bytes.fromhex(salt), int(iterations)
        ).hex()
    except (TypeError, ValueError):
        return False
    import hmac as _hmac
    return _hmac.compare_digest(digest, expected)


# ---------------------------------------------------------------------------
# ini 行级编辑：只动目标键，保留注释、空行、大小写与换行符
# ---------------------------------------------------------------------------
def _read_text(path: Path) -> tuple[str, str]:
    raw = path.read_text(encoding='utf-8')
    newline = '\r\n' if '\r\n' in raw else '\n'
    return raw, newline


def _section_bounds(lines: list[str], section: str) -> Optional[tuple[int, int]]:
    """返回 ``[start, end)``：start 是段头行号，end 是下一段段头之前。"""
    target = f'[{section.lower()}]'
    for index, line in enumerate(lines):
        if line.strip().lower() == target:
            end = len(lines)
            for probe in range(index + 1, len(lines)):
                if lines[probe].strip().startswith('['):
                    end = probe
                    break
            return index, end
    return None


def _patch_section(lines: list[str], section: str,
                   values: Dict[str, str], create: bool) -> bool:
    """把 ``values``（键名一律小写）写进指定段；返回是否真的发生了修改。"""
    bounds = _section_bounds(lines, section)
    if bounds is None:
        if not create:
            return False
        while lines and lines[-1].strip() == '':
            lines.pop()
        if lines:
            lines.append('')
        lines.append(f'[{section}]')
        for key, value in values.items():
            lines.append(f'{key} = {value}' if value else f'{key} =')
        return True

    start, end = bounds
    pending = dict(values)
    changed = False
    for index in range(start + 1, end):
        stripped = lines[index].strip()
        if '=' not in stripped:
            continue
        key = stripped.split('=', 1)[0].strip().lower()
        if key not in pending:
            continue
        indent = lines[index][: len(lines[index]) - len(lines[index].lstrip())]
        value = pending.pop(key)
        replacement = f'{indent}{key} = {value}' if value else f'{indent}{key} ='
        if replacement != lines[index]:
            lines[index] = replacement
            changed = True

    if pending:
        insert_at = end
        while insert_at > start + 1 and lines[insert_at - 1].strip() == '':
            insert_at -= 1
        new_lines = [f'{k} = {v}' if v else f'{k} =' for k, v in pending.items()]
        lines[insert_at:insert_at] = new_lines
        changed = True
    return changed


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _backup(path: Path) -> Path:
    stamp = time.strftime('%Y%m%d-%H%M%S')
    target = path.with_name(f'{path.name}.bak-{stamp}')
    shutil.copy2(path, target)
    return target


# ---------------------------------------------------------------------------
# 两个重置动作
# ---------------------------------------------------------------------------
def reset_web_password(path: Path, password: Optional[str] = None,
                       dry_run: bool = False, backup: bool = True) -> Dict[str, object]:
    """写 ``[WebAdmin] token/salt``；返回 {'ok','password','config','backup'}。"""
    if not path.exists():
        raise FileNotFoundError(f'配置文件不存在：{path}')
    if password is None:
        password = secrets.token_hex(12)
    if len(password) < MIN_LENGTH:
        raise ValueError(f'密码至少 {MIN_LENGTH} 位')

    token = hash_password_pbkdf2(password)
    # salt 只用于兼容历史 MD5 口令；新值随机生成，避免沿用旧盐
    salt = secrets.token_hex(4)
    if not verify_password(password, token):
        raise RuntimeError('哈希自检失败，已中止，未写入任何内容')

    raw, newline = _read_text(path)
    lines = raw.splitlines()
    changed = _patch_section(lines, 'WebAdmin', {'token': token, 'salt': salt}, create=True)
    backup_path: Optional[Path] = None
    if changed and not dry_run:
        if backup:
            backup_path = _backup(path)
        _write_atomic(path, newline.join(lines) + newline)
    return {'ok': True, 'password': password, 'config': path,
            'backup': backup_path, 'dry_run': dry_run, 'changed': changed}


def reset_terminal_pin(path: Path, dry_run: bool = False,
                       backup: bool = True) -> Dict[str, object]:
    """清空 ``[Terminal] admin_pin``（并清 ``[Kiosk]``，否则会回退到旧的 Kiosk 值）。"""
    if not path.exists():
        raise FileNotFoundError(f'配置文件不存在：{path}')
    raw, newline = _read_text(path)
    lines = raw.splitlines()
    changed = _patch_section(lines, 'Terminal', {'admin_pin': ''}, create=True)
    changed = _patch_section(lines, 'Kiosk', {'admin_pin': ''}, create=True) or changed
    backup_path: Optional[Path] = None
    if changed and not dry_run:
        if backup:
            backup_path = _backup(path)
        _write_atomic(path, newline.join(lines) + newline)
    return {'ok': True, 'config': path, 'backup': backup_path,
            'dry_run': dry_run, 'changed': changed}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _default_config(target: str) -> Path:
    if target == 'pin':
        env = os.environ.get('CAOS_EDGE_CONFIG', '').strip()
        return Path(env) if env else ROOT / 'edge.ini'
    env = os.environ.get('CAOS_CONFIG_PATH', '').strip()
    if env:
        return Path(env)
    return ROOT / 'cloud.ini'


def _read_password_interactive() -> str:
    password = getpass.getpass('请输入新的管理员密码（不会写入 shell 历史）: ').strip()
    if not password:
        raise SystemExit('已取消：密码不能为空')
    if getpass.getpass('再输入一次确认: ').strip() != password:
        raise SystemExit('已取消：两次输入不一致')
    return password


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='重置 CaosBioGuard 后台管理员密码或端侧管理员 PIN（本机执行）')
    parser.add_argument('--target', choices=('web', 'pin'), default='web',
                        help='web=后台登录密码（默认）；pin=端侧管理员 PIN')
    parser.add_argument('--config', type=Path, default=None,
                        help='配置文件路径，默认 cloud.ini（web）/ edge.ini（pin）')
    parser.add_argument('--random', action='store_true',
                        help='随机生成 24 位十六进制密码（推荐）')
    parser.add_argument('--password', default=None,
                        help='直接给密码：会进 shell 历史，不建议；仅自动化时使用')
    parser.add_argument('--dry-run', action='store_true', help='只显示会改什么，不落盘')
    parser.add_argument('--no-backup', action='store_true', help='不生成 .bak-时间戳 备份')
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    path = args.config or _default_config(args.target)
    backup = not args.no_backup

    try:
        if args.target == 'pin':
            result = reset_terminal_pin(path, dry_run=args.dry_run, backup=backup)
        else:
            password = args.password
            if password is None:
                password = secrets.token_hex(12) if args.random else _read_password_interactive()
            result = reset_web_password(path, password=password,
                                        dry_run=args.dry_run, backup=backup)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f'失败：{exc}', file=sys.stderr)
        return 2

    print(f'配置文件：{path}')
    if result.get('backup'):
        print(f'已备份：{result["backup"]}')
    if not result.get('changed'):
        print('没有发生修改（目标键值本来就一致）。')
        return 0
    if args.dry_run:
        print('--dry-run：以上修改未写入，配置文件保持原样。')
        return 0

    if args.target == 'pin':
        print('端侧管理员 PIN 已清空。')
        print('重启端侧（树莓派：bash deploy/pi/stop_all.sh && bash deploy/pi/run_all.sh）后，')
        print('下次从右下角进入管理台会重新要求设置 4–8 位数字 PIN。')
        return 0

    print('\n新密码（只显示这一次，请立刻抄到安全的地方）：')
    print(f'    {result["password"]}\n')
    print('注意：后台进程只在启动时读 Token/Salt，必须重启才生效：')
    print('    树莓派：bash deploy/pi/stop_all.sh && bash deploy/pi/run_all.sh')
    print('    systemd：sudo systemctl restart caos-cloud')
    print('    Docker：docker compose restart web')
    print('重启后用新密码登录后台；登录后在「系统设置 → 安全设置」可以再改。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
