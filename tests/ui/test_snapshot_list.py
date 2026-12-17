"""Snapshot list/name state adapters used by the independent QML dialog."""

import unittest
from pathlib import Path

from application.ports.configuration_snapshots import ConfigurationSnapshot
from PySide6.QtCore import QObject

from presentation.qt.quick.snapshot_adapters import SnapshotList, SnapshotName


def _snapshot(name: str, saved_at: str) -> ConfigurationSnapshot:
    directory = Path("configurations") / name
    return ConfigurationSnapshot(
        display_name=name,
        directory=directory,
        configuration_path=directory / f"{name}.json",
        metadata_path=directory / "metadata.json",
        saved_at=saved_at,
    )


def _template(name: str) -> ConfigurationSnapshot:
    path = Path("project") / "config.mock.json"
    return ConfigurationSnapshot(
        display_name=name,
        directory=path.parent,
        configuration_path=path,
        metadata_path=None,
        saved_at="",
        is_template=True,
    )


class _Repository:
    def __init__(self, snapshots=(), error=None):
        self.snapshots = tuple(snapshots)
        self.error = error

    def list(self):
        if self.error is not None:
            raise self.error
        return self.snapshots


class SnapshotListTests(unittest.TestCase):
    def _list(self, repository, *, log=None):
        self._parent = QObject()
        return SnapshotList(
            repository,
            log or (lambda _message: None),
            self._parent,
            choose=lambda _snapshot: None,
            cancel=lambda: None,
            active=lambda: True,
        )

    def test_lists_snapshots_with_name_and_saved_time_in_repository_order(self):
        binding = self._list(_Repository((
            _snapshot("粗扫", "2026-11-14T02:00:00Z"),
            _snapshot("细扫", "2026-11-14T01:00:00Z"),
        )))

        entries = binding.entries
        self.assertEqual([entry["name"] for entry in entries], ["粗扫", "细扫"])
        self.assertTrue(entries[0]["savedAt"].strip())
        self.assertEqual(binding.message, "")

    def test_choice_returns_the_selected_snapshot(self):
        first = _snapshot("粗扫", "2026-11-14T02:00:00Z")
        second = _snapshot("细扫", "2026-11-14T01:00:00Z")
        chosen = []
        self._parent = QObject()
        binding = SnapshotList(
            _Repository((first, second)),
            lambda _message: None,
            self._parent,
            choose=chosen.append,
            cancel=lambda: None,
            active=lambda: True,
        )

        binding.choose(binding.entries[1]["key"])

        self.assertEqual(chosen, [second])

    def test_inactive_or_unknown_choice_is_ignored(self):
        chosen = []
        self._parent = QObject()
        binding = SnapshotList(
            _Repository((_snapshot("粗扫", "2026-11-14T02:00:00Z"),)),
            lambda _message: None,
            self._parent,
            choose=chosen.append,
            cancel=lambda: None,
            active=lambda: False,
        )

        binding.choose(binding.entries[0]["key"])
        binding.choose("missing")

        self.assertEqual(chosen, [])

    def test_cancel_is_forwarded(self):
        cancelled = []
        self._parent = QObject()
        binding = SnapshotList(
            _Repository(()),
            lambda _message: None,
            self._parent,
            choose=lambda _snapshot: None,
            cancel=lambda: cancelled.append(True),
            active=lambda: True,
        )

        binding.cancel()

        self.assertEqual(cancelled, [True])

    def test_empty_repository_shows_the_empty_hint(self):
        binding = self._list(_Repository(()))

        self.assertEqual(binding.entries, [])
        self.assertIn("还没有已保存的配置", binding.message)

    def test_bundled_template_is_labeled_instead_of_showing_a_saved_time(self):
        binding = self._list(_Repository((_template("Mock"),)))

        self.assertEqual(binding.entries[0]["savedAt"], "项目内置模板")

    def test_read_failure_is_shown_as_an_empty_state(self):
        messages = []
        binding = self._list(
            _Repository(error=OSError("目录不可读")), log=messages.append
        )

        self.assertEqual(binding.entries, [])
        self.assertIn("读取已保存配置失败", binding.message)
        self.assertTrue(any("目录不可读" in message for message in messages))


class SnapshotNameTests(unittest.TestCase):
    def test_submit_and_cancel_only_act_while_active(self):
        submitted, cancelled = [], []
        active = [False]
        self._parent = QObject()
        binding = SnapshotName(
            self._parent,
            submit=submitted.append,
            cancel=lambda: cancelled.append(True),
            active=lambda: active[0],
        )

        binding.submit("名称")
        binding.cancel()
        self.assertEqual((submitted, cancelled), ([], [True]))

        cancelled.clear()
        active[0] = True
        binding.submit("名称")
        binding.cancel()
        self.assertEqual((submitted, cancelled), (["名称"], [True]))


if __name__ == "__main__":
    unittest.main()
