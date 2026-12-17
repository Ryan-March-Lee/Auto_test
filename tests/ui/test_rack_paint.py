"""仪器排布场景共享绘制：``rack_paint`` 的导入闭包、公开名、几何与确定性。

排布页的格位、托盘卡片、矩形插值与电源卡变形只在 ``rack_paint`` 里实现一次：
QML 的 ``RackCardFlightPainted`` 等绘制项读同一份常量与绘制入口，因此这里直接对
场景模块设门禁：

- 场景模块可以在没有 ``QWidget``、没有 Widgets 宿主的情况下导入（子进程核对）；
- 跨模块消费者拿到的公开名与私有实现是同一对象，不是第二份实现；
- 设计画布的格位/链路几何只由常量算出，静置与变形绘制对同一输入给出同一张图。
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
    from presentation.qt import rack_paint

    return rack_paint


def _digest(image: QImage) -> str:
    payload = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return hashlib.sha256(bytes(payload.constBits())).hexdigest()


def _front(width: int = 190, height: int = 252) -> QPixmap:
    pixmap = QPixmap(width, height)
    pixmap.fill(QColor("#FFFFFF"))
    return pixmap


def _entry(scene, code: str = "DP8B1519", row: QRectF | None = None):
    return scene.RackCardEntry(
        "power_supply",
        code,
        _front(),
        QRectF(120.0, 120.0, 190.0, 252.0).toRect(),
        code_row=row,
    )


class RackPaintImportTests(unittest.TestCase):
    """场景模块不得把 QWidget 或 Widgets 宿主拉进导入闭包。"""

    def test_scene_module_imports_without_qtwidgets(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.rack_paint; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')))",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]", "场景模块不得导入 QWidget")

    def test_scene_module_does_not_import_the_widgets_host(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.rack_paint; "
                "print('presentation.qt.rack_overview_host' in sys.modules)",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False", "场景模块不得反向导入宿主")


class RackPaintSurfaceTests(unittest.TestCase):
    """跨模块消费者只依赖公开名；公开名与私有实现必须是同一对象。"""

    def test_public_names_are_the_private_implementation(self):
        module = _scene()
        for public, private in (
            ("lerp_rect", "_lerp_rect"),
            ("draw_pixmap", "_draw_pixmap"),
        ):
            with self.subTest(name=public):
                self.assertIs(
                    getattr(module, public),
                    getattr(module, private),
                    f"{public} 必须是 {private} 的同一对象",
                )

    def test_public_names_are_exported(self):
        module = _scene()
        for name in (
            "RackCardEntry",
            "paint_rack_tile",
            "paint_rack_slot",
            "paint_rack_tray_target",
            "paint_power_morph",
            "lerp_rect",
            "draw_pixmap",
        ):
            with self.subTest(name=name):
                self.assertIn(name, module.__all__)

    def test_entry_is_a_frozen_data_carrying_record(self):
        module = _scene()
        entry = _entry(module)
        with self.assertRaises(Exception):
            entry.code = "OTHER"
        self.assertEqual(entry.code_row, None)

    def test_quick_painted_item_reads_the_scene_not_the_host(self):
        module = _scene()
        from presentation.qt.quick import card_paint_types

        self.assertIs(card_paint_types.RackCardEntry, module.RackCardEntry)
        self.assertIs(card_paint_types.paint_power_morph, module.paint_power_morph)
        self.assertIs(card_paint_types.paint_rack_tile, module.paint_rack_tile)
        for name in ("RackOverviewHost", "rack_overview_host"):
            with self.subTest(name=name):
                self.assertNotIn(
                    name,
                    vars(card_paint_types),
                    "QML 绘制项不得导入或暴露排布宿主符号",
                )


class RackPaintGeometryTests(unittest.TestCase):
    """格位与测试链路只由设计坐标常量算出。"""

    def test_slot_grid_is_centered_and_uses_the_chain_width(self):
        module = _scene()
        grid_width = (
            module._SLOT_COLUMNS * module._TILE_WIDTH
            + (module._SLOT_COLUMNS - 1) * module._SLOT_H_GAP
        )
        self.assertAlmostEqual(module._GRID_WIDTH, grid_width)
        self.assertAlmostEqual(
            module._GRID_LEFT, (module._DESIGN_WIDTH - grid_width) / 2.0
        )
        self.assertEqual(module._SLOT_COUNT, module._SLOT_COLUMNS * module._SLOT_ROWS)
        self.assertEqual(module._SLOT_HEIGHT, module._TILE_HEIGHT)

    def test_slot_rows_are_one_tile_apart_and_below_the_tray(self):
        module = _scene()
        self.assertAlmostEqual(
            module._GRID_TOP, module._TRAY_TOP + module._TILE_HEIGHT + 26.0
        )
        self.assertGreater(module._ARROW_TOP, module._GRID_TOP)
        self.assertAlmostEqual(
            module._ARROW_TOP,
            module._GRID_TOP
            + module._SLOT_ROWS * module._SLOT_HEIGHT
            + (module._SLOT_ROWS - 1) * module._SLOT_V_GAP
            + 16.0,
        )

    def test_chain_is_symmetric_around_the_canvas(self):
        module = _scene()
        self.assertAlmostEqual(module._CENTER_X, module._DESIGN_WIDTH / 2.0)
        self.assertAlmostEqual(
            module._CHAIN_LEFT, module._DESIGN_WIDTH - module._CHAIN_RIGHT
        )
        self.assertAlmostEqual(
            module._CHAIN_LEFT, module._CARD_MARGIN + module.CARD_WIDTH
        )
        self.assertAlmostEqual(
            module._DUT_RECT.left() - module._DRIVER_RECT.right(), module._AMP_GAP
        )
        self.assertAlmostEqual(module._DRIVER_RECT.width(), module._AMP_WIDTH)

    def test_solo_dut_sits_on_the_centre_line(self):
        module = _scene()
        self.assertAlmostEqual(module._SOLO_DUT_RECT.center().x(), module._CENTER_X)
        self.assertAlmostEqual(module._SOLO_DUT_RECT.width(), module._AMP_WIDTH)
        self.assertAlmostEqual(
            module._SOLO_DUT_RECT.center().y(), module._CHAIN_Y
        )


class RackMorphInterpolationTests(unittest.TestCase):
    """矩形与设备码的插值：端点与旧实现逐项同值，方向只交换两端。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def test_lerp_rect_hits_both_ends(self):
        module = _scene()
        start = QRectF(10.0, 20.0, 30.0, 40.0)
        end = QRectF(100.0, 200.0, 150.0, 80.0)
        self.assertEqual(module.lerp_rect(start, end, 0.0), start)
        self.assertEqual(module.lerp_rect(start, end, 1.0), end)
        middle = module.lerp_rect(start, end, 0.5)
        self.assertEqual(middle.center(), (start.center() + end.center()) / 2)

    def test_morph_code_font_moves_between_card_and_tile_sizes(self):
        from presentation.qt.theme import card_code_font

        module = _scene()
        tile_font = card_code_font()
        card_font = card_code_font()
        scale = 0.5
        at_start = module._morph_code_font(tile_font, card_font, scale, 0.0)
        at_end = module._morph_code_font(tile_font, card_font, scale, 1.0)
        self.assertAlmostEqual(at_start.pointSizeF(), card_font.pointSizeF() / scale)
        self.assertAlmostEqual(at_end.pointSizeF(), tile_font.pointSizeF())
        half = module._morph_code_font(tile_font, card_font, scale, 0.5).pointSizeF()
        self.assertAlmostEqual(
            half, (at_start.pointSizeF() + at_end.pointSizeF()) / 2.0
        )
        reverse_start = module._morph_code_font(
            tile_font, card_font, scale, 0.0, reverse=True
        )
        self.assertAlmostEqual(reverse_start.pointSizeF(), tile_font.pointSizeF())

    def test_morph_code_rect_ends_at_the_tile_text_inset(self):
        module = _scene()
        tile = QRectF(0.0, 0.0, module._TILE_WIDTH, module._TILE_HEIGHT)
        row = QRectF(20.0, 30.0, 150.0, 20.0)
        factor = module._TILE_WIDTH / 190.0
        at_end = module._morph_code_rect(tile, row, factor, 1.0)
        self.assertAlmostEqual(at_end.left(), module._TILE_TEXT_INSET)
        self.assertAlmostEqual(
            at_end.width(), tile.width() - 2.0 * module._TILE_TEXT_INSET
        )

    def test_morph_image_fade_only_touches_the_last_stretch(self):
        module = _scene()
        self.assertAlmostEqual(module._morph_image_fade(0.0), 1.0)
        self.assertAlmostEqual(module._morph_image_fade(0.8), 1.0)
        self.assertAlmostEqual(module._morph_image_fade(1.0), 0.0)
        middle = module._morph_image_fade(0.9)
        self.assertGreater(middle, 0.0)
        self.assertLess(middle, 1.0)


class RackPaintBrushTests(unittest.TestCase):
    """绘制入口是纯输入 → 纯输出：同一输入给出同一张图。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def _painted(self, painter, width=200, height=120):
        pixmap = QPixmap(width, height)
        pixmap.fill(Qt.transparent)
        painter_obj = QPainter(pixmap)
        painter_obj.setRenderHint(QPainter.Antialiasing, True)
        painter_obj.setRenderHint(QPainter.TextAntialiasing, True)
        painter_obj.translate(10, 10)
        painter(painter_obj)
        painter_obj.end()
        return pixmap

    def test_tile_slot_and_tray_are_deterministic(self):
        module = _scene()
        rect = QRectF(0.0, 0.0, module._TILE_WIDTH, module._TILE_HEIGHT)
        tile = lambda p: module.paint_rack_tile(p, rect, "DP8B1519", _tile_font())
        self.assertEqual(
            _digest(self._painted(tile).toImage()),
            _digest(self._painted(tile).toImage()),
        )
        slot = lambda p: module.paint_rack_slot(p, rect, highlighted=False)
        self.assertEqual(
            _digest(self._painted(slot).toImage()),
            _digest(self._painted(slot).toImage()),
        )
        highlighted = lambda p: module.paint_rack_slot(p, rect, highlighted=True)
        self.assertNotEqual(
            _digest(self._painted(slot).toImage()),
            _digest(self._painted(highlighted).toImage()),
        )
        tray = lambda p: module.paint_rack_tray_target(p, rect)
        self.assertEqual(
            _digest(self._painted(tray).toImage()),
            _digest(self._painted(tray).toImage()),
        )

    def test_power_morph_is_deterministic_and_reads_the_progress(self):
        module = _scene()
        entry = _entry(module, row=QRectF(20.0, 150.0, 150.0, 20.0))
        start = QRectF(0.0, 0.0, 190.0, 252.0)
        end = QRectF(180.0, 20.0, module._TILE_WIDTH, module._TILE_HEIGHT)

        def paint(progress, reverse=False):
            return lambda p: module.paint_power_morph(
                p, entry, start, end, progress, 1.0, _tile_font(), reverse=reverse
            )

        first = _digest(self._painted(paint(0.45), height=300).toImage())
        second = _digest(self._painted(paint(0.45), height=300).toImage())
        self.assertEqual(first, second)
        self.assertNotEqual(first, _digest(self._painted(paint(0.95), height=300).toImage()))
        self.assertNotEqual(
            first,
            _digest(self._painted(paint(0.45, reverse=True), height=300).toImage()),
        )


def _tile_font():
    from presentation.qt.theme import card_code_font

    return card_code_font()


if __name__ == "__main__":
    unittest.main()
