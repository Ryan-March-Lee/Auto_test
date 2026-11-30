"""仪表配置页的版式核对：QML 与 Widgets 用同一组常量算出同一套坐标。

离屏平台的字体度量与真实平台不同（同一个 12pt 标签的行高、``QLineEdit`` 的 sizeHint
都会变），因此 Widgets 侧那些“由字体撑出来的”尺寸在离屏量不到真实平台的数。这里只
核对两类东西：

1. **与字体无关的几何**：版心收窄后的结果区 / 动作行 / 卡片的矩形，两个入口逐像素相等；
2. **同一条公式**：结果区自然高度、状态行高度都从 ``instrument_discovery_panel`` 的
   常量算出来，QML 侧同一组常量必须给出同一个数。

绝对坐标与逐像素外观由 ``tools/qml_widget_parity.py``（真实平台截图 + 量取）核对。
"""

from __future__ import annotations

import os
import unittest
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication

from tests.support.qt_cleanup import destroy_widgets

WINDOW = (1280, 820)

CONFIG = {"test_frequencies": [1.0], "instruments": {"power_supplies": {}}}


def _pump(app, times=40):
    for _ in range(times):
        app.processEvents()


def _page_rect(widget):
    """控件相对仪器设置页的矩形（与 QML 场景坐标同口径）。"""
    from PySide6.QtCore import QPoint

    page = widget
    while page.parentWidget() is not None:
        page = page.parentWidget()
    point = widget.mapTo(page, QPoint(0, 0))
    return [point.x(), point.y(), widget.width(), widget.height()]


def _scene_rect(item):
    point = item.mapToScene(QPointF(0.0, 0.0))
    return [round(point.x(), 1), round(point.y(), 1),
            round(item.width(), 1), round(item.height(), 1)]


class DiscoveryLayoutParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from presentation.qt.main_window import apply_light_theme, build_application

        cls.app = QApplication.instance() or build_application()
        # 同进程里先起来的 ``QApplication`` 未必装过生产样式表；量坐标前装上，
        # 至少保证基数字体与生产一致（``apply_theme`` 自带幂等标记）。
        apply_light_theme(cls.app)

    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def page(self, *, quick):
        from presentation.qt.configuration_session import ConfigurationSession
        from presentation.qt.instrument_setup_page import InstrumentSetupPage
        from presentation.qt.test_configuration_page import TestConfigurationPage

        config_page = TestConfigurationPage(dict(CONFIG))
        session = ConfigurationSession(config_page)
        setup = InstrumentSetupPage(session, scanner_factory=lambda mode: None)
        setup.resize(*WINDOW)
        setup.show()
        setup.enter()
        _pump(self.app)
        if quick:
            from presentation.qt.quick.configuration_form import mount_form
            from presentation.qt.quick.discovery import DiscoveryBinding

            host, _binding = mount_form(setup, "DeviceDiscovery.qml", DiscoveryBinding)
            setup.overlay_host.hide()
            setup.layout().addWidget(host, 1)
            _pump(self.app)
        self.addCleanup(destroy_widgets, setup)
        return setup

    def test_band_width_and_x_match_the_widgets(self):
        """版心（``PAGE_CONTENT_MAX_WIDTH`` 居中 + 左右内边距）与字体无关，必须相等。"""
        widgets = self.page(quick=False)
        qml = self.page(quick=True)
        host = qml.layout().itemAt(1).widget()
        from tests.support.quick_controls import quick_control

        panel = widgets.discovery_panel
        for name, widget_rect, item in (
            ("结果区", _page_rect(panel.results_box),
             quick_control(host, "discoveryResultsBox")),
            ("动作行", _page_rect(panel.actions_row),
             quick_control(host, "discoveryActionsRow")),
        ):
            with self.subTest(name=name):
                actual = _scene_rect(item)
                self.assertAlmostEqual(widget_rect[0], actual[0], delta=0, msg=f"{name} 左边")
                self.assertAlmostEqual(widget_rect[2], actual[2], delta=0, msg=f"{name} 宽度")

        # “查找设备”卡片：尺寸来自 ``device_cards``，两边同源。
        card = _scene_rect(quick_control(host, "discoveryScan"))
        widget_card = _page_rect(panel.scan_btn)
        self.assertAlmostEqual(widget_card[2], card[2], delta=0, msg="查找卡片宽度")
        self.assertAlmostEqual(widget_card[3], card[3], delta=0, msg="查找卡片高度")

    def test_results_box_height_uses_the_same_constants(self):
        """结果区自然高度 = 内边距 + 两行卡片 + 行距 + 状态行 + 动作行，两边同一条公式。"""
        from presentation.qt.quick.theme import quick_theme

        widgets = self.page(quick=False)
        panel = widgets.discovery_panel
        theme = quick_theme()
        inner_margin, inner_spacing, card_gap, action_height = 12, 8, 10, 46
        self.assertEqual(
            panel._results_box_height(),
            2 * inner_margin + 2 * theme["cardHeight"] + card_gap
            + 2 * inner_spacing + panel._status_line_height() + action_height,
            "结果区自然高度的组成必须与 QML 的 resultsNaturalHeight 一致",
        )
        self.assertEqual(
            panel._results_box_height(rows=1),
            panel._results_box_height() - theme["cardHeight"] - card_gap,
            "少一行卡片只少一张牌与一道行距",
        )


if __name__ == "__main__":
    unittest.main()
