"""欢迎页共享绘制：``welcome_paint`` 的导入闭包、公开名与确定性绘制。

欢迎页尺寸令牌与模式按钮绘制只在 ``welcome_paint`` 里实现一次：Widgets 的
``ModeChoiceButton`` 与 QML 的 ``ModeButtonPaintedItem`` 共用同一份绘制函数。这里
直接对绘制模块设门禁：

- 绘制模块可以在没有 ``QWidget``、没有 ``welcome_page`` 宿主的情况下导入；
- ``paint_mode_button`` / ``mode_button_size`` 只有这一份实现，宿主导入的是同一对象；
- 同一输入给出同一张图，且绘制不污染调用方的画笔状态。
"""

import hashlib
import os
import subprocess
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF, Qt  # noqa: E402
from PySide6.QtGui import QFont, QImage, QPainter  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TEXT = "无驱放测试"


def _application():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _paint():
    from presentation.qt import welcome_paint

    return welcome_paint


def _digest(image: QImage) -> str:
    payload = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return hashlib.sha256(bytes(payload.constBits())).hexdigest()


def _render(module, sweep: float, foreground: float) -> QImage:
    size = module.mode_button_size(TEXT, 1.0)
    image = QImage(size.width(), size.height(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    try:
        module.paint_mode_button(
            painter,
            QRectF(0.0, 0.0, float(size.width()), float(size.height())),
            TEXT,
            scale=1.0,
            sweep=sweep,
            foreground=foreground,
        )
    finally:
        painter.end()
    return image


class WelcomePaintImportTests(unittest.TestCase):
    """绘制模块不得把 QWidget 或欢迎页宿主拉进导入闭包。"""

    def test_module_imports_without_widgets_or_welcome_page(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.welcome_paint; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')));"
                "print('presentation.qt.welcome_page' in sys.modules);",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["[]", "False"])


class WelcomePaintSurfaceTests(unittest.TestCase):
    """公开绘制入口与宿主导入的绑定是同一对象，不是第二份实现。"""

    def test_only_one_implementation_is_shared_with_the_widgets_host(self):
        module = _paint()
        from presentation.qt import welcome_page

        self.assertIs(welcome_page.paint_mode_button, module.paint_mode_button)
        self.assertIs(welcome_page.mode_button_size, module.mode_button_size)
        self.assertEqual(
            sys.modules["presentation.qt.welcome_page"].paint_mode_button.__module__,
            "presentation.qt.welcome_paint",
        )

    def test_public_surface_lists_the_shared_tokens_and_drawing_entry(self):
        module = _paint()
        expected = {
            "mode_button_size",
            "mode_button_text_width",
            "paint_mode_button",
            "MODE_BUTTON_POINT_SIZE",
            "TITLE_POINT_SIZE",
            "SUBTITLE_POINT_SIZE",
            "REFERENCE_SIZE",
            "SCALE_MIN",
            "SCALE_MAX",
        }
        self.assertEqual(
            [name for name in expected if name not in module.__all__], []
        )


class WelcomePaintGeometryTests(unittest.TestCase):
    """尺寸公式与 Widgets 的 ``sizeHint`` 逐像素一致，字宽随缩放增长。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def test_size_matches_the_widgets_size_hint(self):
        module = _paint()
        from presentation.qt.welcome_page import ModeChoiceButton
        from tests.support.qt_cleanup import destroy_widgets

        for scale in (0.6, 0.8, 1.0, 1.3, 1.5):
            with self.subTest(scale=scale):
                button = ModeChoiceButton(TEXT)
                self.addCleanup(destroy_widgets, button)
                button.set_scale(scale)
                self.assertEqual(
                    module.mode_button_size(TEXT, scale), button.sizeHint()
                )

    def test_text_width_grows_with_scale_and_ignores_floor(self):
        module = _paint()
        small = module.mode_button_text_width(TEXT, 0.6)
        large = module.mode_button_text_width(TEXT, 1.5)
        self.assertGreater(small, 0.0)
        self.assertGreater(large, small)
        self.assertEqual(
            module.mode_button_text_width(TEXT, 0.0),
            module.mode_button_text_width(TEXT, 0.1),
        )


class WelcomePaintRenderTests(unittest.TestCase):
    """同一输入的绘制结果确定；静止是白胶囊，扫满是强调色；画笔状态被还原。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def test_resting_capsule_is_white_and_sweep_is_accent(self):
        module = _paint()
        resting = _render(module, 0.0, 0.0)
        swept = _render(module, 1.0, 1.0)
        centre = (resting.width() // 2, resting.height() // 2)
        face = resting.pixelColor(*centre)
        self.assertGreater(face.alpha(), 0)
        self.assertGreater(face.red(), 200, f"胶囊底色应为白色，实际 {face.name()}")
        accent = swept.pixelColor(*centre)
        self.assertLess(accent.red(), 120, f"扫满后应为强调色，实际 {accent.name()}")
        self.assertGreater(accent.green(), 100, f"扫满后应为强调色，实际 {accent.name()}")

    def test_rendering_is_deterministic(self):
        module = _paint()
        self.assertEqual(
            _digest(_render(module, 0.5, 0.5)), _digest(_render(module, 0.5, 0.5))
        )

    def test_painting_restores_the_callers_painter_state(self):
        module = _paint()
        image = QImage(300, 150, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        font = QFont()
        font.setPointSizeF(9.5)
        painter.setFont(font)
        try:
            module.paint_mode_button(
                painter,
                QRectF(0.0, 0.0, 300.0, 150.0),
                TEXT,
                scale=1.0,
                sweep=0.5,
                foreground=0.5,
            )
            self.assertTrue(painter.isActive())
            self.assertEqual(painter.font().pointSizeF(), 9.5)
        finally:
            painter.end()

    def test_pill_face_keeps_its_translucent_alpha(self):
        module = _paint()
        self.assertEqual(module._PILL_FACE.alpha(), 236)
        self.assertEqual(module._PILL_FACE.name(), "#f9fafb")


if __name__ == "__main__":
    unittest.main()
