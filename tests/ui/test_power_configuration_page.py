"""H9b：电源配置 QML 宿主与共享编辑会话的纯 UI 测试。

旧 Widgets 电源配置页、通道卡片控件与形变覆盖层已退役。宿主把共享的
``PowerConfigurationForm`` / ``PowerCard`` 挂进混合窗口，配置编辑、设备重绑、
计划回填、只读状态与卡片编辑全部走共享 ``PowerEditSession`` / ``PowerFormState`` /
``ConfigurationFormAdapter``。这里覆盖这些行为以及卡片展开过渡。
"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from presentation.qt.config_projection import ConfigBackfillError
from presentation.qt.power_card_model import CHANNEL_NAMES
from presentation.qt.power_configuration_host import PowerConfigurationHost
from presentation.qt.quick.host import QuickHost
from tests.support.quick_controls import click_quick_control, quick_control


def power_supply_bindings(*supply_ids):
    return {
        "power_supplies": {
            supply_id: {
                "device_key": f"rigol technologies:{supply_id.casefold()}",
                "visa_address": f"TCPIP0::192.168.1.{index}::inst0::INSTR",
                "model": "DP832A",
            }
            for index, supply_id in enumerate(supply_ids, 1)
        }
    }


def plan(*routes, delay=0.0):
    return {
        "power_sequence": [
            {"supply_id": supply_id, "channel": channel}
            for supply_id, channel in routes
        ],
        "inter_channel_delay_s": delay,
    }


def valid_config():
    """一份可被正式校验接受的编辑文档，用于验证宿主的错误通道。"""
    return {
        "test_frequencies": [1.0],
        "signal_source": {"start_power": -10.0, "stop_power": 0.0, "step": 1.0},
        "compression_point": {"type": "5dB"},
        "attenuator": {"type": "40dB"},
        "driver_mode": {"enabled": False},
        "dut_config": {
            "max_input_power": 30.0,
            "power_supply_count": 1,
            "drain_channel": {"supply_id": "DP8B1519", "channel": "CH2"},
        },
        "instruments": {
            "signal_generator": {
                "address": "sim::sg",
                "model": "SG",
                "enabled": True,
            },
            "spectrum_analyzer": {
                "address": "sim::sa",
                "model": "SA",
                "enabled": True,
            },
            "power_supplies": {
                "DP8B1519": {
                    "label": "DP8B1519",
                    "device_key": "rigol technologies:dp8b1519",
                    "full_code": "DP8B214901519",
                    "model": "DP832A",
                    "address": "sim::ps1",
                    "enabled": True,
                    "channels": {
                        "CH1": {
                            "voltage": {"value": 2.8},
                            "current": {"value": 0.1},
                        },
                        "CH2": {
                            "voltage": {"value": 28.0},
                            "current": {"value": 2.0},
                        },
                    },
                }
            },
        },
        "device_bindings": {
            "signal_generator": {"visa_address": "sim::sg"},
            "spectrum_analyzer": {"visa_address": "sim::sa"},
            "power_supplies": {
                "DP8B1519": {
                    "device_key": "rigol technologies:dp8b1519",
                    "visa_address": "sim::ps1",
                    "model": "DP832A",
                }
            },
        },
        "power_supply_assignment": {
            "driver_amplifier": {
                "power_plan": plan(),
            },
            "dut_amplifier": {
                "power_plan": plan(
                    ("DP8B1519", "CH1"), ("DP8B1519", "CH2"), delay=1.0
                ),
            },
        },
    }


class PowerConfigurationHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self, config=None, **extra):
        document = valid_config() if config is None else config
        document = dict(document)
        document.update(extra)
        page = PowerConfigurationHost(document)
        page.resize(1100, 900)
        page.show()
        for _ in range(5):
            self.app.processEvents()
        self.addCleanup(self._destroy_page, page)
        return page

    def _destroy_page(self, page) -> None:
        from tests.support.qt_cleanup import destroy_widgets

        destroy_widgets(page)
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def _quick_host(self, page) -> QuickHost:
        host = page.findChild(QuickHost)
        self.assertIsNotNone(host)
        self.assertEqual(host.status(), QuickHost.Status.Ready, host.errors())
        return host

    def _devices(self, page):
        return page.devices

    def _channel(self, page, channel="CH1", supply="DP8B1519"):
        return page.power_config_widgets[supply]["channels"][channel]

    def _type_into(self, page, name, text):
        from PySide6.QtCore import Qt

        host = self._quick_host(page)
        field = quick_control(host, name)
        host.setFocus()
        field.forceActiveFocus()
        # 用 Ctrl+A 选中后输入，确保原值被替换。
        QTest.keyClick(host, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        if text:
            QTest.keyClicks(host, text)
        else:
            QTest.keyClick(host, Qt.Key.Key_Backspace)
        self.app.processEvents()
        self.assertEqual(field.property("text"), text)
        return field

    # ---- 宿主与共享视图 -----------------------------------------------------

    def test_host_embeds_the_shared_quick_form_and_shows_cards(self):
        page = self.make_page()
        self.assertIsInstance(page, PowerConfigurationHost)
        host = self._quick_host(page)
        root = host.rootObject()
        self.assertIsNotNone(root)
        self.assertEqual(quick_control(host, "powerTitle").property("text"), "电源配置")
        self.assertIsNotNone(quick_control(host, "powerCard_DP8B1519"))
        self.assertEqual(list(page.supplies), ["DP8B1519"])
        self.assertFalse(hasattr(page, "power_tabs"), "电源详细配置标签页已删除")
        self.assertFalse(hasattr(page, "power_section"))
        self.assertFalse(hasattr(page, "card_wall"))

    def test_card_view_is_the_main_area_and_has_no_form_below_it(self):
        page = self.make_page()
        host = self._quick_host(page)
        self.assertIsNotNone(quick_control(host, "powerScrollView"))
        self.assertIsNotNone(quick_control(host, "powerActions"))
        self.assertFalse(hasattr(page, "drain_channel_combo"))
        self.assertFalse(hasattr(page, "drain_channel_group"))

    def test_page_has_centered_power_configuration_title(self):
        page = self.make_page()
        host = self._quick_host(page)
        title = quick_control(host, "powerTitle")
        root = host.rootObject()
        self.assertEqual(title.property("text"), "电源配置")
        self.assertAlmostEqual(
            title.mapToScene(QPointF(0, 0)).x() + title.width() / 2.0,
            root.width() / 2.0,
            delta=2.0,
            msg="标题在页面里水平居中",
        )

    def test_footer_buttons_emit_navigation_signals(self):
        page = self.make_page()
        host = self._quick_host(page)
        events: list[str] = []
        page.back_requested.connect(lambda: events.append("back"))
        page.next_requested.connect(lambda: events.append("next"))
        self.assertTrue(quick_control(host, "powerBack").property("visible"))
        self.assertTrue(quick_control(host, "powerNext").property("enabled"))

        click_quick_control(host, "powerBack")
        click_quick_control(host, "powerNext")
        self.app.processEvents()

        self.assertEqual(events, ["back", "next"])

    def test_card_morph_hides_then_reveals_the_title_and_form(self):
        page = self.make_page()
        host = self._quick_host(page)
        root = host.rootObject()
        start = page.mapToGlobal(QPoint(40, 40))
        starts = {"DP8B1519": QRect(start.x(), start.y(), 170, 80)}

        self.assertTrue(page.play_card_morph(starts))
        for _ in range(5):
            self.app.processEvents()
        self.assertTrue(page.card_morph_running())
        self.assertFalse(page.intro_visible())
        self.assertTrue(root.property("cardIntroActive"))
        self.assertFalse(quick_control(host, "powerNext").property("enabled"))

        page.finish_card_morph()
        self.app.processEvents()

        self.assertFalse(page.card_morph_running())
        self.assertTrue(page.intro_visible())
        self.assertFalse(root.property("cardIntroActive"))
        self.assertTrue(root.property("introReady"))
        self.assertEqual(quick_control(host, "powerTitle").property("opacity"), 1.0)
        self.assertTrue(quick_control(host, "powerNext").property("enabled"))

    def test_channels_show_the_roles_saved_in_power_plans(self):
        page = self.make_page()
        host = self._quick_host(page)
        devices = self._devices(page)
        for channel in CHANNEL_NAMES:
            with self.subTest(channel=channel):
                self.assertEqual(devices["DP8B1519"]["channels"][channel]["mode"], "dut")
                self.assertTrue(devices["DP8B1519"]["channels"][channel]["enabled"])
                self.assertTrue(
                    quick_control(host, f"DP8B1519_{channel}_role").property("enabled")
                )
                self.assertTrue(
                    quick_control(host, f"DP8B1519_{channel}_voltageInput").property("enabled")
                )

    def test_first_enter_ignores_saved_power_channels_and_plans(self):
        """每次选择测试模式后的第一次进入：角色/工作值/保护/间隔全回到初始值。"""
        config = valid_config()
        channel = config["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"]
        channel["voltage"]["protection_enabled"] = True
        channel["current"]["protection_enabled"] = True
        channel["power_on_delay_s"] = 5.0
        page = self.make_page(config)

        page.enter()

        devices = self._devices(page)
        self.assertIn("DP8B1519", devices)
        for name in CHANNEL_NAMES:
            with self.subTest(channel=name):
                self.assertEqual(devices["DP8B1519"]["channels"][name]["mode"], "off")
                self.assertFalse(devices["DP8B1519"]["channels"][name]["enabled"])
                fields = self._channel(page, name)
                self.assertEqual(fields["voltage"].value(), 0.0)
                self.assertEqual(fields["current"].value(), 0.0)
                self.assertFalse(fields["voltage_protection_enabled"].isChecked())
                self.assertFalse(fields["current_protection_enabled"].isChecked())
                self.assertAlmostEqual(fields["power_on_delay"].value(), 2.0)
        self.assertEqual(page.read_drain_channels(), [])
        assignment = page.build_config()["power_supply_assignment"]
        for group in ("dut_amplifier", "driver_amplifier"):
            with self.subTest(group=group):
                self.assertEqual(
                    assignment[group]["power_plan"]["power_sequence"], []
                )

    def test_returning_to_the_page_keeps_in_session_edits(self):
        page = self.make_page()
        page.enter()
        binding = page.binding
        binding.role("DP8B1519", "CH1", "dut")
        binding.edit("DP8B1519", "CH1", "voltage", "3.3")

        page.enter()

        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "dut"
        )
        self.assertAlmostEqual(self._channel(page, "CH1")["voltage"].value(), 3.3)

    def test_selecting_the_test_mode_again_restarts_from_defaults(self):
        page = self.make_page()
        page.enter()
        page.binding.role("DP8B1519", "CH1", "dut")
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "dut"
        )

        page.set_test_mode(True)
        page.enter()

        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "off"
        )
        self.assertEqual(self._channel(page, "CH1")["voltage"].value(), 0.0)
        self.assertAlmostEqual(
            self._channel(page, "CH1")["power_on_delay"].value(), 2.0
        )

    # ---- 卡片交互（QML） ----------------------------------------------------

    def test_clicking_the_reel_updates_both_plans_and_marks_dirty(self):
        page = self.make_page()
        host = self._quick_host(page)
        changes: list[bool] = []
        page.fragment_changed.connect(lambda: changes.append(True))
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "dut"
        )

        click_quick_control(host, "DP8B1519_CH1_role")
        self.app.processEvents()

        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "off"
        )
        assignment = page.build_config()["power_supply_assignment"]
        for group in ("dut_amplifier", "driver_amplifier"):
            routes = {
                (item["supply_id"], item["channel"])
                for item in assignment[group]["power_plan"]["power_sequence"]
            }
            self.assertNotIn(("DP8B1519", "CH1"), routes)
        self.assertEqual(changes, [True], "换档写计划，必须计入 dirty")
        self.assertTrue(page.is_dirty())

    def test_reel_cycle_skips_driver_when_driver_mode_is_off(self):
        page = self.make_page()
        host = self._quick_host(page)
        name = "DP8B1519_CH2_role"
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH2"]["mode"], "dut"
        )

        click_quick_control(host, name)
        self.app.processEvents()
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH2"]["mode"], "off"
        )
        click_quick_control(host, name)
        self.app.processEvents()
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH2"]["mode"], "dut"
        )

    def test_selecting_driver_writes_the_driver_plan(self):
        config = valid_config()
        config["driver_mode"] = {"enabled": True}
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"] = plan()
        page = self.make_page(config)
        host = self._quick_host(page)
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "off"
        )
        name = "DP8B1519_CH1_role"

        click_quick_control(host, name)
        self.app.processEvents()
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "dut"
        )
        click_quick_control(host, name)
        self.app.processEvents()

        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "driver"
        )
        assignment = page.build_config()["power_supply_assignment"]
        driver_routes = {
            (item["supply_id"], item["channel"])
            for item in assignment["driver_amplifier"]["power_plan"]["power_sequence"]
        }
        dut_routes = {
            (item["supply_id"], item["channel"])
            for item in assignment["dut_amplifier"]["power_plan"]["power_sequence"]
        }
        self.assertIn(("DP8B1519", "CH1"), driver_routes)
        self.assertNotIn(("DP8B1519", "CH1"), dut_routes)

    def test_cards_show_the_plan_order_and_default_delay(self):
        page = self.make_page()
        channel = self._devices(page)["DP8B1519"]["channels"]
        self.assertEqual(channel["CH1"]["order"], 0)
        self.assertEqual(channel["CH2"]["order"], 1)
        self.assertEqual(channel["CH1"]["orders"], ["1", "2"])
        self.assertAlmostEqual(
            self._channel(page, "CH1")["power_on_delay"].value(), 2.0
        )

    def test_selecting_order_on_the_card_reorders_the_plan(self):
        page = self.make_page()
        changes: list[bool] = []
        page.fragment_changed.connect(lambda: changes.append(True))

        page.binding.order("DP8B1519", "CH1", 1)

        plan_document = page.build_config()["power_supply_assignment"][
            "dut_amplifier"
        ]["power_plan"]
        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in plan_document["power_sequence"]
            ],
            [("DP8B1519", "CH2"), ("DP8B1519", "CH1")],
        )
        devices = self._devices(page)["DP8B1519"]["channels"]
        self.assertEqual(devices["CH1"]["order"], 1)
        self.assertEqual(devices["CH2"]["order"], 0)
        self.assertEqual(changes, [True])
        self.assertTrue(page.is_dirty())

    def test_moving_an_order_up_on_the_card_reorders_the_plan(self):
        page = self.make_page()

        page.binding.order("DP8B1519", "CH2", 0)

        plan_document = page.build_config()["power_supply_assignment"][
            "dut_amplifier"
        ]["power_plan"]
        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in plan_document["power_sequence"]
            ],
            [("DP8B1519", "CH2"), ("DP8B1519", "CH1")],
        )
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH2"]["order"], 0
        )

    def test_editing_the_delay_on_the_card_writes_the_channel_config(self):
        page = self.make_page()
        changes: list[bool] = []
        page.fragment_changed.connect(lambda: changes.append(True))

        page.binding.edit("DP8B1519", "CH1", "power_on_delay", "3.5")

        channel = page.build_config()["instruments"]["power_supplies"][
            "DP8B1519"
        ]["channels"]["CH1"]
        self.assertEqual(channel["power_on_delay_s"], 3.5)
        self.assertEqual(changes, [True])
        self.assertTrue(page.is_dirty())

    def test_delay_edit_survives_a_plan_reorder(self):
        page = self.make_page()
        page.binding.edit("DP8B1519", "CH1", "power_on_delay", "3.5")
        page.binding.order("DP8B1519", "CH1", 1)

        self.assertAlmostEqual(
            self._channel(page, "CH1")["power_on_delay"].value(), 3.5
        )
        channel = page.build_config()["instruments"]["power_supplies"][
            "DP8B1519"
        ]["channels"]["CH1"]
        self.assertEqual(channel["power_on_delay_s"], 3.5)

    def test_edited_channel_delay_does_not_leak_to_the_other_channel(self):
        page = self.make_page()
        page.binding.edit("DP8B1519", "CH1", "power_on_delay", "5")

        self.assertAlmostEqual(
            self._channel(page, "CH1")["power_on_delay"].value(), 5.0
        )
        self.assertAlmostEqual(
            self._channel(page, "CH2")["power_on_delay"].value(), 2.0
        )

    def test_an_off_channel_has_the_order_and_delay_disabled(self):
        config = valid_config()
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"] = plan(
            ("DP8B1519", "CH2"), delay=1.0
        )
        page = self.make_page(config)
        host = self._quick_host(page)
        devices = self._devices(page)["DP8B1519"]["channels"]

        self.assertEqual(devices["CH1"]["mode"], "off")
        self.assertEqual(devices["CH1"]["order"], -1)
        self.assertEqual(devices["CH1"]["orders"], [])
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_order").property("enabled")
        )
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_power_on_delayInput").property("enabled")
        )
        self.assertAlmostEqual(
            self._channel(page, "CH1")["power_on_delay"].value(), 2.0
        )

    def test_apply_config_backfills_an_explicit_delay(self):
        config = valid_config()
        config["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"][
            "power_on_delay_s"
        ] = 4.0
        page = self.make_page(config)

        self.assertAlmostEqual(
            self._channel(page, "CH1")["power_on_delay"].value(), 4.0
        )

    def test_plan_editors_update_roles_through_shared_plan_state(self):
        page = self.make_page()
        page.dut_power_plan_editor.set_route_checked(("DP8B1519", "CH1"), False)
        page.binding.changed.emit()
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "off"
        )

        page.dut_power_plan_editor.set_route_checked(("DP8B1519", "CH1"), True)
        page.binding.changed.emit()
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "dut"
        )

    def test_plan_editors_enforce_mutual_exclusion_through_roles(self):
        config = valid_config()
        config["driver_mode"] = {"enabled": True}
        page = self.make_page(config)
        page.binding.role("DP8B1519", "CH1", "driver")
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "driver"
        )
        dut_routes = {
            (item["supply_id"], item["channel"])
            for item in page.dut_power_plan_editor.read_plan()["power_sequence"]
        }
        self.assertNotIn(("DP8B1519", "CH1"), dut_routes)

    def test_card_wall_protection_checks_read_the_configuration(self):
        config = valid_config()
        channel = config["instruments"]["power_supplies"]["DP8B1519"]["channels"][
            "CH1"
        ]
        channel["voltage"]["protection_enabled"] = True
        channel["current"]["protection_enabled"] = False
        page = self.make_page(config)

        data = self._devices(page)["DP8B1519"]["channels"]["CH1"]
        self.assertTrue(data["voltageProtection"])
        self.assertFalse(data["currentProtection"])

    def test_clicking_a_card_protection_check_updates_the_config_and_dirty(self):
        page = self.make_page()
        host = self._quick_host(page)
        changes: list[bool] = []
        page.fragment_changed.connect(lambda: changes.append(True))

        click_quick_control(host, "DP8B1519_CH1_voltageProtection")
        self.app.processEvents()

        self.assertTrue(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["voltageProtection"]
        )
        self.assertTrue(
            page.build_config()["instruments"]["power_supplies"]["DP8B1519"][
                "channels"
            ]["CH1"]["voltage"]["protection_enabled"]
        )
        self.assertEqual(changes, [True], "卡面勾选要计入 dirty")

    def test_calibration_marks_multiple_channels_and_sets_drain_routes(self):
        page = self.make_page()
        host = self._quick_host(page)
        config = valid_config()
        config["dut_config"].pop("drain_channel", None)
        page.apply_config(config)
        for _ in range(5):
            self.app.processEvents()
        events: list[tuple] = []
        page.efficiency_calibration_changed.connect(lambda *args: events.append(args))
        changes: list[bool] = []
        page.fragment_changed.connect(lambda: changes.append(True))

        for channel in CHANNEL_NAMES:
            click_quick_control(host, f"DP8B1519_{channel}_calibration")
            self.app.processEvents()

        self.assertEqual(
            events,
            [
                ("DP8B1519", "CH1", True),
                ("DP8B1519", "CH2", True),
            ],
        )
        self.assertEqual(
            page.read_efficiency_calibration_channels(),
            (("DP8B1519", "CH1"), ("DP8B1519", "CH2")),
        )
        self.assertEqual(
            page.read_drain_channels(),
            [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
            "多选 Cal. 完整写进漏极集合",
        )
        self.assertEqual(changes, [True, True], "每次 Cal. 标记变化都写配置并计入 dirty")
        self.assertTrue(page.is_dirty())
        self.assertEqual(
            page.build_fragment()["dut_config"]["drain_channel"],
            [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
            "多条漏极按路由列表写出，运行阶段求和",
        )

    def test_a_multi_drain_document_marks_every_cal_channel_and_round_trips(self):
        page = self.make_page()
        config = valid_config()
        config["dut_config"]["drain_channel"] = [
            {"supply_id": "DP8B1519", "channel": "CH1"},
            {"supply_id": "DP8B1519", "channel": "CH2"},
        ]

        page.apply_config(config)

        channels = self._devices(page)["DP8B1519"]["channels"]
        self.assertTrue(channels["CH1"]["calibration"])
        self.assertTrue(channels["CH2"]["calibration"])
        self.assertEqual(
            page.read_drain_channels(),
            [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
        )
        self.assertEqual(
            page.build_fragment()["dut_config"]["drain_channel"],
            config["dut_config"]["drain_channel"],
        )

    def test_calibration_survives_a_card_wall_rebuild(self):
        page = self.make_page()
        host = self._quick_host(page)
        click_quick_control(host, "DP8B1519_CH1_calibration")
        self.app.processEvents()

        page.set_rack_slots({"DP8B1519": 4})
        page.apply_device_bindings(power_supply_bindings("DP8B1519"))

        channels = self._devices(page)["DP8B1519"]["channels"]
        self.assertTrue(channels["CH1"]["calibration"], "格位/绑定重建保留尚未提交的 Cal. 标记")
        self.assertTrue(channels["CH2"]["calibration"], "配置里已有漏极对应的标记也保留")
        self.assertEqual(
            page.read_efficiency_calibration_channels(),
            (("DP8B1519", "CH1"), ("DP8B1519", "CH2")),
        )
        self.assertEqual(
            page.read_drain_channels(),
            [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
            "重建后漏极集合与 Cal. 标记保持一致",
        )

    def test_calibration_resets_with_the_rest_of_the_power_page(self):
        page = self.make_page()
        host = self._quick_host(page)
        click_quick_control(host, "DP8B1519_CH1_calibration")
        self.app.processEvents()
        self.assertTrue(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["calibration"]
        )

        page.set_test_mode(True)
        page.enter()

        self.assertEqual(page.read_efficiency_calibration_channels(), ())

    def test_editing_a_card_value_writes_the_config_and_marks_dirty(self):
        page = self.make_page()

        page.binding.edit("DP8B1519", "CH1", "voltage", "7.5")

        channel = page.build_config()["instruments"]["power_supplies"][
            "DP8B1519"
        ]["channels"]["CH1"]
        self.assertEqual(channel["voltage"]["value"], 7.5)
        self.assertEqual(channel["voltage"]["protection"], 8.25)
        self.assertTrue(page.is_dirty())

    def test_typing_into_the_qml_card_writes_the_channel_config(self):
        page = self.make_page()
        page.binding.role("DP8B1519", "CH1", "dut")

        self._type_into(page, "DP8B1519_CH1_voltageInput", "12.5")

        channel = page.build_config()["instruments"]["power_supplies"][
            "DP8B1519"
        ]["channels"]["CH1"]
        self.assertEqual(channel["voltage"]["value"], 12.5)
        self.assertTrue(page.is_dirty())

    def test_roles_survive_leaving_and_reentering_the_page(self):
        page = self.make_page()
        page.binding.role("DP8B1519", "CH1", "off")
        self.assertEqual(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["mode"], "off"
        )

        page.hide()
        page.show()
        for _ in range(5):
            self.app.processEvents()

        devices = self._devices(page)["DP8B1519"]["channels"]
        self.assertEqual(devices["CH1"]["mode"], "off")
        self.assertEqual(devices["CH2"]["mode"], "dut")

    def test_read_only_or_morphing_page_does_not_toggle_from_the_card(self):
        page = self.make_page()
        host = self._quick_host(page)
        page.binding.role("DP8B1519", "CH1", "dut")

        page.set_read_only("1.0 配置只能查看")
        for _ in range(5):
            self.app.processEvents()
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_role").property("enabled")
        )
        self.assertFalse(page.state["editable"])
        click_quick_control(host, "DP8B1519_CH1_voltageProtection")
        self.app.processEvents()
        self.assertFalse(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["voltageProtection"]
        )

        page.set_read_only(None)
        for _ in range(5):
            self.app.processEvents()
        self.assertTrue(page.state["editable"])
        start = page.mapToGlobal(QPoint(240, 420))
        page.play_card_morph({"DP8B1519": QRect(start.x(), start.y(), 170, 80)})
        for _ in range(5):
            self.app.processEvents()
        self.assertFalse(page.state["editable"], "过渡中不接受卡面点击")
        click_quick_control(host, "DP8B1519_CH1_voltageProtection")
        self.app.processEvents()
        self.assertFalse(
            self._devices(page)["DP8B1519"]["channels"]["CH1"]["voltageProtection"]
        )
        page.finish_card_morph()
        self.assertTrue(page.state["editable"])

    def test_rack_slots_decide_the_cards_relative_positions(self):
        page = self.make_page()
        page.apply_device_bindings(power_supply_bindings("DP8B1519", "DP8B0885"))
        page.set_rack_slots({"DP8B1519": 0, "DP8B0885": 4})
        host = self._quick_host(page)
        for _ in range(10):
            self.app.processEvents()

        first = quick_control(host, "powerCard_DP8B1519").mapToScene(QPointF(0, 0))
        second = quick_control(host, "powerCard_DP8B0885").mapToScene(QPointF(0, 0))
        self.assertLess(first.x(), second.x())
        self.assertLess(first.y(), second.y())

    def test_the_card_morph_runs_between_the_rack_tiles_and_the_wall(self):
        page = self.make_page()
        host = self._quick_host(page)
        start = page.mapToGlobal(QPoint(240, 420))
        starts = {"DP8B1519": QRect(start.x(), start.y(), 170, 80)}

        self.assertTrue(page.play_card_morph(starts))
        for _ in range(5):
            self.app.processEvents()
        self.assertTrue(page.card_morph_running())
        request = host.rootObject().property("morphRequest")
        self.assertEqual(list(request["starts"]), ["DP8B1519"])

        page.finish_card_morph()

        self.assertFalse(page.card_morph_running())
        self.assertTrue(page.intro_visible(), "交接后标题与卡片墙重新显示")

    def test_a_read_only_document_disables_the_power_form_and_shows_the_reason(self):
        page = self.make_page()
        host = self._quick_host(page)

        page.set_read_only("1.0 配置只能查看，不能保存；请按当前模板重新创建配置")
        for _ in range(5):
            self.app.processEvents()

        notice = quick_control(host, "powerReadOnlyNotice")
        self.assertTrue(notice.property("visible"))
        self.assertIn("重新创建", notice.property("text"))
        self.assertFalse(page.state["editable"])
        self.assertFalse(
            quick_control(host, "DP8B1519_CH1_role").property("enabled")
        )

        page.set_read_only(None)
        for _ in range(5):
            self.app.processEvents()
        self.assertFalse(notice.property("visible"))
        self.assertTrue(page.state["editable"])

    def test_the_page_has_no_device_binding_box(self):
        """绑定只在上游“测试配置”页确认，电源页不再显示绑定状态框。"""
        page = self.make_page()
        self.assertFalse(hasattr(page, "binding_group"))
        self.assertFalse(hasattr(page, "binding_status_label"))

    def test_applying_bindings_refreshes_the_power_options(self):
        page = self.make_page()
        page.apply_device_bindings(power_supply_bindings("DP8B1519", "DP8B0885"))

        self.assertEqual(
            page.dut_power_plan_editor.routes(),
            (
                ("DP8B1519", "CH1"),
                ("DP8B1519", "CH2"),
                ("DP8B0885", "CH1"),
                ("DP8B0885", "CH2"),
            ),
            "计划候选是每台已绑定电源声明（或默认）的全部通道",
        )
        self.assertEqual(set(page.power_config_widgets), {"DP8B1519", "DP8B0885"})
        self.assertEqual(set(page.devices), {"DP8B1519", "DP8B0885"})

    def test_first_enter_keeps_newly_bound_supplies(self):
        """首次进入重置电源字段时不能把刚扫描到的绑定退回旧配置。"""
        page = self.make_page()
        page.apply_device_bindings(
            power_supply_bindings("DP8B1519", "DP8B0885", "DP8B1234")
        )

        page.enter()
        page.set_rack_slots({"DP8B1519": 0, "DP8B0885": 1, "DP8B1234": 2})

        self.assertEqual(
            list(page.supplies), ["DP8B1519", "DP8B0885", "DP8B1234"]
        )
        fragment = page.build_fragment()
        self.assertEqual(
            set(fragment["instruments"]["power_supplies"]),
            {"DP8B1519", "DP8B0885", "DP8B1234"},
            "提交片段也必须包含本次会话新绑定的电源",
        )

    def test_cards_show_each_supply_code_and_identity_tooltip(self):
        page = self.make_page(
            {
                "instruments": {
                    "power_supplies": {
                        "DP8B1519": {"model": "DP832A"},
                        "DP8B0885": {"model": "DP832A"},
                    }
                },
                "device_bindings": power_supply_bindings("DP8B1519", "DP8B0885"),
            }
        )
        host = self._quick_host(page)

        devices = self._devices(page)
        self.assertEqual(list(devices), ["DP8B1519", "DP8B0885"])
        self.assertEqual(set(page.power_config_widgets), {"DP8B1519", "DP8B0885"})
        self.assertIn("DP832A", devices["DP8B1519"]["identity"])
        self.assertIsNotNone(quick_control(host, "powerCard_DP8B1519"))
        self.assertIsNotNone(quick_control(host, "powerCard_DP8B0885"))

    # ---- 驱动模式 -----------------------------------------------------------

    def test_driver_power_plan_is_active_whenever_driver_mode_is_on(self):
        page = self.make_page(
            driver_mode={"enabled": True},
            power_supply_assignment={
                "driver_amplifier": {
                    "power_plan": plan(("DP8B1519", "CH1")),
                },
                "dut_amplifier": {
                    "power_plan": plan(("DP8B1519", "CH2")),
                },
            },
        )
        page.set_test_mode(True)
        self.assertTrue(page.driver_power_plan_editor.is_active)
        self.assertNotIn("power_source", page.build_config()["driver_mode"])

        page.set_test_mode(False)
        self.assertFalse(page.driver_power_plan_editor.is_active)

    def test_driver_mode_emits_change_signal(self):
        page = self.make_page()
        changes = []
        page.driver_mode_changed.connect(changes.append)

        page.set_test_mode(False)
        self.assertEqual(changes[-1], False)
        page.set_test_mode(True)
        self.assertEqual(changes[-1], True)

    def test_no_driver_mode_writes_an_empty_driver_plan(self):
        page = self.make_page(driver_mode={"enabled": True})

        page.set_test_mode(False)

        self.assertFalse(hasattr(page, "driver_power_plan_box"))
        self.assertEqual(
            page.driver_power_plan_editor.read_active_plan()["power_sequence"],
            [],
        )

    # ---- 片段提交与回填 -----------------------------------------------------

    def test_build_fragment_contains_only_the_power_fields(self):
        page = self.make_page()

        fragment = page.build_fragment()

        self.assertIn("instruments", fragment)
        self.assertIn("power_supply_assignment", fragment)
        self.assertIn("drain_channel", fragment.get("dut_config", {}))
        self.assertNotIn("test_frequencies", fragment)
        self.assertNotIn("signal_source", fragment)

    def test_merging_the_fragment_keeps_the_other_page_fields(self):
        base = {
            "test_frequencies": [9.9],
            "signal_source": {"start_power": -3.0},
            "power_supply_assignment": {
                "dut_amplifier": {"power_plan": plan()}
            },
            "dut_config": {"drain_channel": None},
        }
        page = self.make_page()

        merged = page.build_config(base)

        self.assertEqual(merged["test_frequencies"], [9.9])
        self.assertEqual(merged["signal_source"], {"start_power": -3.0})
        self.assertEqual(
            merged["dut_config"]["drain_channel"],
            {"supply_id": "DP8B1519", "channel": "CH2"},
        )
        self.assertEqual(
            merged["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH2"][
                "voltage"
            ]["value"],
            28.0,
        )

    def test_apply_config_backfills_channels_plan_and_drain(self):
        page = self.make_page({})

        page.apply_config(valid_config())

        self.assertEqual(
            page.power_config_widgets["DP8B1519"]["channels"]["CH2"]["voltage"].value(),
            28.0,
        )
        self.assertEqual(
            page.dut_power_plan_editor.read_plan(),
            plan(("DP8B1519", "CH1"), ("DP8B1519", "CH2")),
            "组默认间隔不再参与编辑，计划读回为 0.0",
        )
        self.assertEqual(
            page.read_drain_channels(),
            [{"supply_id": "DP8B1519", "channel": "CH2"}],
        )

    def test_apply_config_reports_invalid_payload(self):
        page = self.make_page()
        for payload in (None, ["not", "a", "mapping"], "text"):
            with self.subTest(payload=payload):
                with self.assertRaises(ConfigBackfillError):
                    page.apply_config(payload)

    def test_rebuild_keeps_uncommitted_channels_plan_and_drain(self):
        page = self.make_page(
            device_bindings=power_supply_bindings("DP8B1519", "DP8B0885"),
            power_supply_assignment={
                "driver_amplifier": {
                    "power_plan": plan(),
                },
                "dut_amplifier": {
                    "power_plan": plan(
                        ("DP8B0885", "CH2"), ("DP8B1519", "CH1"), delay=2.0
                    ),
                },
            },
            dut_config={
                "power_supply_count": 2,
                "drain_channel": {"supply_id": "DP8B0885", "channel": "CH2"},
            },
        )
        page.power_config_widgets["DP8B0885"]["channels"]["CH1"]["voltage"].setValue(12.5)
        expected_plan = page.dut_power_plan_editor.read_plan()
        expected_drain = page.read_drain_channels()

        page.apply_device_bindings(power_supply_bindings("DP8B1519", "DP8B0885"))

        self.assertEqual(
            page.power_config_widgets["DP8B0885"]["channels"]["CH1"]["voltage"].value(),
            12.5,
        )
        self.assertEqual(page.dut_power_plan_editor.read_plan(), expected_plan)
        self.assertEqual(page.read_drain_channels(), expected_drain)

    # ---- 计划候选 -----------------------------------------------------------

    def test_candidates_are_all_channels_of_the_bound_supplies(self):
        page = self.make_page(
            device_bindings=power_supply_bindings("DP8B1519", "DP8B0885"),
            dut_config={"power_supply_count": 2},
        )

        self.assertEqual(
            page.dut_power_plan_editor.routes(),
            (
                ("DP8B1519", "CH1"),
                ("DP8B1519", "CH2"),
                ("DP8B0885", "CH1"),
                ("DP8B0885", "CH2"),
            ),
        )
        self.assertEqual(
            page.driver_power_plan_editor.routes(),
            page.dut_power_plan_editor.routes(),
            "两个编辑器使用同一份候选，器件归属由勾在哪一组决定",
        )

    def test_a_plan_route_from_an_unbound_supply_stays_visible(self):
        """引用已失效的电源不能从计划里静默消失，交给正式校验报告。"""
        page = self.make_page(
            device_bindings=power_supply_bindings("DP8B0885"),
            power_supply_assignment={
                "dut_amplifier": {"power_plan": plan(("DP8B1519", "CH1"))}
            },
            dut_config={"power_supply_count": 1},
        )

        self.assertIn(("DP8B1519", "CH1"), page.dut_power_plan_editor.routes())
        self.assertEqual(
            page.build_config()["power_supply_assignment"]["dut_amplifier"][
                "power_plan"
            ]["power_sequence"],
            [{"supply_id": "DP8B1519", "channel": "CH1"}],
        )

    def test_newly_bound_supply_channels_become_candidates(self):
        page = self.make_page(
            device_bindings=power_supply_bindings("DP8B1519", "DP8B0885"),
            dut_config={"power_supply_count": 1},
        )

        self.assertEqual(
            page.dut_power_plan_editor.routes(),
            (
                ("DP8B1519", "CH1"),
                ("DP8B1519", "CH2"),
                ("DP8B0885", "CH1"),
                ("DP8B0885", "CH2"),
            ),
        )

    # ---- 漏极 ---------------------------------------------------------------

    def test_the_drain_selection_is_read_as_a_physical_route(self):
        page = self.make_page()

        self.assertEqual(
            page.read_drain_channels(),
            [{"supply_id": "DP8B1519", "channel": "CH2"}],
        )

    def test_an_invalid_existing_drain_is_preserved_for_validation(self):
        page = self.make_page(
            dut_config={
                "power_supply_count": 1,
                "drain_channel": {"supply_id": "DP8B9999", "channel": "CH1"},
            }
        )

        self.assertEqual(
            page.read_drain_channels(),
            [{"supply_id": "DP8B9999", "channel": "CH1"}],
            "不在当前电源集合里的漏极不能被静默清空",
        )

    # ---- 校验消息 -----------------------------------------------------------

    def test_validation_passes_for_a_complete_power_configuration(self):
        page = self.make_page()

        self.assertTrue(page.validate())

    def test_validation_reports_power_problems_through_the_page_signal(self):
        config = valid_config()
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "power_sequence"
        ][0]["supply_id"] = "DP8B9999"
        page = self.make_page(config)
        failures = []
        page.validation_failed.connect(failures.append)

        allowed = page.validate()

        self.assertFalse(allowed)
        self.assertTrue(failures)
        self.assertIn("电源", failures[0])

    def test_validation_does_not_report_parameter_errors_as_power_errors(self):
        """正式校验按页面归属拆分：测试参数的问题由测试配置页报告。"""
        config = valid_config()
        config["test_frequencies"] = []
        page = self.make_page(config)
        failures = []
        page.validation_failed.connect(failures.append)

        allowed = page.validate()

        self.assertTrue(allowed)
        self.assertEqual(failures, [])

    def test_validation_keeps_power_errors_when_parameter_errors_also_exist(self):
        """两页同时有问题时，电源页只报自己的那一段，不把频率错误混进来。"""
        config = valid_config()
        config["test_frequencies"] = []
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "power_sequence"
        ][0]["supply_id"] = "DP8B9999"
        page = self.make_page(config)
        failures = []
        page.validation_failed.connect(failures.append)

        allowed = page.validate()

        self.assertFalse(allowed)
        joined = "；".join(failures)
        self.assertIn("上电顺序引用了不存在的电源", joined)
        self.assertNotIn("必须是非空列表", joined)
        self.assertNotIn("测试频率", joined)

    # ---- dirty --------------------------------------------------------------

    def test_editing_a_channel_marks_the_page_dirty(self):
        page = self.make_page()
        self.assertFalse(page.is_dirty())

        page.power_config_widgets["DP8B1519"]["channels"]["CH1"]["voltage"].setValue(5.0)

        self.assertTrue(page.is_dirty())
        page.mark_clean()
        self.assertFalse(page.is_dirty())

    def test_every_channel_parameter_edit_notifies_the_shared_session(self):
        """电压/电流与两个保护开关都算电源片段变化，统一会话才能汇总 dirty。"""
        page = self.make_page()
        changes = []
        page.fragment_changed.connect(lambda: changes.append(True))

        for key, value in (("voltage", "5"), ("current", "0.7")):
            with self.subTest(key=key):
                before = len(changes)
                page.binding.edit("DP8B1519", "CH1", key, value)
                self.assertEqual(len(changes), before + 1)

        for kind in ("voltage", "current"):
            with self.subTest(kind=kind):
                before = len(changes)
                current = self._devices(page)["DP8B1519"]["channels"]["CH1"][
                    kind + "Protection"
                ]
                page.binding.toggle("DP8B1519", "CH1", kind, not current)
                self.assertEqual(len(changes), before + 1)

    def test_protection_threshold_is_derived_from_the_work_value(self):
        """用户只勾选是否启用保护，阈值自动取设定值的 110%。"""
        page = self.make_page()
        page.binding.edit("DP8B1519", "CH1", "voltage", "10")
        page.binding.edit("DP8B1519", "CH1", "current", "1")
        page.binding.toggle("DP8B1519", "CH1", "voltage", True)
        page.binding.toggle("DP8B1519", "CH1", "current", False)

        channel = page.build_config()["instruments"]["power_supplies"][
            "DP8B1519"
        ]["channels"]["CH1"]

        self.assertEqual(channel["voltage"]["protection"], 11.0)
        self.assertTrue(channel["voltage"]["protection_enabled"])
        self.assertEqual(channel["current"]["protection"], 1.1)
        self.assertFalse(channel["current"]["protection_enabled"])

    def test_channel_controls_have_no_protection_value_boxes(self):
        page = self.make_page()
        controls = self._channel(page, "CH1")

        self.assertEqual(
            set(controls),
            {
                "voltage",
                "current",
                "power_on_delay",
                "voltage_protection_enabled",
                "current_protection_enabled",
            },
        )
        self.assertNotIn("voltage_protection", controls)
        self.assertNotIn("current_protection", controls)

    def test_backfill_does_not_report_a_user_edit(self):
        page = self.make_page()
        changes = []
        page.fragment_changed.connect(lambda: changes.append(True))

        page.apply_config(valid_config())

        self.assertEqual(changes, [])
        self.assertFalse(page.is_dirty())

    def test_driver_mode_switch_keeps_unsaved_power_changes_dirty(self):
        """模式切换只更新派生状态；干净基线由共享会话在加载/保存时重置。"""
        page = self.make_page()
        page.power_config_widgets["DP8B1519"]["channels"]["CH1"]["voltage"].setValue(5.0)
        self.assertTrue(page.is_dirty())

        page.set_test_mode(True)
        page.set_test_mode(False)

        self.assertTrue(page.is_dirty(), "切换模式不能把未保存的电源修改变成已保存")


if __name__ == "__main__":
    unittest.main()
