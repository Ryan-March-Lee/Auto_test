"""Shared cable-loss statistics model and its Qt-free import boundary."""

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from presentation.qt.cable_loss_stats import CableLossStats

ROOT = Path(__file__).resolve().parents[2]

_IMPORT_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.cable_loss_stats  # noqa: F401

    forbidden = [
        name
        for name in (
            "PySide6.QtWidgets",
            "presentation.qt.cable_loss_projection",
            "presentation.qt.readout_surface",
        )
        if name in sys.modules
    ]
    qt_binding = sorted(name for name in sys.modules if name.startswith("PySide6"))
    print(";".join(forbidden))
    print("|".join(qt_binding))
    """
)

_PROJECTION_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.cable_loss_projection as projection  # noqa: F401

    forbidden = [
        name
        for name in (
            "PySide6.QtWidgets",
            "presentation.qt.readout_surface",
        )
        if name in sys.modules
    ]
    print(";".join(forbidden))
    print(projection.CableLossStats.__module__)
    """
)


class CableLossStatsTests(unittest.TestCase):
    def test_empty_values_stay_empty(self):
        stats = CableLossStats.from_values([])

        self.assertIsNone(stats.maximum)
        self.assertIsNone(stats.minimum)
        self.assertIsNone(stats.average)

    def test_values_produce_maximum_minimum_and_mean(self):
        stats = CableLossStats.from_values([1.0, 1.2, 1.1])

        self.assertAlmostEqual(stats.maximum, 1.2)
        self.assertAlmostEqual(stats.minimum, 1.0)
        self.assertAlmostEqual(stats.average, 1.1)

    def test_single_value_is_its_own_min_max_and_average(self):
        stats = CableLossStats.from_values([1.234])

        self.assertAlmostEqual(stats.maximum, 1.234)
        self.assertAlmostEqual(stats.minimum, 1.234)
        self.assertAlmostEqual(stats.average, 1.234)

    def test_rejects_values_that_are_not_finite_numbers(self):
        with self.assertRaises(TypeError):
            CableLossStats.from_values(["1.0"])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            CableLossStats.from_values([True])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            CableLossStats.from_values([float("nan")])
        with self.assertRaises(ValueError):
            CableLossStats.from_values([float("inf")])

    def test_rejects_an_incomplete_or_misordered_triplet(self):
        with self.assertRaises(ValueError):
            CableLossStats(1.0, None, 0.5)
        with self.assertRaises(ValueError):
            CableLossStats(1.0, 0.2, 1.5)
        with self.assertRaises(TypeError):
            CableLossStats("1.0", 0.5, 0.7)  # type: ignore[arg-type]


class CableLossStatsImportTests(unittest.TestCase):
    """统计模型是 Qt-free 共享模块：导入它不得连带加载 Qt 或投影模块。"""

    def test_stats_import_does_not_load_qt_or_widgets_modules(self):
        completed = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE, str(ROOT)],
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
        forbidden, qt_binding = completed.stdout.splitlines()[:2]
        self.assertEqual(
            forbidden,
            "",
            "导入 cable_loss_stats 连带加载了禁止模块: " + forbidden,
        )
        self.assertEqual(
            qt_binding,
            "",
            "统计模型必须是纯 Python，不得导入任何 PySide6 模块: " + qt_binding,
        )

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
        forbidden, stats_module = completed.stdout.splitlines()[:2]
        self.assertEqual(
            forbidden,
            "",
            "cable_loss_projection 闭包仍到达 Qt Widgets: " + forbidden,
        )
        self.assertEqual(stats_module, "presentation.qt.cable_loss_stats")


if __name__ == "__main__":
    unittest.main()
