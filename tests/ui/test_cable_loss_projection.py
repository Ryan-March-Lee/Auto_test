"""Shared cable-loss result state: merge, source, browsing and refresh flags."""

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from presentation.qt.cable_loss_projection import CableLossResults

ROOT = Path(__file__).resolve().parents[2]

_PROJECTION_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.cable_loss_projection  # noqa: F401

    forbidden = [
        name for name in ("PySide6.QtWidgets",) if name in sys.modules
    ]
    print(";".join(forbidden))
    """
)


class CableLossResultsTests(unittest.TestCase):
    """共享线损结果状态的直接用例：合并、来源、浏览与刷新标记。"""

    def test_same_frequency_merges_without_double_counting(self):
        results = CableLossResults()

        self.assertTrue(results.store({"frequency": "2.4", "cable_losses": {"cable1": 1.0}}))
        self.assertTrue(results.store({"frequency": 2.4, "cable_losses": {"cable2": 2.0}}))

        self.assertEqual(results.point_count, 1)
        self.assertEqual(results.series()["cable1"], ([2.4], [1.0]))
        self.assertEqual(results.series()["cable2"], ([2.4], [2.0]))
        self.assertEqual(results.latest, 2.4)

    def test_invalid_payload_is_not_stored(self):
        results = CableLossResults()

        self.assertFalse(results.store({"frequency": "not-a-frequency", "cable_losses": {"cable1": 1.0}}))
        self.assertFalse(results.store({"frequency": 2.4, "cable_losses": {"cable1": "bad"}}))
        self.assertEqual(results.point_count, 0)

    def test_summary_covers_every_measured_frequency(self):
        results = CableLossResults()
        for frequency, loss in ((2.4, 1.0), (2.5, 1.2), (3.5, 1.1)):
            results.store({"frequency": frequency, "cable_losses": {"cable1": loss}})

        self.assertIn("3 频点", results.summary())
        self.assertIn("线缆1 峰值 1.200 dB @ 2.5 GHz", results.summary())

    def test_source_is_part_of_the_shared_result_state(self):
        results = CableLossResults()

        self.assertEqual(results.source_text, "")
        results.set_source(" 20261111T010203Z_a1b2c3d4.json ")

        self.assertEqual(results.source_text, "来源文件：20261111T010203Z_a1b2c3d4.json")
        results.clear()
        self.assertEqual(results.source_text, "")

    def test_merge_adds_formal_rows_only_when_the_payload_is_displayable(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})

        self.assertFalse(results.merge(None))
        self.assertEqual(results.point_count, 1)

        self.assertTrue(results.merge((
            {"frequency": 2.4, "cable_losses": {"cable2": 2.0}},
            {"frequency": 3.5, "cable_losses": {"cable1": 3.0}},
        )))
        self.assertEqual(results.point_count, 2)
        self.assertEqual(results.series()["cable2"], ([2.4], [2.0]))
        self.assertEqual(results.series()["cable1"], ([2.4, 3.5], [1.0, 3.0]))
        self.assertEqual(results.latest, 2.4)

    def test_merge_from_an_idle_state_follows_the_highest_frequency(self):
        results = CableLossResults()

        self.assertTrue(results.merge((
            {"frequency": 2.4, "cable_losses": {"cable1": 1.0}},
            {"frequency": 3.5, "cable_losses": {"cable1": 2.0}},
        )))

        self.assertEqual(results.latest, 3.5)
        self.assertEqual(results.snapshot().current_frequency, 3.5)
        self.assertFalse(results.snapshot().browsing)

    def test_load_replaces_the_display_and_records_the_source(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})

        self.assertTrue(results.load(
            ({"frequency": 3.5, "cable_losses": {"cable1": 2.0}},),
            filename="loaded.json",
        ))

        self.assertEqual(results.point_count, 1)
        self.assertEqual(results.series()["cable1"], ([3.5], [2.0]))
        self.assertEqual(results.latest, 3.5)
        self.assertEqual(results.source_text, "来源文件：loaded.json")

    def test_undisplayable_load_preserves_the_previous_display(self):
        results = CableLossResults()
        results.store({"frequency": 3.5, "cable_losses": {"cable1": 2.0}})
        results.set_source("valid.json")

        self.assertFalse(results.load(None, filename="invalid.json"))

        self.assertEqual(results.point_count, 1)
        self.assertEqual(results.series()["cable1"], ([3.5], [2.0]))
        self.assertEqual(results.source_text, "来源文件：valid.json")

    def test_clear_resets_points_source_and_browsing(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})
        results.store({"frequency": 3.5, "cable_losses": {"cable1": 2.0}})
        self.assertTrue(results.select(2.4))
        self.assertEqual(results.selected, 2.4)
        results.set_source("loaded.json")

        results.clear()

        self.assertEqual(results.point_count, 0)
        self.assertIsNone(results.latest)
        self.assertIsNone(results.selected)
        self.assertEqual(results.source_text, "")

    def test_selecting_the_latest_frequency_returns_to_follow(self):
        results = CableLossResults()
        for frequency in (2.4, 2.5, 3.5):
            results.store({"frequency": frequency, "cable_losses": {"cable1": 1.0}})

        self.assertTrue(results.select(2.5))
        self.assertEqual(results.snapshot().current_frequency, 2.5)
        self.assertTrue(results.snapshot().browsing)

        self.assertEqual(results.selected, 2.5)
        self.assertFalse(results.select("missing"))
        self.assertEqual(results.select(3.5), True)
        self.assertIsNone(results.selected)
        self.assertEqual(results.snapshot().current_frequency, 3.5)
        self.assertFalse(results.snapshot().browsing)

    def test_flush_returns_one_snapshot_and_clears_the_pending_marker(self):
        results = CableLossResults()
        results.store({"frequency": 2.4, "cable_losses": {"cable1": 1.0}})
        self.assertTrue(results.pending)

        snapshot = results.flush()

        self.assertEqual(snapshot.frequencies, (2.4,))
        self.assertEqual(snapshot.series["cable1"], ([2.4], [1.0]))
        self.assertFalse(results.pending)

        results.follow_latest()
        self.assertTrue(results.pending)


class CableLossProjectionImportTests(unittest.TestCase):
    """共享线损结果投影是 Qt-free 模块：导入它不得连带加载 Qt Widgets。"""

    def test_projection_closure_does_not_reach_qt_widgets(self):
        completed = subprocess.run(
            [sys.executable, "-c", _PROJECTION_PROBE, str(ROOT)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            f"子进程导入失败：{completed.stderr.strip()}",
        )
        forbidden = completed.stdout.strip()
        self.assertEqual(
            forbidden,
            "",
            "cable_loss_projection 闭包仍到达 Qt Widgets: " + forbidden,
        )


if __name__ == "__main__":
    unittest.main()
