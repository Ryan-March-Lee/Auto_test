"""原子替换在 Windows 瞬时占用下的重试契约。

``write_json_atomic`` 用"临时文件 → 原子替换"落盘。Windows 上云盘同步、杀毒扫描或
仍被读的句柄会短暂锁住目标文件，``os.replace`` 于是报 ``WinError 5``（拒绝访问）。
这里锁定两条边界：瞬时占用重试后仍能成功；重试耗尽时原样抛出 ``PermissionError``，
不把真正的权限问题伪装成成功。
"""

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from infrastructure.filesystem.atomic_json import (
    REPLACE_ATTEMPTS,
    read_json,
    write_json_atomic,
)


class AtomicReplaceRetryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.target = self.directory / "document.json"
        delay = patch("infrastructure.filesystem.atomic_json.time.sleep")
        self.sleep = delay.start()
        self.addCleanup(delay.stop)

    def _error(self, winerror):
        error = PermissionError(errno.EACCES, "拒绝访问", str(self.target))
        if winerror is not None:
            error.winerror = winerror
        return error

    def test_transient_permission_error_is_retried(self):
        real_replace = os.replace
        calls = []

        def flaky_replace(source, destination):
            calls.append(1)
            if len(calls) < REPLACE_ATTEMPTS:
                raise self._error((5, 32, 33)[(len(calls) - 1) % 3])
            return real_replace(source, destination)

        with patch(
            "infrastructure.filesystem.atomic_json.os.replace",
            side_effect=flaky_replace,
        ):
            write_json_atomic(self.target, {"value": 1})

        self.assertEqual(read_json(self.target), {"value": 1})
        self.assertEqual(len(calls), REPLACE_ATTEMPTS)
        self.assertEqual(self.sleep.call_count, REPLACE_ATTEMPTS - 1)

    def test_permanent_permission_error_propagates(self):
        original = b'{"value": 0}\n'
        self.target.write_bytes(original)
        error = self._error(5)
        with patch(
            "infrastructure.filesystem.atomic_json.os.replace",
            side_effect=error,
        ) as replace:
            with self.assertRaises(PermissionError) as caught:
                write_json_atomic(self.target, {"value": 1})

        self.assertIs(caught.exception, error)
        self.assertEqual(replace.call_count, REPLACE_ATTEMPTS)
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(list(self.directory.glob("*.tmp")), [])

    def test_unrelated_errors_are_not_retried(self):
        for error in (self._error(None), self._error(19), OSError(errno.ENOSPC, "full")):
            with self.subTest(error=error), patch(
                "infrastructure.filesystem.atomic_json.os.replace", side_effect=error,
            ) as replace:
                with self.assertRaises(OSError) as caught:
                    write_json_atomic(self.target, {"value": 1})
                self.assertIs(caught.exception, error)
                replace.assert_called_once()
                self.assertFalse(self.target.exists())
                self.assertEqual(list(self.directory.glob("*.tmp")), [])
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
