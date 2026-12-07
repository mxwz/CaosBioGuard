"""单机单实例锁测试：第二个进程必须拿不到锁。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from runtime_lock import InstanceLock

CHILD = """
import sys, time
from pathlib import Path
from runtime_lock import InstanceLock
lock = InstanceLock(Path(sys.argv[1]))
print('held' if lock.acquire('edge') else 'busy', flush=True)
if lock._fh is not None:
    time.sleep(30)
"""


class RuntimeLockTests(unittest.TestCase):
    def test_second_process_is_rejected(self):
        fd, path = tempfile.mkstemp(suffix=".lock")
        os.close(fd)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        proc = subprocess.Popen(
            [sys.executable, "-c", CHILD, path],
            stdout=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "held")
            second = InstanceLock(Path(path))
            self.assertFalse(second.acquire("edge"))
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            try:
                os.remove(path)
            except PermissionError:
                pass

    def test_release_allows_reacquire(self):
        fd, path = tempfile.mkstemp(suffix=".lock")
        os.close(fd)
        try:
            first = InstanceLock(Path(path))
            self.assertTrue(first.acquire("edge"))
            first.release()
            second = InstanceLock(Path(path))
            self.assertTrue(second.acquire("edge"))
            second.release()
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
