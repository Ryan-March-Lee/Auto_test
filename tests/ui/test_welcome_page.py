"""H7：欢迎页 Widgets 退役后迁移到 QML 的模式选择、键盘与配置载入覆盖。

旧 Widgets 欢迎页与模式按钮控件已删除；本模块直接验证 QML ``Welcome.qml`` 经
``WelcomeBinding`` 发出的模式选择、加载配置与键盘激活意图，以及共享
``presentation.qt.test_mode.apply_test_mode`` 的纯函数契约。
"""

import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject, Qt, Signal  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.support.qml_test_host import QmlTestHost  # noqa: E402
from presentation.qt.quick.welcome import WelcomeBinding  # noqa: E402
from presentation.qt.theme import WELCOME_BACKGROUND_FILE  # noqa: E402
from tests.support.qt_cleanup import destroy_widgets  # noqa: E402
from tests.support.quick_controls import click_quick_control, quick_control  # noqa: E402


class _WelcomeHostStub(QObject):
    """欢迎页绑定需要的最小页面信号与可见性接口。"""

    mode_selected = Signal(bool)
    load_config_requested = Signal()

    def __init__(self, *, visible=True):
        super().__init__()
        self._visible = visible

    def isVisible(self):  # noqa: N802 - 与 QWidget 接口一致
        return self._visible


class WelcomeQmlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.page = _WelcomeHostStub()
        self.choices = []
        self.loads = []
        self.page.mode_selected.connect(self.choices.append)
        self.page.load_config_requested.connect(lambda: self.loads.append(True))
        self.host = QmlTestHost()
        self.addCleanup(destroy_widgets, self.host)
        self.binding = WelcomeBinding(self.page, self.host)
        self.host.resize(900, 600)
        self.host.load_component("Welcome.qml", {"form": self.binding})
        self.host.show()
        self.app.processEvents()
        self.assertEqual(self.host.status(), QmlTestHost.Status.Ready, self.host.errors())

    def test_two_mode_buttons_report_the_choice(self):
        self.assertEqual(
            quick_control(self.host, "welcomeWithoutDriver").property("text"),
            "无驱放测试",
        )
        self.assertEqual(
            quick_control(self.host, "welcomeWithDriver").property("text"),
            "有驱放测试",
        )
        click_quick_control(self.host, "welcomeWithoutDriver")
        click_quick_control(self.host, "welcomeWithDriver")
        self.assertEqual(self.choices, [False, True])

    def test_keyboard_activation_selects_mode_and_loads_configuration(self):
        without_driver = quick_control(self.host, "welcomeWithoutDriver")
        with_driver = quick_control(self.host, "welcomeWithDriver")
        load = quick_control(self.host, "welcomeLoadSnapshot")

        without_driver.forceActiveFocus()
        QTest.keyClick(self.host, Qt.Key.Key_Return)
        self.assertTrue(self.choices)
        self.assertEqual(set(self.choices), {False})
        choices_count = len(self.choices)

        with_driver.forceActiveFocus()
        QTest.keyClick(self.host, Qt.Key.Key_Enter)
        self.assertEqual(set(self.choices[choices_count:]), {True})
        load.forceActiveFocus()
        QTest.keyClick(self.host, Qt.Key.Key_Return)
        self.assertTrue(self.loads)
        self.assertEqual(set(self.loads), {True})

    def test_load_configuration_link_emits_only_the_intent(self):
        self.assertEqual(
            quick_control(self.host, "welcomeLoadSnapshot").property("text"),
            "加载配置",
        )
        click_quick_control(self.host, "welcomeLoadSnapshot")
        self.assertEqual(self.loads, [True])
        self.assertEqual(self.choices, [])

    def test_background_comes_from_the_shared_welcome_asset(self):
        self.assertEqual(
            Path(self.binding.background.toLocalFile()),
            WELCOME_BACKGROUND_FILE,
        )


class TestModeSelectionTests(unittest.TestCase):
    """欢迎页选择的测试模式只改写 ``driver_mode`` 的开关，不碰其它配置。

    这两条只调用 ``apply_test_mode`` 这个纯函数：不建 ``QApplication``、不触碰控件。
    """

    def test_mode_selection_keeps_other_driver_mode_keys(self):
        from presentation.qt.test_mode import apply_test_mode

        config = {
            "driver_mode": {"enabled": False, "note": "keep"},
            "test_frequencies": [2.4],
        }

        result = apply_test_mode(config, True)

        # 返回并原地更新同一份配置副本：调用方随后交给配置页回填。
        self.assertIs(result, config)
        self.assertEqual(
            config["driver_mode"], {"enabled": True, "note": "keep"}
        )
        self.assertEqual(config["test_frequencies"], [2.4])

    def test_mode_selection_rebuilds_a_malformed_driver_block(self):
        from presentation.qt.test_mode import apply_test_mode

        config = {"driver_mode": "enabled"}

        apply_test_mode(config, 0)

        self.assertEqual(config["driver_mode"], {"enabled": False})


if __name__ == "__main__":
    unittest.main()
