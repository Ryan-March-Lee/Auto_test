"""QML 电源卡片 ``Cal.`` 标记的像素回归：激活态必须真的填上通道强调色。

历史缺陷：``PowerSupplyCard.qml`` 的 ``mixColor()`` 按分量混合，但填充两端写成了
字符串字面量 ``"#FFFFFF"`` / ``"#000000"``。JS 里取不到 ``.r/.g/.b`` 分量，
``Qt.rgba(NaN, …)`` 得到透明黑——标记后填充与描边一起消失，只剩浅色辉光，
QML 的 ``Cal.`` 看起来比 Widgets 明显偏淡。这里渲染两张卡并按卡片几何取样，
锁住“激活态中心是强调色、不是白底/透明”这一条。
"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject, Property, Slot
from PySide6.QtGui import QImage
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication

from presentation.qt.power_card import POWER_CARD_WIDTH
from presentation.qt.power_card_paint import power_card_layout
from presentation.qt.quick.host import QuickHost
from presentation.qt.quick.theme import quick_theme
from tests.support.qt_cleanup import destroy_widgets


class _Form(QObject):
    """最小表单桩：卡片只读 ``state`` 并调用这几个槽。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = {"driver": True, "editable": True}

    @Property("QVariantMap", constant=True)
    def state(self):
        return self._state

    @Slot(str, str, str)
    def role(self, supply, channel, mode):
        pass

    @Slot(str, str, str, str)
    def edit(self, supply, channel, key, value):
        pass

    @Slot(str, str, str, bool)
    def toggle(self, supply, channel, kind, enabled):
        pass

    @Slot(str, str, int)
    def order(self, supply, channel, index):
        pass


def _channel(mode, marked):
    return {
        "mode": mode,
        "enabled": True,
        "calibration": marked,
        "order": 0,
        "orders": ["1"],
        "voltage": 12.0,
        "current": 1.5,
        "power_on_delay": 2.0,
        "voltageInvalid": False,
        "currentInvalid": False,
        "power_on_delayInvalid": False,
        "voltageProtection": True,
        "currentProtection": True,
    }


def _device(ch1_marked, ch2_marked):
    return {
        "label": "DP8B1519",
        "model": "DP832A",
        "slot": 1,
        "bound": True,
        "address": "",
        "channels": {
            "CH1": _channel("dut", ch1_marked),
            "CH2": _channel("dut", ch2_marked),
        },
    }


class QuickCalibrationFillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.theme = quick_theme()
        layout = power_card_layout()
        cls.cal_rects = {c.channel: c.calibration_toggle for c in layout.channels}

    def card(self, ch1_marked, ch2_marked):
        host = QuickHost()
        self.addCleanup(destroy_widgets, host)
        host.resize(POWER_CARD_WIDTH, 186)
        host.load_component("PowerSupplyCard.qml", {
            "theme": self.theme,
            "form": _Form(),
            "supply": "DP8B1519",
            "device": _device(ch1_marked, ch2_marked),
            "scaleFactor": 1.0,
            "motionEnabled": False,
        })
        for _ in range(10):
            self.app.processEvents()
        self.assertEqual(host.status(), QQuickWidget.Status.Ready, host.errors())
        return host.grab().toImage().convertToFormat(
            QImage.Format.Format_RGBA8888)

    def test_marked_channel_fills_with_its_accent_colour(self):
        image = self.card(True, False)
        # 「Cal.」字样压在中心，取样落在框内左侧空白处，避开文字与描边。
        self._assert_accent(self._fill_pixel(image, "CH1"))
        # 未标记的通道仍是白底灰边。
        idle = self._fill_pixel(image, "CH2")
        self.assertTrue(idle.red() > 240 and idle.blue() > 230, idle.name())

    def _fill_pixel(self, image, channel):
        rect = self.cal_rects[channel]
        x = round(rect.left() + rect.width() * 0.18)
        y = round(rect.top() + rect.height() * 0.5)
        return image.pixelColor(x, y)

    def _assert_accent(self, pixel):
        """左通道是 ``warning`` 琥珀：偏红、几乎没有蓝，且不透明。"""
        self.assertEqual(pixel.alpha(), 255, pixel.name())
        self.assertGreater(pixel.red(), 150, pixel.name())
        self.assertLess(pixel.blue(), 90, pixel.name())


if __name__ == "__main__":
    unittest.main()
