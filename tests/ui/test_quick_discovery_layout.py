"""仪表配置页的版式核对：QML 版心坐标与面板结果区公式使用同一组主题常量。

离屏平台的字体度量与真实平台不同（同一个 12pt 标签的行高、``QLineEdit`` 的 sizeHint
都会变），因此这里只核对与字体无关的几何和同一条公式；纯 Widgets 旧页面的逐像素
外观基准已随 H8a 退役，Widgets 面板本身在 H8b 前仍保留独立行为测试。
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication

from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import quick_control

WINDOW = (1280, 820)

CONFIG = {"test_frequencies": [1.0], "instruments": {"power_supplies": {}}}


def _pump(app, times=40):
    for _ in range(times):
        app.processEvents()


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

    def host(self):
        from presentation.qt.configuration_session import ConfigurationSession
        from presentation.qt.discovery_host import DiscoveryHost
        from presentation.qt.quick.host import QuickHost
        from presentation.qt.test_configuration_page import TestConfigurationPage

        config_page = TestConfigurationPage(dict(CONFIG))
        session = ConfigurationSession(config_page)
        host = DiscoveryHost(session, scanner_factory=lambda mode: None)
        host.resize(*WINDOW)
        host.show()
        host.enter()
        _pump(self.app)
        self.addCleanup(destroy_widgets, host)
        quick_host = host.findChild(QuickHost)
        self.assertIsNotNone(quick_host)
        self.assertEqual(quick_host.status(), QuickHost.Status.Ready, quick_host.errors())
        return quick_host

    def test_band_width_and_x_match_the_shared_content_tokens(self):
        """版心（``PAGE_CONTENT_MAX_WIDTH`` 居中 + 左右内边距）必须落在 QML 坐标里。"""
        from presentation.qt.quick.theme import quick_theme
        from presentation.qt.theme import PAGE_CONTENT_MAX_WIDTH

        host = self.host()
        outer = min(WINDOW[0], PAGE_CONTENT_MAX_WIDTH)
        expected_x = (WINDOW[0] - outer) / 2 + 16
        expected_width = outer - 32
        results = _scene_rect(quick_control(host, "discoveryResultsBox"))
        self.assertAlmostEqual(results[0], expected_x, delta=1, msg="结果区左边")
        self.assertAlmostEqual(results[2], expected_width, delta=1, msg="结果区宽度")
        # 动作行在结果区内左右各收 12px 内边距。
        actions = _scene_rect(quick_control(host, "discoveryActionsRow"))
        self.assertAlmostEqual(actions[0], expected_x + 12, delta=1, msg="动作行左边")
        self.assertAlmostEqual(actions[2], expected_width - 24, delta=1, msg="动作行宽度")

        # “查找设备”卡片：尺寸来自共享主题令牌。
        card = _scene_rect(quick_control(host, "discoveryScan"))
        theme = quick_theme()
        self.assertAlmostEqual(card[2], theme["cardWidth"], delta=0, msg="查找卡片宽度")
        self.assertAlmostEqual(card[3], theme["cardHeight"], delta=0, msg="查找卡片高度")

    def test_results_box_height_uses_the_same_constants(self):
        """结果区自然高度 = 内边距 + 两行卡片 + 行距 + 状态行 + 动作行，两边同一条公式。"""
        from presentation.qt.instrument_discovery_panel import InstrumentDiscoveryPanel
        from presentation.qt.quick.theme import quick_theme

        host = self.host()
        theme = quick_theme()
        inner_margin, inner_spacing, card_gap, action_height = 12, 8, 10, 46
        self.assertEqual(
            host.rootObject().property("resultsNaturalHeight"),
            2 * inner_margin + 2 * theme["cardHeight"] + card_gap
            + 2 * inner_spacing + 14 + action_height,
            "QML 结果区自然高度的组成必须与面板常量一致",
        )
        panel = InstrumentDiscoveryPanel(scanner_factory=lambda mode: None)
        self.addCleanup(destroy_widgets, panel)
        panel.resize(1200, 900)
        panel.show()
        _pump(self.app)
        self.assertEqual(
            panel._results_box_height(rows=1),
            panel._results_box_height() - theme["cardHeight"] - card_gap,
            "少一行卡片只少一张牌与一道行距",
        )


if __name__ == "__main__":
    unittest.main()
