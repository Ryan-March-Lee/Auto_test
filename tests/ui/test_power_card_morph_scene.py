"""电源卡片展开场景：``power_card_morph_scene`` 的导入闭包、公开名与确定性绘制。

排布 → 电源配置的卡片展开只在 ``power_card_morph_scene`` 里实现一次：Widgets 的
``PowerCardMorphOverlay`` 与 QML 的 ``PowerCardMorphPainted`` 共用同一份绘制入口，
覆盖层只做宿主适配。这里直接对场景模块设门禁：

- 场景模块可以在没有 ``QWidget``、没有覆盖层宿主、没有电源配置页的情况下导入；
- ``PowerCardMorphItem`` 与 ``paint_power_card_morph`` 只有这一份实现，宿主与 Quick
  拿到的是同一对象；
- 矩形插值、格位/画布淡出与终态卡面只由进度与条目算出，同一输入给出同一张图。
"""

import hashlib
import os
import subprocess
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _application():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _scene():
    from presentation.qt import power_card_morph_scene

    return power_card_morph_scene


def _digest(image: QImage) -> str:
    payload = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return hashlib.sha256(bytes(payload.constBits())).hexdigest()


def _card_pixmap(width: int = 440, height: int = 186) -> QPixmap:
    pixmap = QPixmap(width * 2, height * 2)
    pixmap.setDevicePixelRatio(2.0)
    pixmap.fill(QColor("#FFFFFF"))
    painter = QPainter(pixmap)
    try:
        painter.fillRect(QRectF(0.0, 0.0, width, 30.0), QColor("#315F86"))
    finally:
        painter.end()
    return pixmap


def _item(scene, supply_id: str, start: tuple[float, ...], target: tuple[float, ...]):
    return scene.PowerCardMorphItem(
        supply_id=supply_id,
        code=supply_id,
        start=QRectF(*start),
        target=QRectF(*target),
        pixmap=_card_pixmap(),
    )


def _items(scene):
    return [
        _item(scene, "DP8B1519", (20.0, 20.0, 170.0, 80.0), (40.0, 40.0, 440.0, 186.0)),
        _item(scene, "DP8B1520", (210.0, 20.0, 170.0, 80.0), (500.0, 40.0, 440.0, 186.0)),
    ]


class PowerCardMorphSceneImportTests(unittest.TestCase):
    """场景模块不得把 QWidget、覆盖层宿主或电源配置页拉进导入闭包。"""

    def test_scene_module_imports_without_widgets_host_or_page(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.power_card_morph_scene; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')));"
                "print('presentation.qt.power_card_morph' in sys.modules);"
                "print('presentation.qt.power_configuration_page' in sys.modules)",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines, ["[]", "False", "False"])


class PowerCardMorphSceneSurfaceTests(unittest.TestCase):
    """场景公开名、数据类与统一后的插值辅助只有一份实现。"""

    def test_scene_exports_only_the_public_drawing_surface(self):
        module = _scene()
        self.assertEqual(
            list(module.__all__), ["PowerCardMorphItem", "paint_power_card_morph"]
        )

    def test_item_is_a_frozen_data_carrying_record(self):
        module = _scene()
        item = _item(module, "DP8B1519", (0.0, 0.0, 10.0, 10.0), (0.0, 0.0, 20.0, 20.0))
        with self.assertRaises(Exception):
            item.code = "OTHER"
        self.assertEqual(item.supply_id, "DP8B1519")
        self.assertEqual(item.target.width(), 20.0)

    def test_rect_and_pixmap_helpers_are_the_rack_scene_ones(self):
        """D-019：场景不再自带一份 ``_lerp_rect``/``_draw_pixmap``。"""
        module = _scene()
        from presentation.qt import rack_paint

        self.assertIs(module._lerp_rect, rack_paint.lerp_rect)
        self.assertIs(module._draw_pixmap, rack_paint.draw_pixmap)
        self.assertIs(module._lerp_rect, rack_paint._lerp_rect)

    def test_the_widgets_overlay_and_quick_item_share_the_scene(self):
        module = _scene()
        from presentation.qt import power_card_morph

        self.assertIs(power_card_morph.PowerCardMorphItem, module.PowerCardMorphItem)
        self.assertIs(
            power_card_morph.paint_power_card_morph,
            module.paint_power_card_morph,
        )
        self.assertEqual(list(power_card_morph.__all__), ["PowerCardMorphOverlay"])

        from PySide6.QtWidgets import QWidget

        self.assertTrue(issubclass(power_card_morph.PowerCardMorphOverlay, QWidget))
        self.assertFalse(hasattr(module, "PowerCardMorphOverlay"))

        from presentation.qt.quick import card_paint_types

        self.assertIs(card_paint_types.PowerCardMorphItem, module.PowerCardMorphItem)
        self.assertIs(
            card_paint_types.paint_power_card_morph,
            module.paint_power_card_morph,
        )


class PowerCardMorphProgressTests(unittest.TestCase):
    """格位淡出、画布淡出与矩形插值只由进度算出。"""

    def test_tile_fades_out_over_the_first_sixty_percent(self):
        module = _scene()
        self.assertAlmostEqual(module._tile_opacity(0.0), 1.0)
        self.assertAlmostEqual(module._tile_opacity(0.3), 0.5)
        self.assertAlmostEqual(module._tile_opacity(0.6), 0.0)
        self.assertAlmostEqual(module._tile_opacity(1.0), 0.0)
        values = [module._tile_opacity(step / 10.0) for step in range(11)]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_backdrop_holds_then_fades_out_over_the_last_forty_percent(self):
        module = _scene()
        self.assertAlmostEqual(module._backdrop_opacity(0.0), 1.0)
        self.assertAlmostEqual(module._backdrop_opacity(0.6), 1.0)
        self.assertAlmostEqual(module._backdrop_opacity(0.8), 0.5)
        self.assertAlmostEqual(module._backdrop_opacity(1.0), 0.0)
        values = [module._backdrop_opacity(step / 10.0) for step in range(11)]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_rect_interpolation_hits_both_ends_and_the_middle(self):
        module = _scene()
        start = QRectF(10.0, 20.0, 30.0, 40.0)
        end = QRectF(100.0, 200.0, 150.0, 80.0)
        self.assertEqual(module._lerp_rect(start, end, 0.0), start)
        self.assertEqual(module._lerp_rect(start, end, 1.0), end)
        self.assertEqual(
            module._lerp_rect(start, end, 0.5).center(),
            (start.center() + end.center()) / 2.0,
        )


class PowerCardMorphPaintTests(unittest.TestCase):
    """绘制入口是纯输入 → 纯输出：同一输入给出同一张图，终态就是真实卡面。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def _paint(self, module, progress, *, items=None, width=600, height=300):
        image = QImage(
            width * 2, height * 2, QImage.Format.Format_ARGB32_Premultiplied
        )
        image.setDevicePixelRatio(2.0)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        try:
            module.paint_power_card_morph(
                painter,
                _items(module) if items is None else items,
                progress,
                QRectF(0.0, 0.0, width, height),
            )
        finally:
            painter.end()
        return image

    def test_painting_is_deterministic_and_reads_the_progress(self):
        module = _scene()
        first = _digest(self._paint(module, 0.45))
        second = _digest(self._paint(module, 0.45))
        self.assertEqual(first, second)
        self.assertNotEqual(first, _digest(self._paint(module, 0.95)))

    def test_empty_items_paint_nothing(self):
        module = _scene()
        image = QImage(40, 40, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor("#123456"))
        before = _digest(image)
        painter = QPainter(image)
        try:
            module.paint_power_card_morph(
                painter, [], 0.5, QRectF(0.0, 0.0, 40.0, 40.0)
            )
        finally:
            painter.end()
        self.assertEqual(_digest(image), before)

    def test_first_frame_covers_the_canvas_and_last_frame_is_the_card_wall(self):
        module = _scene()
        first = self._paint(module, 0.0)
        # 起点没有卡片覆盖的画面角落应是画布底色。
        from presentation.qt.theme import TOKENS

        self.assertEqual(QColor(first.pixel(1, 1)), QColor(TOKENS["canvas"]))

        expected = QImage(1200, 600, QImage.Format.Format_ARGB32_Premultiplied)
        expected.setDevicePixelRatio(2.0)
        expected.fill(Qt.transparent)
        painter = QPainter(expected)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setRenderHint(QPainter.TextAntialiasing, True)
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            for item in _items(module):
                module._draw_pixmap(painter, item.pixmap, item.target)
        finally:
            painter.end()
        last = self._paint(module, 1.0)
        self.assertEqual(_digest(last), _digest(expected))


if __name__ == "__main__":
    unittest.main()
