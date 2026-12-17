"""欢迎页 QML 模式按钮绘制项与共享 ``welcome_paint`` 的尺寸和绘制核对。"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QRectF, QSize
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from presentation.qt import welcome_paint
from presentation.qt.quick import mode_button_item


def _flush(item) -> None:
    """``QQuickPaintedItem`` 不是控件：投递删除事件即可，不需要（也不能）``close``。"""
    item.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class ModeButtonParityTests(unittest.TestCase):
    """按钮尺寸与绘制全部来自 ``welcome_paint``，QML 绘制项只有这一套结果。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_painted_item_reports_the_shared_sizes(self):
        self.assertIs(mode_button_item.mode_button_size, welcome_paint.mode_button_size)
        self.assertIs(mode_button_item.paint_mode_button, welcome_paint.paint_mode_button)
        for text in ("无驱放测试", "有驱放测试"):
            for scale in (0.6, 0.8, 1.0):
                with self.subTest(text=text, scale=scale):
                    item = mode_button_item.ModeButtonPaintedItem()
                    self.addCleanup(_flush, item)
                    item.text = text
                    item.layoutScale = scale
                    self.assertEqual(
                        QSize(round(item.implicitWidth()), round(item.implicitHeight())),
                        welcome_paint.mode_button_size(text, scale),
                    )

    def test_shared_paint_function_draws_the_resting_capsule(self):
        image = QImage(400, 200, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        try:
            welcome_paint.paint_mode_button(
                painter, QRectF(0, 0, 190, 80), "无驱放测试",
                scale=1.0, sweep=0.0, foreground=0.0,
            )
        finally:
            painter.end()
        # 没有色块扫入时按钮是静止的白胶囊：胶囊中央应当有实色白底。
        centre = image.pixelColor(95, 40)
        self.assertGreater(centre.alpha(), 0)
        self.assertGreater(centre.red(), 200, f"胶囊底色应为白色，实际 {centre.name()}")

    def test_scan_progress_paints_the_accent_colour(self):
        image = QImage(400, 200, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        try:
            welcome_paint.paint_mode_button(
                painter, QRectF(0, 0, 190, 80), "无驱放测试",
                scale=1.0, sweep=1.0, foreground=1.0,
            )
        finally:
            painter.end()
        # 扫满时胶囊被强调色盖住：与欢迎按钮的强调色令牌同源。
        centre = image.pixelColor(95, 40)
        self.assertLess(centre.red(), 120, f"扫满后应为强调色，实际 {centre.name()}")
        self.assertGreater(centre.green(), 100, f"扫满后应为强调色，实际 {centre.name()}")


if __name__ == "__main__":
    unittest.main()
