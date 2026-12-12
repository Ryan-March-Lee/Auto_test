"""欢迎页 QML 绘制项与 Widgets 控件的一致性与存活核对。"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QRectF, QSize
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from presentation.qt import welcome_page
from presentation.qt import welcome_paint
from presentation.qt.quick import mode_button_item


def _flush(item) -> None:
    """``QQuickPaintedItem`` 不是控件：投递删除事件即可，不需要（也不能）``close``。"""
    item.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class ModeButtonParityTests(unittest.TestCase):
    """按钮尺寸、绘制与动效都来自 ``welcome_paint``，两个入口因此同一份结果。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_size_matches_the_widgets_size_hint(self):
        for scale in (0.6, 0.64, 0.8, 1.0, 1.5):
            with self.subTest(scale=scale):
                button = welcome_page.ModeChoiceButton("无驱放测试")
                button.set_scale(scale)
                self.assertEqual(
                    welcome_paint.mode_button_size("无驱放测试", scale),
                    button.sizeHint(),
                    "QML 绘制项的尺寸必须与 Widgets 的 sizeHint 逐像素一致",
                )
                button.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_painted_item_reports_the_widgets_sizes(self):
        item = mode_button_item.ModeButtonPaintedItem()
        self.addCleanup(_flush, item)
        item.text = "有驱放测试"
        item.layoutScale = 0.8
        self.assertEqual(
            QSize(round(item.implicitWidth()), round(item.implicitHeight())),
            welcome_paint.mode_button_size("有驱放测试", 0.8),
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
        # 扫满时胶囊被强调色盖住：与 Widgets 的 ``_ACCENT`` 同一个令牌。
        centre = image.pixelColor(95, 40)
        self.assertLess(centre.red(), 120, f"扫满后应为强调色，实际 {centre.name()}")
        self.assertGreater(centre.green(), 100, f"扫满后应为强调色，实际 {centre.name()}")


if __name__ == "__main__":
    unittest.main()
