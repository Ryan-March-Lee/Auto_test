"""Wiring consent requires a diagram successfully loaded by Qt Quick."""

import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from presentation.qt.connection_diagram_model import dialog_size
from presentation.qt.quick.host import QuickHost
from presentation.qt.quick.wiring_confirmation import WiringConfirmation
from presentation.qt.quick.wiring_render import render_wiring
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import click_quick_control, quick_control

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class WiringRenderTests(unittest.TestCase):
    """Renderer is host-free and gives the native/QML hosts the same image."""

    def test_render_module_imports_without_widgets_or_quick_host(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.quick.wiring_render; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')));"
                "print('presentation.qt.quick.host' in sys.modules);"
                "print('presentation.qt.quick.wiring_confirmation' in sys.modules);",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["[]", "False", "False"])

    def test_both_paths_render_the_a3_baseline_sizes(self):
        expected = {1: (1200, 270, 920, 286), 2: (1300, 277, 920, 280)}
        for path, (width, height, dialog_width, dialog_height) in expected.items():
            with self.subTest(path=path):
                figure, frame, reason = render_wiring(f"cable_loss_path{path}")
                self.assertIsNone(reason)
                self.assertIsNotNone(frame)
                self.assertFalse(frame.isNull())
                self.assertEqual((frame.width(), frame.height()), (width, height))
                self.assertEqual(
                    dialog_size(figure, round_to_nearest=True),
                    (dialog_width, dialog_height),
                )

    def test_unknown_diagram_type_reports_reason_without_frame(self):
        figure, frame, reason = render_wiring("不存在的图")
        self.assertIsNotNone(reason)
        self.assertIn("未知的连接图类型", reason)
        self.assertIsNone(frame)
        self.assertEqual(list(figure.axes), [])

    def test_plot_and_renderer_share_the_single_agg_image_implementation(self):
        from presentation.qt.quick import agg_frame, plot

        self.assertIs(plot.agg_image, agg_frame.agg_image)
        self.assertIs(render_wiring.__globals__["agg_image"], agg_frame.agg_image)


class WiringConfirmationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _open(self, path):
        dialog = WiringConfirmation(f"cable_loss_path{path}", None)
        self.addCleanup(destroy_widgets, dialog)
        dialog.open()
        self.app.processEvents()
        return dialog, dialog.findChild(QuickHost)

    def test_missing_image_never_accepts_even_if_python_entry_is_called(self):
        for target, module in (
            ("agg_image", "presentation.qt.quick.wiring_render"),
            ("FrameProvider.requestImage", "presentation.qt.quick.wiring_confirmation"),
        ):
            for path in (1, 2):
                with self.subTest(target=target, path=path), patch(
                    f"{module}.{target}", return_value=QImage()
                ):
                    dialog, host = self._open(path)
                    results = []
                    dialog.finished.connect(results.append)
                    self.assertFalse(quick_control(host, "acceptWiring").isEnabled())
                    self.assertTrue(quick_control(host, "wiringUnavailable").isVisible())
                    dialog._adapter.finish(True)
                    dialog.accept()
                    self.assertEqual(results, [])
                    click_quick_control(host, "rejectWiring")
                    self.assertEqual(results, [dialog.DialogCode.Rejected])

    def test_valid_image_allows_mouse_and_keyboard_confirmation(self):
        for path in (1, 2):
            with self.subTest(path=path):
                dialog, host = self._open(path)
                results = []
                dialog.finished.connect(results.append)
                button = quick_control(host, "acceptWiring")
                self.assertTrue(button.isEnabled())
                if path == 1:
                    click_quick_control(host, "acceptWiring")
                else:
                    host.setFocus()
                    button.forceActiveFocus()
                    QTest.keyClick(host, Qt.Key.Key_Return)
                self.assertEqual(results, [dialog.DialogCode.Accepted])

    def test_confirmation_window_keeps_the_mixed_host_baseline_size(self):
        """混合入口一直按宽高比四舍五入；路径 1 必须保持抽取前的 920×286。"""
        for path in (1, 2):
            with self.subTest(path=path):
                dialog, _host = self._open(path)
                figure, _frame, reason = render_wiring(f"cable_loss_path{path}")
                self.assertIsNone(reason)
                self.assertEqual(
                    (dialog.width(), dialog.height()),
                    dialog_size(figure, round_to_nearest=True),
                )
                if path == 1:
                    self.assertEqual(
                        dialog.height(),
                        286,
                        "线损路径 1 确认窗的高度必须与抽取前的混合入口一致",
                    )
                    self.assertEqual(
                        dialog_size(figure)[1],
                        285,
                        "截断策略比既有确认窗少 1 px：round_to_nearest 正是为此保留",
                    )
