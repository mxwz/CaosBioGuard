# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 规格：纯识别版端侧终端（不含管理台代码）。

与 ``edge_terminal.spec`` 的差别：
- 入口 ``terminal_pure_entry.py`` 把 ``CAOS_TERMINAL_EDITION`` 钉死为 ``pure``；
- 排除 ``sideUI.terminal.admin``，现场改 config 也开不出后台；
- 产物名 ``CaosBioGuardTerminalPure``，可与完整版同机共存。

用法（在项目根执行）：
    python -m PyInstaller packaging/edge_terminal_pure.spec --noconfirm --clean
"""

import os
import sys

from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

model_dir = os.path.expanduser(os.path.join('~', '.insightface', 'models', 'buffalo_l'))
datas = [('iic/digit_hmm.npz', 'iic')]
if os.path.isdir(model_dir):
    datas.append((model_dir, os.path.join('insightface', 'models', 'buffalo_l')))

hiddenimports = [
    name for name in (
        collect_submodules('sideUI.terminal')
        + collect_submodules('sideUI.kiosk')
        + collect_submodules('ui_kit')
        + collect_submodules('biometrics')
        + collect_submodules('hardware')
    )
    if not name.endswith('.admin')
] + ['version', 'managers', 'registry', 'deployment']

a = Analysis(
    [os.path.join(ROOT, 'packaging', 'terminal_pure_entry.py')],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'pandas', 'IPython', 'pytest',
              'sideUI.terminal.admin'],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='CaosBioGuardTerminalPure',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='CaosBioGuardTerminalPure',
)
