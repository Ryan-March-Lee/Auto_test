"""操作日志安全目录校验：慢盘缓存不能绕过链接/联接检查。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from infrastructure.persistence.operation_log import _ensure_safe_directory, append_event
from infrastructure.persistence.run_coordinator import run_lock_identity


class OperationLogDirectoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.identity = run_lock_identity(self.root, "run-operation-log")

    def test_verified_ancestors_are_not_resolved_for_every_event(self):
        operation_id = "a" * 32
        original_resolve = Path.resolve
        with patch.object(Path, "resolve", autospec=True, side_effect=original_resolve) as resolve:
            append_event(self.identity, operation_id, "terminal_accounting_intent", run_id=self.identity.run_id)
            first_calls = resolve.call_count
            append_event(self.identity, operation_id, "terminal_accounting_result", run_id=self.identity.run_id,
                         details={"state": "committed"})
        self.assertGreater(first_calls, 1)
        self.assertEqual(resolve.call_count, first_calls + 1, "只需复核目标目录，不重复解析全部祖先")

    def test_cached_ancestors_do_not_hide_a_replaced_leaf_symlink(self):
        directory = self.identity.control_directory / "operations" / ("b" * 32)
        _ensure_safe_directory(directory)
        with patch.object(Path, "is_symlink", autospec=True,
                          side_effect=lambda candidate: candidate == directory):
            with self.assertRaisesRegex(ValueError, "符号链接"):
                _ensure_safe_directory(directory)

    def test_cached_ancestors_do_not_hide_an_ancestor_redirect(self):
        operations = self.identity.control_directory / "operations"
        operation = operations / ("c" * 32)
        outside = self.root / "redirected"
        _ensure_safe_directory(operation)
        original_resolve = Path.resolve
        def redirected(candidate, *args, **kwargs):
            if candidate == operations or candidate.is_relative_to(operations):
                return outside / candidate.name
            return original_resolve(candidate, *args, **kwargs)

        with patch.object(Path, "resolve", autospec=True, side_effect=redirected):
            with self.assertRaisesRegex(ValueError, "符号链接|解析到其它位置"):
                _ensure_safe_directory(operation)


if __name__ == "__main__":
    unittest.main()
