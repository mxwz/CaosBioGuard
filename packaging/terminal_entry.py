"""PyInstaller 入口：以包方式加载端侧终端 UI（sideUI.terminal）。"""

from __future__ import annotations

import multiprocessing
import sys

from sideUI.terminal.app import main

if __name__ == '__main__':
    multiprocessing.freeze_support()
    sys.exit(main())
