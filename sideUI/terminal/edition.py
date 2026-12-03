"""端侧终端的构建版本。

``CAOS_TERMINAL_EDITION=pure`` 由打包入口设置，运行期不可逆：纯识别版不会
实例化管理台，也不会因为现场把 ``exposure`` 改成 ``hidden`` 而获得后台。
源码运行默认 ``full``，便于开发和测试。
"""

from __future__ import annotations

import os

PURE = 'pure'
FULL = 'full'


def current_edition() -> str:
    value = os.environ.get('CAOS_TERMINAL_EDITION', '').strip().lower()
    return PURE if value == PURE else FULL


def is_pure_edition() -> bool:
    return current_edition() == PURE
