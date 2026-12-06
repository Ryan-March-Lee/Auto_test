"""PG-01 E-2：文件内容 flush 与进程崩溃证据，不将其冒充断电证据。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from infrastructure.filesystem import atomic_json


class AtomicDurabilityContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.target = self.directory / "document.json"

    def test_file_flush_fsync_happen_before_replace(self):
        events = []
        real_replace = atomic_json._replace_with_retry

        def replace(source, destination):
            # 替换发生前，完整新内容必须已经写进同目录临时文件。
            events.append("replace")
            self.assertEqual(json.loads(Path(source).read_text(encoding="utf-8")), {"value": 1})
            return real_replace(source, destination)

        def fsync(descriptor):
            events.append("fsync")

        with mock.patch.object(atomic_json, "_replace_with_retry", side_effect=replace), mock.patch.object(
            atomic_json.os, "fsync", side_effect=fsync
        ):
            atomic_json.write_json_atomic(self.target, {"value": 1})

        self.assertEqual(events, ["fsync", "replace"])
        self.assertEqual(atomic_json.read_json(self.target), {"value": 1})

    def test_only_file_is_fsynced_not_parent_directory(self):
        with mock.patch.object(atomic_json.os, "fsync", wraps=os.fsync) as fsync:
            atomic_json.write_json_atomic(self.target, {"value": 1})
        self.assertEqual(fsync.call_count, 1)

    def test_crash_after_successful_replace_leaves_complete_new_document(self):
        child_code = (
            "import os, sys\n"
            "from infrastructure.filesystem.atomic_json import write_json_atomic\n"
            "write_json_atomic(sys.argv[1], {'value': 2})\n"
            "os._exit(7)\n"
        )
        process = subprocess.run(
            [sys.executable, "-c", child_code, str(self.target)],
            cwd=str(Path(__file__).resolve().parents[1]),
            check=False,
        )
        self.assertEqual(process.returncode, 7)
        self.assertEqual(atomic_json.read_json(self.target), {"value": 2})
        self.assertEqual(list(self.directory.glob("*.tmp")), [])

    def test_power_loss_is_not_claimed_by_this_test_suite(self):
        #  capability report is the authority: no test may turn these observations into a
        # power-loss durability promise.
        self.assertIn("不 fsync 父目录", atomic_json.__doc__)


if __name__ == "__main__":
    unittest.main()
