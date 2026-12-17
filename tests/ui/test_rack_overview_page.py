"""仪器排布 QML 宿主：摆位规则、QML 交互、只读门禁与动画覆盖。

原 Widgets 排布页已随 H9a 退役；场景绘制继续由 ``rack_paint`` 门禁
（``test_rack_paint``）保护，本组用例验证 QML 宿主与 ``quick/rack.py`` 的绑定：
点选/拖放/键盘落位、占用交换与托盘退回、只读拒绝、卡片入口重建和入场/下一步淡出。
"""

import os
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from presentation.qt.quick.host import QuickHost
from presentation.qt.rack_overview_host import RackOverviewHost
from presentation.qt.rack_paint import RackCardEntry
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import click_quick_control, quick_control


def _front() -> QPixmap:
    pixmap = QPixmap(190, 252)
    pixmap.fill(QColor("#FFFFFF"))
    return pixmap


def _entries(power_codes=("DP8B1519", "DP8B0885"), *, sides=True, offset=0):
    entries = [
        RackCardEntry(
            "power_supply",
            code,
            _front(),
            QRect(120 + index * 40 + offset, 120 + offset, 190, 252),
        )
        for index, code in enumerate(power_codes)
    ]
    if sides:
        entries.append(
            RackCardEntry(
                "signal_generator",
                "5462",
                _front(),
                QRect(120 + offset, 420 + offset, 190, 252),
            )
        )
        entries.append(
            RackCardEntry(
                "spectrum_analyzer",
                "QZNI0866",
                _front(),
                QRect(900 + offset, 420 + offset, 190, 252),
            )
        )
    return entries


def _pump(app, count=8):
    for _ in range(count):
        app.processEvents()


class RackOverviewHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _host(self, editable=None, *, show=True):
        host = RackOverviewHost(editable=editable)
        host.resize(1180, 760)
        if show:
            host.show()
        _pump(self.app)
        self.addCleanup(destroy_widgets, host)
        quick = host.findChild(QuickHost)
        self.assertIsNotNone(quick)
        self.assertEqual(quick.status(), QuickHost.Status.Ready, quick.errors())
        return host, quick

    # ---- 动画与门禁 -------------------------------------------------------

    def test_enter_starts_the_transition_and_disables_next(self):
        host, quick = self._host()
        host.enter(_entries())
        _pump(self.app)
        self.assertTrue(host.transition_running())
        self.assertFalse(quick_control(quick, "rackNext").isEnabled())

        host.finish_transition()
        _pump(self.app)
        self.assertFalse(host.transition_running())
        self.assertFalse(quick_control(quick, "rackNext").isEnabled())

    def test_no_power_supplies_allows_next_after_the_transition(self):
        host, quick = self._host()
        host.enter(_entries(power_codes=()))
        emitted = []
        host.next_requested.connect(lambda: emitted.append(True))
        host.request_next()
        self.assertEqual(emitted, [], "入场动画结束前不能推进")
        host.finish_transition()
        _pump(self.app)
        self.assertTrue(host.all_supplies_placed())
        self.assertTrue(quick_control(quick, "rackNext").isEnabled())
        host.request_next()
        self.assertEqual(emitted, [True])

    def test_every_power_supply_must_be_placed_before_next(self):
        host, quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        _pump(self.app)
        supplies = host.power_supply_ids()
        self.assertEqual(len(supplies), 2)

        host.place_supply(supplies[0], 0)
        _pump(self.app)
        self.assertFalse(host.state["ready"])
        self.assertFalse(quick_control(quick, "rackNext").isEnabled())

        host.place_supply(supplies[1], 4)
        _pump(self.app)
        self.assertTrue(host.all_supplies_placed())
        self.assertTrue(quick_control(quick, "rackNext").isEnabled())

        host.unplace_supply(supplies[0])
        _pump(self.app)
        self.assertFalse(quick_control(quick, "rackNext").isEnabled())

    def test_entering_again_resets_the_rack(self):
        host, _quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        supply = host.power_supply_ids()[0]
        host.place_supply(supply, 3)

        host.enter(_entries(offset=20))
        host.finish_transition()
        self.assertEqual(host.slot_assignments(), {})
        self.assertFalse(host.all_supplies_placed())

    def test_animated_enter_can_be_skipped_for_a_loaded_configuration(self):
        host, quick = self._host()
        host.enter(_entries(), animate=False)
        _pump(self.app)
        self.assertFalse(host.transition_running())
        self.assertFalse(quick_control(quick, "rackNext").isEnabled())
        host.set_slot_assignments({"DP8B1519": 4, "DP8B0885": 7})
        _pump(self.app)
        self.assertTrue(quick_control(quick, "rackNext").isEnabled())

    def test_set_slot_assignments_filters_unknown_and_invalid_entries(self):
        host, quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        host.set_slot_assignments({"UNKNOWN": 0, "DP8B1519": 99, "DP8B0885": 3})
        self.assertEqual(host.slot_assignments(), {"DP8B0885": 3})
        self.assertFalse(quick_control(quick, "rackNext").isEnabled())

        host.set_slot_assignments({"DP8B1519": 2, "DP8B0885": 2})
        self.assertEqual(host.slot_assignments(), {"DP8B1519": 2})

    def test_configuration_entries_rebuild_the_same_instrument_roles(self):
        config = {
            "instruments": {
                "signal_generator": {"model": "SMW200A", "address": "sim::sg"},
                "spectrum_analyzer": {"model": "4082F", "address": "sim::sa"},
                "power_supplies": {
                    "PS1": {"model": "DP832A", "address": "sim::ps1"},
                    "PS2": {"model": "DP832A", "address": "sim::ps2"},
                },
            },
            "device_bindings": {
                "signal_generator": {"visa_address": "sim::sg", "source": "scan"},
                "spectrum_analyzer": {"visa_address": "sim::sa", "source": "scan"},
                "power_supplies": {
                    "PS1": {"visa_address": "sim::ps1", "source": "scan"},
                    "PS2": {"visa_address": "sim::ps2", "source": "scan"},
                },
            },
        }
        entries = RackOverviewHost.entries_from_configuration(config)
        self.assertEqual(
            [entry.role_key for entry in entries],
            ["signal_generator", "spectrum_analyzer", "power_supply", "power_supply"],
        )
        self.assertEqual([entry.code for entry in entries[2:]], ["PS1", "PS2"])
        self.assertTrue(all(not entry.front.isNull() for entry in entries))

    # ---- 摆位规则 ---------------------------------------------------------

    def test_placing_on_an_occupied_slot_swaps_the_two_supplies(self):
        host, _quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        first, second = host.power_supply_ids()
        host.place_supply(first, 0)
        host.place_supply(second, 1)
        host.place_supply(first, 1)
        self.assertEqual(host.slot_of(first), 1)
        self.assertEqual(host.slot_of(second), 0)

    def test_placing_on_an_occupied_slot_from_the_tray_returns_the_occupant(self):
        host, _quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        first, second = host.power_supply_ids()
        host.place_supply(first, 4)
        host.place_supply(second, 4)
        self.assertEqual(host.slot_of(second), 4)
        self.assertIsNone(host.slot_of(first))

    def test_drop_supply_accepts_slot_and_tray_targets(self):
        host, _quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        supply = host.power_supply_ids()[0]
        self.assertTrue(host.drop_supply(supply, 7))
        self.assertEqual(host.slot_of(supply), 7)
        self.assertTrue(host.drop_supply(supply, -1))
        self.assertIsNone(host.slot_of(supply))
        self.assertFalse(host.drop_supply(supply, None))

    def test_place_rejects_unknown_supply_and_out_of_range_slot(self):
        host, _quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        supply = host.power_supply_ids()[0]
        with self.assertRaises(ValueError):
            host.place_supply("NOT-A-SUPPLY", 0)
        with self.assertRaises(ValueError):
            host.place_supply(supply, 9)
        with self.assertRaises(ValueError):
            host.place_supply(supply, -1)

    def test_no_driver_mode_drops_the_driver_from_the_chain(self):
        host, quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        _pump(self.app)
        self.assertTrue(host.state["driver"])
        self.assertTrue(quick_control(quick, "rackDriver").isVisible())
        self.assertEqual(quick_control(quick, "rackDut").property("label"), "DUT")

        host.enter(_entries(), driver_enabled=False)
        host.finish_transition()
        _pump(self.app)
        self.assertFalse(host.state["driver"])
        self.assertFalse(quick_control(quick, "rackDriver").isVisible())
        self.assertEqual(quick_control(quick, "rackDut").property("label"), "DUT")

    # ---- 点击、拖放、键盘与只读 -------------------------------------------

    def test_qml_click_and_keyboard_place_and_return_supplies(self):
        host, quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        _pump(self.app)

        click_quick_control(quick, "tray_DP8B1519")
        click_quick_control(quick, "rackSlot4")
        _pump(self.app)
        self.assertEqual(host.slot_assignments(), {"DP8B1519": 4})

        click_quick_control(quick, "slot_DP8B1519")
        click_quick_control(quick, "rackEmptyTray")
        _pump(self.app)
        self.assertEqual(host.slot_assignments(), {})

        quick_control(quick, "tray_DP8B0885").forceActiveFocus()
        QTest.keyClick(quick, Qt.Key.Key_Space)
        _pump(self.app)
        self.assertEqual(host.state["selected"], "DP8B0885")
        quick_control(quick, "rackSlot6").forceActiveFocus()
        QTest.keyClick(quick, Qt.Key.Key_Return)
        _pump(self.app)
        self.assertEqual(host.slot_assignments(), {"DP8B0885": 6})

    def test_qml_drag_places_a_supply_in_a_slot(self):
        host, quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        _pump(self.app)
        source = quick_control(quick, "tray_DP8B1519")
        target = quick_control(quick, "rackSlot4")
        start = source.mapToScene(QPointF(source.width() / 2, source.height() / 2)).toPoint()
        end = target.mapToScene(QPointF(target.width() / 2, target.height() / 2)).toPoint()
        QTest.mousePress(quick, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(quick, (start + end) / 2)
        QTest.mouseMove(quick, end)
        QTest.mouseRelease(quick, Qt.MouseButton.LeftButton, pos=end)
        _pump(self.app)
        self.assertEqual(host.slot_assignments(), {"DP8B1519": 4})

    def test_read_only_blocks_rack_changes_but_allows_navigation(self):
        editable = [True]
        host, quick = self._host(editable=lambda: editable[0])
        host.enter(_entries())
        host.finish_transition()
        _pump(self.app)
        host.place_supply("DP8B1519", 4)
        self.assertEqual(host.slot_assignments(), {"DP8B1519": 4})

        editable[0] = False
        host.refresh()
        _pump(self.app)
        self.assertFalse(host.state["editable"])
        self.assertFalse(quick_control(quick, "slot_DP8B1519").isEnabled())
        self.assertFalse(quick_control(quick, "tray_DP8B0885").isEnabled())
        host.place_supply("DP8B1519", 8)
        host.unplace_supply("DP8B1519")
        self.assertEqual(host.slot_assignments(), {"DP8B1519": 4})

        next_events = []
        back_events = []
        host.next_requested.connect(lambda: next_events.append(True))
        host.back_requested.connect(lambda: back_events.append(True))
        self.assertTrue(quick_control(quick, "rackNext").isEnabled())
        click_quick_control(quick, "rackNext")
        deadline = time.monotonic() + 1.5
        while not next_events and time.monotonic() < deadline:
            QTest.qWait(20)
            self.app.processEvents()
        self.assertEqual(next_events, [True])
        click_quick_control(quick, "rackBack")
        _pump(self.app)
        self.assertTrue(host.transition_running())
        host.finish_transition()
        _pump(self.app)
        self.assertEqual(back_events, [True])

    def test_next_request_requires_all_supplies_and_back_emits(self):
        host, _quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        next_events, back_events = [], []
        host.next_requested.connect(lambda: next_events.append(True))
        host.back_requested.connect(lambda: back_events.append(True))
        host.request_next()
        self.assertEqual(next_events, [])
        for index, supply in enumerate(host.power_supply_ids()):
            host.place_supply(supply, index)
        host.request_next()
        self.assertEqual(next_events, [True])
        host.request_back()
        self.assertTrue(host.transition_running())
        self.assertEqual(back_events, [])
        host.finish_transition()
        self.assertEqual(back_events, [True])

    def test_back_during_entry_settles_and_returns(self):
        host, quick = self._host()
        host.enter(_entries())
        _pump(self.app)
        root = quick.rootObject()
        self.assertTrue(root.property("hostEntryFlight"))
        back_events = []
        host.back_requested.connect(lambda: back_events.append(True))
        click_quick_control(quick, "rackBack")
        _pump(self.app)
        self.assertFalse(root.property("hostEntryFlight"), "返程前先落定被中断的入场动画")
        self.assertTrue(root.property("returning"))
        self.assertTrue(host.transition_running())
        self.assertEqual(back_events, [], "返程动画结束前不能切回选择页")
        host.finish_transition()
        _pump(self.app)
        self.assertFalse(root.property("returning"))
        self.assertEqual(back_events, [True])

    def test_return_animation_runs_before_back_requested_and_can_be_disabled(self):
        host, quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        _pump(self.app)
        back_events = []
        host.back_requested.connect(lambda: back_events.append(True))
        click_quick_control(quick, "rackBack")
        _pump(self.app)
        root = quick.rootObject()
        self.assertTrue(root.property("returning"))
        self.assertTrue(host.transition_running())
        self.assertEqual(back_events, [], "返程动画结束前不能切回选择页")
        deadline = time.monotonic() + 1.5
        while not back_events and time.monotonic() < deadline:
            QTest.qWait(20)
            self.app.processEvents()
        self.assertEqual(back_events, [True])
        self.assertFalse(root.property("returning"))

        root.setProperty("motionEnabled", False)
        host.enter(_entries(offset=10))
        host.finish_transition()
        _pump(self.app)
        click_quick_control(quick, "rackBack")
        _pump(self.app)
        self.assertFalse(root.property("returning"))
        self.assertEqual(back_events, [True, True], "关闭动效后返回应立即发出信号")

    def test_qml_finish_fade_waits_before_requesting_next(self):
        host, quick = self._host()
        host.enter(_entries())
        host.finish_transition()
        _pump(self.app)
        for index, supply in enumerate(host.power_supply_ids()):
            host.place_supply(supply, index)
        _pump(self.app)
        emitted = []
        host.next_requested.connect(lambda: emitted.append(True))
        click_quick_control(quick, "rackNext")
        _pump(self.app)
        root = quick.rootObject()
        self.assertTrue(root.property("leavingNext"))
        self.assertEqual(emitted, [], "淡出动画结束前不能切页")
        deadline = time.monotonic() + 1.5
        while not emitted and time.monotonic() < deadline:
            QTest.qWait(20)
            self.app.processEvents()
        self.assertEqual(emitted, [True])
        self.assertFalse(root.property("leavingNext"))


if __name__ == "__main__":
    unittest.main()
