"""PyInstaller 入口：纯识别版端侧终端。

启动前把构建版本钉死为 ``pure``，与源码/配置里的 ``exposure`` 无关；
打包时同时排除 ``sideUI.terminal.admin``，产物里不包含管理台代码。
"""

from __future__ import annotations

import multiprocessing
import os
import sys

os.environ['CAOS_TERMINAL_EDITION'] = 'pure'

from sideUI.terminal.app import main  # noqa: E402

if __name__ == '__main__':
    multiprocessing.freeze_support()
    sys.exit(main())
