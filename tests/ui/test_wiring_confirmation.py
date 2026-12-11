"""Wiring consent requires a diagram successfully loaded by Qt Quick."""

import os
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from presentation.qt.connection_diagram_model import dialog_size
from presentation.qt.quick.host import QuickHost
from presentation.qt.quick.wiring_confirmation import WiringConfirmation, render_wiring
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import click_quick_control, quick_control

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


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
        for target in ("agg_image", "FrameProvider.requestImage"):
            for path in (1, 2):
                with self.subTest(target=target, path=path), patch(
                    f"presentation.qt.quick.wiring_confirmation.{target}", return_value=QImage()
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
