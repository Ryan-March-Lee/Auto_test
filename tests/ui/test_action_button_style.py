"""动作按钮共用样式：``action_button_style`` 的导入闭包、公开名与颜色辅助。

胶囊几何、动效时长与颜色辅助只在 ``action_button_style`` 里定义一次：Widgets 的
``AnimatedActionButton`` / ``OutlineActionButton`` 与 QML 的 ``ActionPillPainted``
都从这里取同一组数值。这里直接对样式模块设门禁：

- 样式模块可以在没有 ``QWidget``、没有 ``action_button`` 宿主的情况下导入；
- 宿主导入的常量与辅助是同一对象，不是第二份实现；
- ``mix`` / ``with_alpha`` 的混合与透明度裁剪与搬移前一致。
"""

import os
import subprocess
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _application():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _style():
    from presentation.qt import action_button_style

    return action_button_style


class ActionButtonStyleImportTests(unittest.TestCase):
    """样式模块不得把 QWidget 或按钮宿主拉进导入闭包。"""

    def test_module_imports_without_widgets_or_action_button(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.action_button_style; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')));"
                "print('presentation.qt.action_button' in sys.modules);",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["[]", "False"])


class ActionButtonStyleSurfaceTests(unittest.TestCase):
    """公开常量与辅助只有一份实现，宿主导入的是同一对象。"""

    def test_host_imports_the_same_objects(self):
        style = _style()
        from presentation.qt import action_button

        for name in (
            "PILL_HEIGHT",
            "PILL_PADDING_X",
            "GLOW_MARGIN",
            "LIFT_OFFSET",
            "PRESS_SCALE",
            "RING_WIDTH_IDLE",
            "RING_WIDTH_ACTIVE",
            "OUTLINE_WIDTH",
            "FILL_DURATION",
            "LIFT_DURATION",
            "POINT_SIZE",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(action_button, name), getattr(style, name))
        self.assertIs(action_button.mix, style.mix)
        self.assertIs(action_button.with_alpha, style.with_alpha)
        self.assertIs(action_button.activation_curve, style.activation_curve)
        self.assertEqual(style.mix.__module__, "presentation.qt.action_button_style")
        self.assertEqual(
            style.with_alpha.__module__, "presentation.qt.action_button_style"
        )

    def test_quick_pill_imports_the_same_objects(self):
        style = _style()
        from presentation.qt.quick import action_pill_item

        self.assertIs(action_pill_item.POINT_SIZE, style.POINT_SIZE)
        self.assertIs(action_pill_item.PILL_HEIGHT, style.PILL_HEIGHT)
        self.assertIs(action_pill_item.mix, style.mix)
        self.assertIs(action_pill_item.with_alpha, style.with_alpha)

    def test_public_surface_has_no_private_tokens(self):
        style = _style()
        expected = {
            "PILL_HEIGHT",
            "PILL_PADDING_X",
            "GLOW_MARGIN",
            "LIFT_OFFSET",
            "PRESS_SCALE",
            "RING_WIDTH_IDLE",
            "RING_WIDTH_ACTIVE",
            "OUTLINE_WIDTH",
            "FILL_DURATION",
            "LIFT_DURATION",
            "POINT_SIZE",
            "activation_curve",
            "mix",
            "with_alpha",
        }
        self.assertEqual([name for name in expected if name not in style.__all__], [])
        self.assertEqual(
            [name for name in style.__all__ if name.startswith("_")], []
        )

    def test_theme_registers_the_shared_tokens(self):
        style = _style()
        from presentation.qt.quick.theme import quick_theme

        theme = quick_theme()
        self.assertEqual(theme["actionPillHeight"], style.PILL_HEIGHT)
        self.assertEqual(theme["actionPillPaddingX"], style.PILL_PADDING_X)
        self.assertEqual(theme["actionGlowMargin"], style.GLOW_MARGIN)
        self.assertEqual(theme["actionPointSize"], style.POINT_SIZE)
        self.assertEqual(theme["motionActionFillMs"], style.FILL_DURATION)
        self.assertEqual(theme["motionActionLiftMs"], style.LIFT_DURATION)


class ActionButtonStyleColorTests(unittest.TestCase):
    """颜色辅助的混合结果与透明度裁剪与搬移前一致。"""

    def test_mix_interpolates_channels_and_clamps(self):
        style = _style()
        start = QColor(10, 20, 30, 40)
        end = QColor(110, 220, 230, 240)
        self.assertEqual(
            style.mix(start, end, 0.0).getRgb(),
            QColor(10, 20, 30, 40).getRgb(),
        )
        self.assertEqual(
            style.mix(start, end, 1.0).getRgb(),
            QColor(110, 220, 230, 240).getRgb(),
        )
        self.assertEqual(
            style.mix(start, end, 0.5).getRgb(),
            QColor(60, 120, 130, 140).getRgb(),
        )
        self.assertEqual(
            style.mix(start, end, -1.0).getRgb(),
            style.mix(start, end, 0.0).getRgb(),
        )
        self.assertEqual(
            style.mix(start, end, 2.0).getRgb(),
            style.mix(start, end, 1.0).getRgb(),
        )

    def test_with_alpha_scales_and_clamps_without_mutating(self):
        style = _style()
        source = QColor(18, 52, 86, 200)
        faded = style.with_alpha(source, 0.22)
        self.assertEqual(source.getRgb(), QColor(18, 52, 86, 200).getRgb())
        self.assertEqual(faded.getRgb(), QColor(18, 52, 86, 56).getRgb())
        self.assertEqual(style.with_alpha(source, 2.0).alpha(), 255)
        self.assertEqual(style.with_alpha(source, -1.0).alpha(), 0)
        self.assertEqual(style.with_alpha(source, 1.0).alpha(), 255)

    def test_activation_curve_is_the_reference_ease_out(self):
        style = _style()
        curve = style.activation_curve()
        self.assertEqual(curve.type(), curve.Type.BezierSpline)
        self.assertEqual(curve.valueForProgress(0.0), 0.0)
        self.assertEqual(curve.valueForProgress(1.0), 1.0)
        self.assertGreater(curve.valueForProgress(0.25), 0.25)


class ActionButtonStyleGeometryTests(unittest.TestCase):
    """尺寸公式仍按共用常量计算，两个按钮与 QML 绘制项同高。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def test_size_hint_uses_the_shared_tokens(self):
        from PySide6.QtGui import QFontMetricsF

        style = _style()
        from presentation.qt.action_button import (
            AnimatedActionButton,
            OutlineActionButton,
        )
        from tests.support.qt_cleanup import destroy_widgets

        for factory, text in (
            (AnimatedActionButton, "下一步"),
            (OutlineActionButton, "全选"),
        ):
            with self.subTest(button=factory.__name__):
                button = factory(text)
                self.addCleanup(destroy_widgets, button)
                metrics = QFontMetricsF(button._font, button)
                expected = button.sizeHint()
                self.assertEqual(
                    expected.width(),
                    round(
                        metrics.horizontalAdvance(text)
                        + 2.0 * style.PILL_PADDING_X
                        + 2.0 * style.GLOW_MARGIN
                    ),
                )
                self.assertEqual(
                    expected.height(),
                    round(style.PILL_HEIGHT + 2.0 * style.GLOW_MARGIN),
                )
                self.assertEqual(button._font.pointSizeF(), style.POINT_SIZE)

    def test_quick_pill_uses_the_same_font_size(self):
        from tests.support.qt_cleanup import flush_deferred_deletes

        style = _style()
        from presentation.qt.quick.action_pill_item import ActionPillPainted

        item = ActionPillPainted()
        self.addCleanup(flush_deferred_deletes)
        self.addCleanup(item.deleteLater)
        self.assertEqual(item._font.pointSizeF(), style.POINT_SIZE)


if __name__ == "__main__":
    unittest.main()
