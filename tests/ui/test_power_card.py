"""共享电源卡片的数据契约与 QML 卡片交互。

数据部分只覆盖通道/角色/工作值/保护标志的取值规则与配置读取辅助；视图部分用共享
``PowerCard.qml`` 与最小表单桩验证滚筒、``Cal.``、保护勾选和顺序/间隔控件的启用状态，
确认旧 Widgets 卡片退役后卡片交互仍由共享 QML 实现承接。
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject, Property, Slot  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from application.dto.amplifier_inputs import MAX_INTER_CHANNEL_DELAY_S  # noqa: E402

from presentation.qt.power_card_model import (  # noqa: E402
    CHANNEL_MODES,
    CHANNEL_NAMES,
    POWER_CARD_COLUMNS,
    POWER_CARD_GAP,
    POWER_CARD_HEIGHT,
    POWER_CARD_WIDTH,
    PROTECTION_KINDS,
    PowerChannelData,
    PowerSupplyCardData,
    power_card_data,
)
from tests.support.qml_test_host import QmlTestHost  # noqa: E402
from presentation.qt.quick.theme import quick_theme  # noqa: E402
from tests.support.quick_controls import click_quick_control, quick_control  # noqa: E402


def _application():
    """离屏平台下复用已有 ``QApplication``；没有时创建一个。"""
    return QApplication.instance() or QApplication([])


def _data(
    *,
    ch1: bool = True,
    ch2: bool = True,
    ch1_voltage: bool = True,
    ch1_current: bool = True,
    ch2_voltage: bool = False,
    ch2_current: bool = True,
    ch1_cal: bool = False,
    ch2_cal: bool = False,
    ch1_mode: str = "driver",
    ch2_mode: str = "driver",
) -> PowerSupplyCardData:
    return PowerSupplyCardData(
        code="DP8B1519",
        model="DP832A",
        full_code="SN-1519",
        device_key="rigol technologies:dp8b1519",
        channels=(
            PowerChannelData(
                "CH1",
                enabled=ch1,
                mode=ch1_mode if ch1 else "off",
                voltage_set=12.0,
                current_set=1.5,
                voltage_protection_enabled=ch1_voltage,
                current_protection_enabled=ch1_current,
                efficiency_calibration_enabled=ch1_cal,
            ),
            PowerChannelData(
                "CH2",
                enabled=ch2,
                mode=ch2_mode if ch2 else "off",
                voltage_set=5.0,
                current_set=0.8,
                voltage_protection_enabled=ch2_voltage,
                current_protection_enabled=ch2_current,
                efficiency_calibration_enabled=ch2_cal,
            ),
        ),
    )


class PowerCardDataTests(unittest.TestCase):
    """卡片数据只接受两个通道、两个有限非负工作值与两个 bool 保护开关。"""

    def test_channels_are_normalised_to_ch1_then_ch2(self):
        data = PowerSupplyCardData(
            code=" DP8B1519 ",
            channels=(
                PowerChannelData("CH2"),
                PowerChannelData("CH1"),
            ),
        )

        self.assertEqual(data.code, "DP8B1519")
        self.assertEqual(
            [channel.channel for channel in data.channels],
            list(CHANNEL_NAMES),
        )

    def test_two_distinct_channels_are_required(self):
        for channels in (
            (PowerChannelData("CH1"),),
            (PowerChannelData("CH1"), PowerChannelData("CH1")),
            (
                PowerChannelData("CH1"),
                PowerChannelData("CH2"),
                PowerChannelData("CH2"),
            ),
        ):
            with self.subTest(channels=[item.channel for item in channels]):
                with self.assertRaises(ValueError):
                    PowerSupplyCardData(code="DP8B1519", channels=channels)

    def test_channel_values_must_be_finite_and_non_negative(self):
        for field in ("voltage_set", "current_set"):
            for bad in (True, "5", None):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(TypeError):
                        PowerChannelData("CH1", **{field: bad})
            for bad in (float("nan"), float("inf"), -0.1):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(ValueError):
                        PowerChannelData("CH1", **{field: bad})

    def test_protection_flags_must_be_bool(self):
        for field in (
            "voltage_protection_enabled",
            "current_protection_enabled",
        ):
            for bad in (1, "yes", None):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(TypeError):
                        PowerChannelData("CH1", **{field: bad})

    def test_channel_mode_and_enabled_stay_consistent(self):
        data = _data()
        updated = data.with_channel_mode("CH2", "dut")
        off = updated.with_channel_mode("CH2", "off")
        enabled = off.with_channel_mode("CH2", "driver")

        self.assertEqual(data.channel("CH2").mode, "driver")
        self.assertEqual(updated.channel("CH2").mode, "dut")
        self.assertTrue(updated.channel("CH2").enabled)
        self.assertEqual(off.channel("CH2").mode, "off")
        self.assertFalse(off.channel("CH2").enabled)
        self.assertEqual(enabled.channel("CH2").mode, "driver")
        self.assertEqual(
            updated.channel("CH2").voltage_set,
            data.channel("CH2").voltage_set,
            "换档只改角色，不改工作值",
        )
        self.assertEqual(
            updated.channel("CH2").protection_enabled("current"),
            data.channel("CH2").protection_enabled("current"),
            "换档只改角色，不改保护状态",
        )

    def test_channel_mode_must_be_off_driver_or_dut(self):
        for bad in ("on", "DUT", "", None):
            with self.subTest(mode=bad):
                with self.assertRaises(ValueError):
                    PowerChannelData("CH1", mode=bad)
        with self.assertRaises(ValueError):
            _data().with_channel_mode("CH1", "on")

    def test_power_setting_defaults_to_two_seconds_and_no_order(self):
        channel = _data().channel("CH1")

        self.assertIsNone(channel.power_order)
        self.assertEqual(channel.power_order_count, 0)
        self.assertEqual(channel.power_delay_s, 2.0)

    def test_power_setting_updates_only_the_selected_channel(self):
        data = _data().with_channel_power("CH1", 2, 3, 4.5)

        self.assertEqual(data.channel("CH1").power_order, 2)
        self.assertEqual(data.channel("CH1").power_order_count, 3)
        self.assertEqual(data.channel("CH1").power_delay_s, 4.5)
        self.assertIsNone(data.channel("CH2").power_order)
        self.assertEqual(data.channel("CH2").power_delay_s, 2.0)

    def test_power_setting_rejects_invalid_order_or_delay(self):
        for order in (0, -1, 4):
            with self.subTest(order=order):
                with self.assertRaises(ValueError):
                    _data().with_channel_power("CH1", order, 3, 2.0)
        with self.assertRaises(ValueError):
            _data().with_channel_power("CH1", None, -1, 2.0)
        for delay in (-0.1, MAX_INTER_CHANNEL_DELAY_S + 1):
            with self.subTest(delay=delay):
                with self.assertRaises(ValueError):
                    _data().with_channel_power("CH1", 1, 3, delay)

    def test_with_channel_protection_copies_only_that_flag(self):
        data = _data()
        updated = data.with_channel_protection("CH1", "voltage", False)

        self.assertFalse(updated.channel_protection("CH1", "voltage"))
        self.assertTrue(updated.channel_protection("CH1", "current"))
        self.assertEqual(updated.channel("CH1").voltage_set, 12.0)
        self.assertTrue(data.channel_protection("CH1", "voltage"), "原快照不变")
        self.assertEqual(
            updated.channel("CH2"),
            data.channel("CH2"),
            "只改一个通道的一种保护",
        )

    def test_efficiency_calibration_is_independent_per_channel(self):
        data = _data()
        self.assertFalse(data.channel_efficiency_calibration("CH1"))
        self.assertFalse(data.channel_efficiency_calibration("CH2"))

        updated = data.with_channel_efficiency_calibration("CH1", True)

        self.assertTrue(updated.channel_efficiency_calibration("CH1"))
        self.assertFalse(updated.channel_efficiency_calibration("CH2"))
        self.assertFalse(data.channel_efficiency_calibration("CH1"), "原快照不变")
        self.assertTrue(updated.channel("CH1").enabled, "不改变通道开关")

    def test_efficiency_calibration_must_be_bool(self):
        for bad in ("yes", 1, None):
            with self.subTest(value=bad):
                with self.assertRaises(TypeError):
                    PowerChannelData("CH1", efficiency_calibration_enabled=bad)
                with self.assertRaises(TypeError):
                    _data().with_channel_efficiency_calibration("CH1", bad)

    def test_unknown_channel_or_kind_is_a_key_error(self):
        with self.assertRaises(KeyError):
            _data().channel("CH3")
        with self.assertRaises(KeyError):
            _data().with_channel_mode("CH3", "off")
        with self.assertRaises(KeyError):
            _data().channel_protection("CH1", "power")
        with self.assertRaises(KeyError):
            _data().with_channel_protection("CH1", "power", True)


class PowerCardConfigDataTests(unittest.TestCase):
    """共享配置读取辅助：缺字段按 0 / 未勾选保护 / 2s 显示，两个通道始终存在。"""

    def test_config_entry_becomes_two_channel_card_data(self):
        data = power_card_data(
            {
                "label": " DP8B1519 ",
                "model": "DP832A",
                "full_code": "DP8B214901519",
                "device_key": "rigol technologies:dp8b1519",
                "channels": {
                    "CH1": {
                        "voltage": {"value": 2.5, "protection_enabled": True},
                        "current": {"value": 0.4},
                        "power_on_delay_s": 3.5,
                    }
                },
            },
            "DP8B1519",
        )

        self.assertEqual(data.code, "DP8B1519")
        self.assertEqual(data.model, "DP832A")
        self.assertEqual(data.full_code, "DP8B214901519")
        self.assertEqual(data.device_key, "rigol technologies:dp8b1519")
        self.assertEqual(data.channel("CH1").voltage_set, 2.5)
        self.assertEqual(data.channel("CH1").current_set, 0.4)
        self.assertTrue(data.channel_protection("CH1", "voltage"))
        self.assertFalse(data.channel_protection("CH1", "current"))
        self.assertEqual(data.channel("CH1").power_delay_s, 3.5)
        self.assertEqual(data.channel("CH2").voltage_set, 0.0)
        self.assertEqual(data.channel("CH2").power_delay_s, 2.0)

    def test_invalid_values_fall_back_to_display_defaults(self):
        data = power_card_data(
            {
                "channels": {
                    "CH1": {
                        "voltage": {"value": "bad", "protection_enabled": "yes"},
                        "current": {"value": True},
                        "power_on_delay_s": -1,
                    }
                }
            },
            "DP8B1519",
        )
        self.assertEqual(data.code, "DP8B1519")
        self.assertEqual(data.channel("CH1").voltage_set, 0.0)
        self.assertEqual(data.channel("CH1").current_set, 0.0)
        self.assertEqual(data.channel("CH1").power_delay_s, 2.0)
        self.assertFalse(data.channel_protection("CH1", "voltage"))

    def test_shared_card_constants_stay_aligned(self):
        self.assertEqual(len(CHANNEL_MODES), 3)
        self.assertEqual(len(PROTECTION_KINDS), 2)
        self.assertGreater(POWER_CARD_WIDTH, POWER_CARD_HEIGHT)
        self.assertGreater(POWER_CARD_GAP, 0)
        self.assertEqual(POWER_CARD_COLUMNS, 3)


class _RecordingForm(QObject):
    """记录卡片交互的最小表单桩。"""

    def __init__(self, *, driver=True, editable=True, parent=None):
        super().__init__(parent)
        self._state = {"driver": bool(driver), "editable": bool(editable)}
        self.calls = []

    @Property("QVariantMap", constant=True)
    def state(self):
        return self._state

    @Slot(str, str, str)
    def role(self, supply, channel, mode):
        self.calls.append(("role", supply, channel, mode))

    @Slot(str, str, str, str)
    def edit(self, supply, channel, key, value):
        self.calls.append(("edit", supply, channel, key, value))

    @Slot(str, str, str, bool)
    def toggle(self, supply, channel, kind, enabled):
        self.calls.append(("toggle", supply, channel, kind, enabled))

    @Slot(str, str, int)
    def order(self, supply, channel, index):
        self.calls.append(("order", supply, channel, index))


def _channel(
    mode,
    *,
    calibration=False,
    voltage_protection=True,
    current_protection=True,
    order=0,
    orders=("1", "2"),
    delay="2",
):
    return {
        "mode": mode,
        "enabled": mode != "off",
        "calibration": calibration,
        "voltageProtection": voltage_protection,
        "currentProtection": current_protection,
        "order": order,
        "orders": list(orders),
        "voltage": "12",
        "current": "1.5",
        "power_on_delay": delay,
        "voltageInvalid": False,
        "currentInvalid": False,
        "power_on_delayInvalid": False,
    }


def _device(ch1, ch2):
    return {
        "label": "DP8B1519",
        "model": "DP832A",
        "slot": 1,
        "bound": True,
        "address": "sim::ps1",
        "identity": "DP832A（DP8B1519）",
        "channels": {"CH1": ch1, "CH2": ch2},
    }


class PowerCardQmlTests(unittest.TestCase):
    """共享 ``PowerCard.qml``：点击只把对应通道/参数交给表单，不改别的通道。"""

    @classmethod
    def setUpClass(cls):
        cls.application = _application()
        cls.theme = quick_theme()

    def card(self, *, driver=True, editable=True, ch1=None, ch2=None):
        form = _RecordingForm(driver=driver, editable=editable)
        ch1 = _channel("driver", calibration=False) if ch1 is None else ch1
        ch2 = _channel("driver", calibration=False) if ch2 is None else ch2
        host = QmlTestHost()
        host.resize(POWER_CARD_WIDTH, POWER_CARD_HEIGHT)
        host.load_component(
            "PowerCard.qml",
            {
                "theme": self.theme,
                "form": form,
                "supply": "DP8B1519",
                "device": _device(ch1, ch2),
                "scaleFactor": 1.0,
                "motionEnabled": False,
            },
        )
        host.show()
        for _ in range(10):
            self.application.processEvents()
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        self.addCleanup(self._destroy, host)
        return host, form

    def _destroy(self, host):
        host.close()
        host.deleteLater()
        self.application.sendPostedEvents(None, 0)
        self.application.processEvents()

    def test_clicking_the_reel_cycles_only_that_channel(self):
        host, form = self.card(
            driver=False,
            ch1=_channel("off"),
            ch2=_channel("dut"),
        )

        click_quick_control(host, "DP8B1519_CH1_role")
        self.application.processEvents()

        self.assertEqual(form.calls, [("role", "DP8B1519", "CH1", "dut")])

    def test_reel_cycle_skips_driver_when_driver_mode_is_off(self):
        host, form = self.card(
            driver=False,
            ch1=_channel("dut"),
            ch2=_channel("off"),
        )

        click_quick_control(host, "DP8B1519_CH1_role")
        self.application.processEvents()

        self.assertEqual(form.calls, [("role", "DP8B1519", "CH1", "off")])

    def test_driver_mode_enabled_includes_driver_in_cycle(self):
        host, form = self.card(
            driver=True,
            ch1=_channel("dut"),
            ch2=_channel("off"),
        )

        click_quick_control(host, "DP8B1519_CH1_role")
        self.application.processEvents()

        self.assertEqual(form.calls, [("role", "DP8B1519", "CH1", "driver")])

    def test_role_is_disabled_when_not_editable(self):
        host, form = self.card(
            driver=True,
            editable=False,
            ch1=_channel("dut"),
            ch2=_channel("dut"),
        )
        role = quick_control(host, "DP8B1519_CH1_role")
        self.assertFalse(role.property("enabled"))

        click_quick_control(host, "DP8B1519_CH1_role")
        self.application.processEvents()

        self.assertEqual(form.calls, [])

    def test_clicking_calibration_toggles_that_channel_mark(self):
        host, form = self.card(
            ch1=_channel("dut", calibration=False),
            ch2=_channel("dut", calibration=False),
        )
        self.assertEqual(
            quick_control(host, "DP8B1519_CH1_calibration").property("calibrationValue"),
            0,
        )

        click_quick_control(host, "DP8B1519_CH1_calibration")
        self.application.processEvents()

        self.assertEqual(
            form.calls, [("toggle", "DP8B1519", "CH1", "calibration", True)]
        )
        self.assertEqual(
            quick_control(host, "DP8B1519_CH2_calibration").property("calibrationValue"),
            0,
        )

    def test_calibration_is_disabled_for_off_or_read_only_channel(self):
        host, form = self.card(
            ch1=_channel("off", calibration=False),
            ch2=_channel("dut", calibration=True),
        )
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_calibration").property("enabled")
        )
        self.assertEqual(
            quick_control(host, "DP8B1519_CH2_calibration").property("calibrationValue"),
            1,
        )

        click_quick_control(host, "DP8B1519_CH1_calibration")
        self.application.processEvents()
        self.assertEqual(form.calls, [])

        read_only_host, read_only_form = self.card(
            editable=False,
            ch1=_channel("dut"),
            ch2=_channel("dut"),
        )
        self.assertFalse(
            quick_control(read_only_host, "DP8B1519_CH1_calibration").property(
                "enabled"
            )
        )
        click_quick_control(read_only_host, "DP8B1519_CH1_calibration")
        self.application.processEvents()
        self.assertEqual(read_only_form.calls, [])

    def test_clicking_a_protection_check_toggles_only_that_flag(self):
        host, form = self.card(
            ch1=_channel("dut", voltage_protection=True, current_protection=True),
            ch2=_channel("dut"),
        )

        click_quick_control(host, "DP8B1519_CH1_voltageProtection")
        self.application.processEvents()

        self.assertEqual(
            form.calls, [("toggle", "DP8B1519", "CH1", "voltage", False)]
        )

    def test_off_channel_disables_protection_and_power_row(self):
        host, form = self.card(
            ch1=_channel("off", orders=(), order=-1),
            ch2=_channel("driver", orders=(), order=-1, delay="2.5"),
        )
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_voltageInput").property("enabled")
        )
        click_quick_control(host, "DP8B1519_CH1_voltageProtection")
        self.application.processEvents()
        self.assertEqual(form.calls, [])
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_order").property("enabled")
        )
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_power_on_delayInput").property("enabled")
        )
        # CH2 仍在 Driver 档，但不在任何计划里：顺序无意义，间隔仍可设置。
        self.assertFalse(
            quick_control(host, "DP8B1519_CH2_order").property("enabled")
        )
        self.assertTrue(
            quick_control(host, "DP8B1519_CH2_power_on_delayInput").property("enabled")
        )
        self.assertEqual(
            quick_control(host, "DP8B1519_CH2_power_on_delayInput").property("text"),
            "2.50",
        )

    def test_typing_a_value_reports_only_that_channel_and_key(self):
        host, form = self.card(
            ch1=_channel("dut"),
            ch2=_channel("dut"),
        )
        field = quick_control(host, "DP8B1519_CH1_voltageInput")
        host.setFocus()
        field.forceActiveFocus()
        from PySide6.QtCore import Qt

        QTest.keyClick(host, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(host, Qt.Key.Key_Backspace)
        QTest.keyClicks(host, "7.5")
        self.application.processEvents()

        self.assertTrue(form.calls)
        self.assertTrue(
            all(call[:4] == ("edit", "DP8B1519", "CH1", "voltage") for call in form.calls)
        )
        self.assertEqual(form.calls[-1][4], "7.5")
        self.assertEqual(
            quick_control(host, "DP8B1519_CH2_voltageInput").property("text"),
            "12.00",
        )

    def test_order_and_delay_values_are_rendered_from_the_shared_device_map(self):
        host, _form = self.card(
            ch1=_channel("dut", order=1, orders=("1", "2"), delay="4.5"),
            ch2=_channel("dut", order=0, orders=("1", "2"), delay="2"),
        )
        order = quick_control(host, "DP8B1519_CH1_order")
        self.assertTrue(order.property("enabled"))
        self.assertEqual(order.property("count"), 2)
        self.assertEqual(order.property("currentIndex"), 1)
        self.assertEqual(
            quick_control(host, "DP8B1519_CH1_power_on_delayInput").property("text"),
            "4.50",
        )


if __name__ == "__main__":
    unittest.main()
