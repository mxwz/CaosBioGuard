"""安全解压插件与模板压缩包。"""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Tuple

# 解压安全限额（模块常量便于部署调优与单测注入更小阈值）
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024      # 压缩包原始字节上限：50 MiB
MAX_TOTAL_BYTES = 256 * 1024 * 1024       # 解压后所有条目总字节上限：256 MiB
MAX_MEMBER_BYTES = 64 * 1024 * 1024       # 单个条目解压后字节上限：64 MiB
MAX_ENTRIES = 1000                        # 最大文件条目数


def _validated_target(root: Path, name: str) -> Path:
    # 同时归一化反斜杠与正斜杠，避免 Windows 风格的 '..\evil' 在 POSIX 下绕过 parts 检查
    norm = name.replace('\\', '/')
    if not norm or norm.startswith('/'):
        raise ValueError(f'压缩包包含非法路径: {name}')
    # 拒绝 Windows 盘符前缀（如 C:/evil）
    if len(norm) >= 2 and norm[1] == ':':
        raise ValueError(f'压缩包包含非法盘符路径: {name}')
    pure = PurePosixPath(norm)
    parts = [p for p in pure.parts if p not in ('', '.')]
    if not parts or '..' in parts:
        raise ValueError(f'压缩包路径越界: {name}')
    target = root.joinpath(*parts).resolve()
    if not str(target).startswith(str(root) + os.sep):
        raise ValueError(f'压缩包路径越界: {name}')
    return target


def safe_extract_zip(zip_bytes: bytes, manifest_name: str) -> Tuple[Path, Path]:
    """安全解压 ZIP 并返回临时目录和包含指定 manifest 的根目录。

    防护措施：原始大小、条目数、单文件/总解压字节限额（流式计数，不依赖 zip 头自报值），
    拒绝绝对路径、盘符、``..`` 越界、反斜杠绕过和符号链接；任何异常都会清理临时目录。
    """
    if not isinstance(zip_bytes, (bytes, bytearray)) or not zip_bytes:
        raise ValueError('压缩包内容为空或格式无效')
    if len(zip_bytes) > MAX_ARCHIVE_BYTES:
        raise ValueError(f'压缩包超过大小上限 ({MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB)')

    tmp = Path(tempfile.mkdtemp(prefix='caos_plugin_upload_'))
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ValueError(f'压缩包文件条目过多: {len(infos)} > {MAX_ENTRIES}')
            target_root = tmp.resolve()

            validated: list[tuple[zipfile.ZipInfo, Path]] = []
            for info in infos:
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise ValueError(f'压缩包包含不允许的符号链接: {info.filename}')
                target = _validated_target(target_root, info.filename)
                if info.file_size > MAX_MEMBER_BYTES:
                    raise ValueError(f'压缩包内单文件过大: {info.filename}')
                validated.append((info, target))

            total_written = 0
            for info, target in validated:
                if info.is_dir() or info.filename.endswith(('/', '\\')):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                member_written = 0
                with zf.open(info, 'r') as src, open(target, 'wb') as dst:
                    while True:
                        chunk = src.read(64 * 1024)
                        if not chunk:
                            break
                        member_written += len(chunk)
                        total_written += len(chunk)
                        if member_written > MAX_MEMBER_BYTES:
                            raise ValueError(f'压缩包内单文件解压后超限: {info.filename}')
                        if total_written > MAX_TOTAL_BYTES:
                            raise ValueError('压缩包解压后总大小超过上限（疑似解压炸弹）')
                        dst.write(chunk)

        matches = list(target_root.rglob(manifest_name))
        if not matches:
            raise ValueError(f'压缩包缺少 {manifest_name}')
        if len(matches) > 1:
            raise ValueError(f'压缩包内存在多个 {manifest_name}')
        return tmp, matches[0].parent
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
