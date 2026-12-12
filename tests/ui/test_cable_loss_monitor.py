"""线损监控台：四等分结构、统计写入、占位态与主题选择器。"""

import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from presentation.qt.cable_loss_monitor import CableLossMonitor
from presentation.qt.cable_loss_stats import CableLossStats
from presentation.qt.theme import build_stylesheet

CABLE_LABELS = ("线缆1", "线缆2", "线缆3", "线缆4")

ROOT = Path(__file__).resolve().parents[2]

# 子进程探针：只导入统计模型，回传被连带加载的禁止模块名。
_IMPORT_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.cable_loss_stats  # noqa: F401

    forbidden = [
        name
        for name in (
            "PySide6.QtWidgets",
            "presentation.qt.cable_loss_monitor",
            "presentation.qt.cable_loss_projection",
            "presentation.qt.cable_loss_page",
        )
        if name in sys.modules
    ]
    qt_binding = sorted(name for name in sys.modules if name.startswith("PySide6"))
    print(";".join(forbidden))
    print("|".join(qt_binding))
    """
)

# 子进程探针：导入共享投影，确认闭包不再经监控控件到达 Qt Widgets。
_PROJECTION_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.cable_loss_projection as projection  # noqa: F401

    forbidden = [
        name
        for name in (
            "PySide6.QtWidgets",
            "presentation.qt.cable_loss_monitor",
            "presentation.qt.readout_surface",
        )
        if name in sys.modules
    ]
    print(";".join(forbidden))
    print(projection.CableLossStats.__module__)
    """
)


def _destroy(widget):
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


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


class CableLossMonitorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _track(self, widget):
        self.addCleanup(_destroy, widget)
        return widget

    def test_starts_with_four_equal_cells_and_placeholders(self):
        monitor = self._track(CableLossMonitor(CABLE_LABELS))

        self.assertEqual(monitor.cell_count(), 4)
        self.assertEqual(
            [monitor.cell(index).name_text() for index in range(4)],
            list(CABLE_LABELS),
        )
        self.assertEqual(
            [monitor.layout().stretch(index) for index in range(4)], [1, 1, 1, 1]
        )
        for index in range(4):
            for field in ("maximum", "minimum", "average"):
                self.assertEqual(monitor.value_text(index, field), "—")

    def test_set_stats_writes_each_cable_cell(self):
        monitor = self._track(CableLossMonitor(CABLE_LABELS))
        monitor.set_stats(
            (
                CableLossStats.from_values([1.0, 1.2]),
                CableLossStats.from_values([2.0]),
                CableLossStats(),
                CableLossStats(),
            )
        )

        self.assertEqual(monitor.value_text(0, "maximum"), "1.200")
        self.assertEqual(monitor.value_text(0, "minimum"), "1.000")
        self.assertEqual(monitor.value_text(0, "average"), "1.100")
        self.assertEqual(monitor.value_text(1, "maximum"), "2.000")
        self.assertEqual(monitor.value_text(2, "maximum"), "—")
        self.assertEqual(monitor.stats()[0].maximum, 1.2)

    def test_clear_returns_every_cell_to_the_placeholder(self):
        monitor = self._track(CableLossMonitor(CABLE_LABELS))
        monitor.set_stats(tuple(CableLossStats.from_values([1.0]) for _ in range(4)))

        monitor.clear()

        for index in range(4):
            self.assertEqual(monitor.value_text(index, "average"), "—")
        self.assertEqual(monitor.stats(), tuple(CableLossStats() for _ in range(4)))

    def test_accessibility_text_names_every_statistic(self):
        monitor = self._track(CableLossMonitor(CABLE_LABELS))
        monitor.set_stats((CableLossStats.from_values([1.0, 1.2]),) * 4)

        text = monitor.cell(0).accessibleName()

        self.assertIn("线缆1", text)
        self.assertIn("Max 1.200", text)
        self.assertIn("Min 1.000", text)
        self.assertIn("Avg 1.100", text)

    def test_invalid_payloads_are_rejected(self):
        monitor = self._track(CableLossMonitor(CABLE_LABELS))

        with self.assertRaises(TypeError):
            monitor.set_stats("0.44")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            monitor.set_stats(({"maximum": 1.0},))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            monitor.set_stats((CableLossStats(),))
        with self.assertRaises(TypeError):
            CableLossMonitor("线缆1")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            CableLossMonitor(())
        with self.assertRaises(ValueError):
            CableLossMonitor(("",))
        with self.assertRaises(ValueError):
            monitor.value_text(0, "median")

    def test_grab_renders_without_errors(self):
        monitor = self._track(CableLossMonitor(CABLE_LABELS))
        monitor.resize(760, 108)
        monitor.set_stats(
            (
                CableLossStats.from_values([1.180, 1.234, 1.207]),
                CableLossStats.from_values([1.190, 1.240, 1.210]),
                CableLossStats.from_values([0.943, 0.955, 0.949]),
                CableLossStats.from_values([0.938, 0.951, 0.945]),
            )
        )
        monitor.show()
        self.app.processEvents()

        image = monitor.grab().toImage()

        self.assertFalse(image.isNull())
        self.assertGreater(image.width(), 0)
        self.assertGreater(image.height(), 0)


class CableLossMonitorThemeTests(unittest.TestCase):
    def test_stylesheet_contains_monitor_selectors(self):
        stylesheet = build_stylesheet()

        for selector in (
            "QFrame#cableLossMonitor",
            "QFrame#cableLossMonitorCell",
            "QLabel#cableLossMonitorCable",
            "QLabel#cableLossMonitorUnit",
            "QFrame#cableLossMonitorHairline",
            "QLabel#cableLossMonitorMetricLabel",
            "QLabel#cableLossMonitorValue",
        ):
            with self.subTest(selector=selector):
                self.assertIn(selector, stylesheet)


class CableLossStatsImportTests(unittest.TestCase):
    """统计模型是 Qt-free 共享模块：导入它不得连带加载 Qt 或监控控件模块。"""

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

    def test_projection_closure_does_not_reach_monitor_or_qt_widgets(self):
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
            "cable_loss_projection 闭包仍到达宿主: " + forbidden,
        )
        self.assertEqual(stats_module, "presentation.qt.cable_loss_stats")


if __name__ == "__main__":
    unittest.main()
