"""Directory-tree snapshot contract used by lifecycle assertions."""

import hashlib
import tempfile
import unittest
from pathlib import Path


def _tree_snapshot(root: Path) -> dict[str, tuple]:
    """把目录树收敛为可比较的内容指纹，用于“真实结果目录前后不变”的断言。"""
    if not root.exists():
        return {}
    entries: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            entries[relative] = ("dir",)
        elif path.is_file():
            entries[relative] = (
                "file",
                path.stat().st_size,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return entries


class TreeSnapshotContractTests(unittest.TestCase):
    """``_tree_snapshot`` 自身必须能发现同长度内容改写与目录增删。"""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)

    def test_the_snapshot_changes_when_same_size_content_is_rewritten(self):
        target = self.root / "result.json"
        target.write_text("aaaa", encoding="utf-8")
        before = _tree_snapshot(self.root)
        self.assertEqual(before["result.json"][1], 4)

        target.write_text("bbbb", encoding="utf-8")
        after = _tree_snapshot(self.root)

        self.assertEqual(after["result.json"][1], 4)
        self.assertNotEqual(after, before)

    def test_the_snapshot_records_files_and_directories(self):
        (self.root / "configurations").mkdir()
        (self.root / "configurations" / "a.json").write_text("{}", encoding="utf-8")
        snapshot = _tree_snapshot(self.root)

        self.assertEqual(snapshot["configurations"], ("dir",))
        self.assertEqual(snapshot["configurations/a.json"][0], "file")
        self.assertEqual(snapshot["configurations/a.json"][1], 2)

    def test_missing_and_empty_roots_produce_the_same_snapshot(self):
        self.assertEqual(_tree_snapshot(self.root / "missing"), {})
        self.assertEqual(_tree_snapshot(self.root), {})


if __name__ == "__main__":
    unittest.main()
