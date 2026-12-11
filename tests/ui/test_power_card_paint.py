"""B2 电源卡面绘制模块的契约：几何、渲染确定性与“无 QWidget 依赖”。

``power_card_paint`` 是 Widgets 卡片与 Quick 形变覆盖层共用的唯一卡面实现。这里锁住三
件事：

- 布局几何：整张卡 440×186、左右通道互为镜像、工作值 / 保护 / 顺序三行都在卡内；
- 渲染：``render_power_card`` 按固定 DPR 输出、两次调用逐像素一致，交互进度由参数
  传入而不是读控件状态；
- 依赖：绘制模块不导入 ``PySide6.QtWidgets``，也不回到控件模块 ``power_card``。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QImage, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from presentation.qt import power_card, power_card_paint  # noqa: E402
from presentation.qt.power_card_model import (  # noqa: E402
    CHANNEL_NAMES,
    POWER_CARD_HEIGHT,
    POWER_CARD_WIDTH,
    PowerChannelData,
    PowerSupplyCardData,
)

ROOT = Path(__file__).resolve().parents[2]
PAINT_SOURCE = ROOT / "presentation" / "qt" / "power_card_paint.py"


def _data(*, left_mode: str = "driver", left_marked: bool = False) -> PowerSupplyCardData:
    return PowerSupplyCardData(
        code="DP8B1519",
        model="DP832A",
        full_code="SN-1519",
        device_key="rigol technologies:dp8b1519",
        channels=(
            PowerChannelData(
                "CH1",
                enabled=left_mode != "off",
                voltage_set=12.0,
                current_set=1.5,
                voltage_protection_enabled=True,
                current_protection_enabled=True,
                efficiency_calibration_enabled=left_marked,
                mode=left_mode,
                power_order=1,
                power_order_count=2,
                power_delay_s=2.0,
            ),
            PowerChannelData(
                "CH2",
                enabled=True,
                voltage_set=5.0,
                current_set=0.8,
                current_protection_enabled=True,
                mode="dut",
                power_order=2,
                power_order_count=2,
                power_delay_s=3.5,
            ),
        ),
    )


def _digest(pixmap: QPixmap) -> str:
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    return hashlib.sha256(bytes(image.constBits())).hexdigest()


def _pixmap(ratio: float = 1.0, data=None, **state) -> QPixmap:
    data = _data(left_marked=True) if data is None else data
    pixmap = QPixmap(
        max(1, round(POWER_CARD_WIDTH * ratio)),
        max(1, round(POWER_CARD_HEIGHT * ratio)),
    )
    pixmap.fill(Qt.transparent)
    pixmap.setDevicePixelRatio(ratio)
    painter = QPainter(pixmap)
    try:
        power_card_paint._paint_power_card(painter, data, **state)
    finally:
        painter.end()
    return pixmap


def _application() -> QApplication:
    """离屏平台下复用已有 ``QApplication``；没有时创建一个。"""
    return QApplication.instance() or QApplication([])


class PowerCardPaintDependencyTests(unittest.TestCase):
    """绘制模块保持 QtWidgets-free：Widgets 与 Quick 才能共用同一份画法。"""

    def test_source_imports_no_qt_widgets_or_card_widget_module(self):
        tree = ast.parse(PAINT_SOURCE.read_text(encoding="utf-8"))
        offenders: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                offenders.extend(
                    alias.name
                    for alias in node.names
                    if "QtWidgets" in alias.name
                )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if "QtWidgets" in module:
                    offenders.append(module)
                if node.level == 1 and module == "power_card":
                    offenders.append("power_card")
        self.assertEqual(offenders, [])

    def test_importing_paint_module_does_not_load_qt_widgets(self):
        code = (
            "import json, sys;"
            "import presentation.qt.power_card_paint;"
            "print(json.dumps({"
            "'widgets': 'PySide6.QtWidgets' in sys.modules,"
            "'card': 'presentation.qt.power_card' in sys.modules}))"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertFalse(report["widgets"], "绘制模块不得拉起 QtWidgets")
        self.assertFalse(report["card"], "绘制模块不得导入控件模块")


class PowerCardLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _application()
        cls.layout = power_card_paint.power_card_layout()

    def test_card_and_channels_cover_the_fixed_logical_size(self):
        self.assertEqual(
            (self.layout.card.width(), self.layout.card.height()),
            (float(POWER_CARD_WIDTH), float(POWER_CARD_HEIGHT)),
        )
        self.assertEqual(
            tuple(channel.channel for channel in self.layout.channels),
            CHANNEL_NAMES,
        )
        for index, channel in enumerate(self.layout.channels):
            self.assertEqual(channel.panel.left(), index * POWER_CARD_WIDTH / 2.0)
            self.assertEqual(channel.panel.width(), POWER_CARD_WIDTH / 2.0)
            self.assertEqual(channel.panel.height(), float(POWER_CARD_HEIGHT))

    def test_panel_surface_is_inset_and_leaves_a_centre_gap(self):
        inset = power_card_paint._PANEL_INSET
        gap = power_card_paint._PANEL_GAP
        left, right = self.layout.channels
        self.assertAlmostEqual(left.panel_surface.left(), inset)
        self.assertAlmostEqual(left.panel_surface.top(), inset)
        self.assertAlmostEqual(
            right.panel_surface.left() - left.panel_surface.right(), gap
        )
        self.assertAlmostEqual(
            right.panel_surface.right(), POWER_CARD_WIDTH - inset
        )
        self.assertAlmostEqual(
            left.panel_surface.height(), POWER_CARD_HEIGHT - 2.0 * inset
        )

    def test_selector_and_calibration_are_mirrored(self):
        left, right = self.layout.channels
        self.assertAlmostEqual(left.mode_selector.top(), right.mode_selector.top())
        self.assertAlmostEqual(
            left.mode_selector.left(), power_card_paint._SELECTOR_INSET_X
        )
        self.assertAlmostEqual(
            POWER_CARD_WIDTH - right.mode_selector.right(),
            power_card_paint._SELECTOR_INSET_X,
        )
        self.assertAlmostEqual(
            left.calibration_toggle.left() - left.mode_selector.right(),
            power_card_paint._CALIBRATION_GAP,
        )
        self.assertAlmostEqual(
            right.mode_selector.left() - right.calibration_toggle.right(),
            power_card_paint._CALIBRATION_GAP,
        )
        self.assertAlmostEqual(
            left.calibration_toggle.center().y(),
            left.mode_selector.center().y(),
        )

    def test_value_protection_and_setting_rows_stay_inside_the_card(self):
        for channel in self.layout.channels:
            self.assertEqual(len(channel.value_boxes), 2)
            self.assertEqual(len(channel.protection_checks), 2)
            self.assertEqual(len(channel.power_controls), 2)
            rows = (
                channel.value_labels[0].top(),
                channel.protection_checks[0].top(),
                channel.power_controls[0].top(),
            )
            self.assertEqual(rows, tuple(sorted(rows)))
            for rect in (
                *channel.value_boxes,
                *channel.protection_indicators,
                *channel.power_controls,
            ):
                self.assertTrue(channel.panel.contains(rect), rect)
            self.assertAlmostEqual(
                channel.protection_checks[0].top(),
                channel.value_labels[0].top() + power_card_paint._ROW_HEIGHT,
            )

    def test_widget_module_keeps_its_size_instance(self):
        self.assertEqual(
            (power_card.POWER_CARD_SIZE.width(), power_card.POWER_CARD_SIZE.height()),
            (POWER_CARD_WIDTH, POWER_CARD_HEIGHT),
        )
        self.assertEqual(
            (
                power_card.POWER_CARD_SIZE.width(),
                power_card.POWER_CARD_SIZE.height(),
            ),
            (round(self.layout.card.width()), round(self.layout.card.height())),
        )


class PowerCardRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _application()

    def test_render_uses_logical_size_and_fixed_device_pixel_ratio(self):
        for ratio in (1.0, 1.5, 2.0):
            pixmap = power_card_paint.render_power_card(
                _data(), device_pixel_ratio=ratio
            )
            self.assertEqual(pixmap.devicePixelRatio(), ratio)
            self.assertEqual(
                (pixmap.width(), pixmap.height()),
                (round(POWER_CARD_WIDTH * ratio), round(POWER_CARD_HEIGHT * ratio)),
            )
            self.assertEqual(
                (pixmap.deviceIndependentSize().width(),
                 pixmap.deviceIndependentSize().height()),
                (float(POWER_CARD_WIDTH), float(POWER_CARD_HEIGHT)),
            )

    def test_invalid_device_pixel_ratio_falls_back_to_one(self):
        pixmap = power_card_paint.render_power_card(
            _data(), device_pixel_ratio=0.0
        )
        self.assertEqual(pixmap.devicePixelRatio(), 1.0)
        self.assertEqual((pixmap.width(), pixmap.height()), (POWER_CARD_WIDTH, POWER_CARD_HEIGHT))

    def test_render_is_deterministic(self):
        first = power_card_paint.render_power_card(_data(), device_pixel_ratio=2.0)
        second = power_card_paint.render_power_card(
            _data(), device_pixel_ratio=2.0
        )
        self.assertEqual(_digest(first), _digest(second))

    def test_render_rejects_non_data_arguments(self):
        with self.assertRaises(TypeError):
            power_card_paint.render_power_card(object())

    def test_card_corners_stay_transparent(self):
        pixmap = power_card_paint.render_power_card(_data())
        image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        for point in ((0, 0), (image.width() - 1, 0),
                      (0, image.height() - 1),
                      (image.width() - 1, image.height() - 1)):
            self.assertEqual(image.pixelColor(*point).alpha(), 0, point)

    def test_bitmap_path_is_the_same_painter_as_the_shared_face(self):
        rendered = power_card_paint.render_power_card(_data(), device_pixel_ratio=1.0)
        painted = _pixmap(1.0, data=_data())
        self.assertEqual(_digest(rendered), _digest(painted))

    def test_interaction_state_is_passed_in_instead_of_read_from_a_widget(self):
        terminal = _pixmap()
        reel = _pixmap(reel_positions={"CH1": 0.5, "CH2": 1.5})
        calibration = _pixmap(calibration_progress={"CH1": 0.5, "CH2": 0.5})
        hovered = _pixmap(hover_selector="CH1", pressed_selector="CH1")
        for variant in (reel, calibration, hovered):
            self.assertNotEqual(_digest(terminal), _digest(variant))

    def test_driver_availability_only_changes_the_reel_face(self):
        available = power_card_paint.render_power_card(_data())
        unavailable = power_card_paint.render_power_card(
            _data(), driver_available=False
        )
        self.assertNotEqual(_digest(available), _digest(unavailable))


if __name__ == "__main__":
    unittest.main()
