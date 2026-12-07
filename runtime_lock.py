"""单机单实例锁：防止同一台机器起两个边缘/两个启动器。

锁文件放在 ``dd/instance.lock``，进程存活期间一直持有；进程退出后由操作系统
释放。锁文件本身不删除，只用来记录最后一次持有者的 PID/角色，便于排查。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


class InstanceLock:
    def __init__(self, path: Path):
        self.path = Path(path)
        # Windows 下锁住第 0 字节后，另一个进程无法读取锁文件本身；
        # 因此把可读的持有者信息放到同目录的 instance.json。
        self.owner_path = self.path.with_suffix('.json')
        self._fh = None

    def _holder(self) -> str:
        for source in (self.owner_path, self.path):
            try:
                text = source.read_text(encoding="utf-8", errors="ignore")
                if source == self.path:
                    text = text.split("\n", 1)[1] if "\n" in text else text
                data = json.loads(text)
                return f"pid={data.get('pid')} services={data.get('services')} since={data.get('since')}"
            except Exception:
                continue
        return "另一个实例正在运行（锁文件无有效内容）"

    def acquire(self, services: str = "") -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if not fh.read(1):
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False

        self._fh = fh
        meta = {
            "pid": os.getpid(),
            "services": services,
            "since": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            self.owner_path.write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass
        try:
            # 锁字节固定在第 0 位；元数据从第 1 位开始，避免 truncate 影响锁范围。
            fh.seek(1)
            fh.truncate()
            fh.write(b"\n" + json.dumps(meta, ensure_ascii=False).encode("utf-8"))
            fh.flush()
        except Exception:
            pass
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            fh.close()
            try:
                self.owner_path.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass

    def describe(self) -> str:
        return self._holder()
