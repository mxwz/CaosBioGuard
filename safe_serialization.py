"""受限 pickle 反序列化：仅放行 numpy 特征向量与基础容器/标量类型。

本地旧版 ``face_database.pkl`` / 管理员列表用于历史迁移，普通 ``pickle.load`` 允许执行任意
``__reduce__`` 可调用对象（RCE）。这里限制 ``find_class`` 白名单，未知全局引用一律拒绝，
同时完整支持旧版 numpy 数组（含 numpy 1.x / 2.x 的 ``_reconstruct``/``scalar`` 路径）。
"""

from __future__ import annotations

import io
import os
import pickle
from typing import Any, BinaryIO

MAX_PICKLE_BYTES = 64 * 1024 * 1024  # 64 MiB 上限，防止超大畸形文件撑爆内存

_NUMPY_SCALARS = {
    'float16', 'float32', 'float64', 'longdouble',
    'int8', 'int16', 'int32', 'int64',
    'uint8', 'uint16', 'uint32', 'uint64',
    'bool_', 'complex64', 'complex128',
}


class _RestrictedUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:  # noqa: N802 (stdlib hook)
        if module in ('numpy.core.multiarray', 'numpy._core.multiarray'):
            if name in ('_reconstruct', 'scalar'):
                return super().find_class(module, name)
        if module in ('numpy.core.numeric', 'numpy._core.numeric') and name in ('scalar',):
            return super().find_class(module, name)
        if module in ('numpy', 'numpy.core', 'numpy._core'):
            if name in {'ndarray', 'dtype'} | _NUMPY_SCALARS:
                return super().find_class(module, name)
        if module == 'builtins' and name in (
                'set', 'frozenset', 'slice', 'complex', 'bytearray'):
            return super().find_class(module, name)
        if module == 'collections' and name == 'OrderedDict':
            return super().find_class(module, name)
        raise pickle.UnpicklingError(
            f'禁止反序列化未授权的全局类型: {module}.{name}')


def safe_pickle_load(file: BinaryIO) -> Any:
    """以白名单方式从二进制流读取 pickle（限制 64 MiB）。"""
    try:
        size = os.fstat(file.fileno()).st_size
        if size > MAX_PICKLE_BYTES:
            raise pickle.UnpicklingError(f'pickle 文件过大: {size} bytes')
    except (OSError, AttributeError, io.UnsupportedOperation):
        pass
    return _RestrictedUnpickler(file).load()


def safe_pickle_loads(data: bytes) -> Any:
    """以白名单方式从字节串读取 pickle（限制 64 MiB）。"""
    if data is None or len(data) > MAX_PICKLE_BYTES:
        raise pickle.UnpicklingError('pickle 数据为空或超过大小上限')
    return _RestrictedUnpickler(io.BytesIO(data)).load()
