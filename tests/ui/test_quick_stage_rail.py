import os
import tempfile
import unittest
from contextlib import chdir

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject, QPointF, Qt, Signal  # noqa: E402
from PySide6.QtGui import QColor, QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QHBoxLayout, QPushButton, QSizePolicy, QWidget  # noqa: E402

from presentation.qt.measurement_stage import MEASUREMENT_STAGES, StageState  # noqa: E402
from presentation.qt.quick.stage_rail_adapter import StageRailAdapter, stage_rail_theme  # noqa: E402
from tests.support.qml_test_host import QmlTestHost  # noqa: E402
from presentation.qt.theme import MOTION_STAGE_MS, TOKENS  # noqa: E402
from tests.support.qt_cleanup import destroy_widgets  # noqa: E402
from tests.support.quick_stage_rail import (  # noqa: E402
    click_stage, completion_running, pulse_running, stage_button, stage_buttons,
    wait_for_quick,
)




class RailHost(QmlTestHost):
    """Test-only mount around the shared StageRailAdapter and StageRail.qml."""

    stage_selected = Signal(str)

    def __init__(self, stages=MEASUREMENT_STAGES, parent=None):
        super().__init__(parent)
        self.adapter = StageRailAdapter(stages, self)
        self.adapter.set_host_enabled(self.isEnabled())
        self.adapter.stage_selected.connect(self.stage_selected)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.load_component("StageRail.qml", {
            "adapter": self.adapter, "theme": stage_rail_theme(),
        })
        root = self.rootObject()
        if root is None:
            errors = "\n".join(error.toString() for error in self.errors())
            raise RuntimeError(f"无法加载测量工作台 QML 阶段条：{errors}")
        root.implicitWidthChanged.connect(self._sync_size_constraints)
        root.implicitHeightChanged.connect(self._sync_size_constraints)
        self._sync_size_constraints()

    def _sync_size_constraints(self):
        from math import ceil
        root = self.rootObject()
        self.setMinimumWidth(ceil(root.implicitWidth()))
        self.setFixedHeight(ceil(root.implicitHeight()))

    def current_key(self):
        return self.adapter.current_key()

    def state_for(self, key):
        return self.adapter.item(key).run_state

    def display_state_for(self, key):
        return self.state_for(key) if self.is_stage_enabled(key) else StageState.DISABLED

    def participates_in_run(self, key):
        return self.adapter.item(key).measurable

    def summary_for(self, key):
        return self.adapter.item(key).summary_text

    def is_stage_enabled(self, key):
        return self.adapter.item(key).stage_enabled and self.adapter.hostEnabled

    def animations_enabled(self):
        return self.adapter.animations_enabled()

    def set_current(self, key):
        self.adapter.set_current(key)

    def set_state(self, key, state):
        self.adapter.set_state(key, state)

    def set_summary(self, key, text):
        self.adapter.set_summary(key, text)

    def set_stage_enabled(self, key, enabled):
        self.adapter.set_stage_enabled(key, enabled)

    def set_animations_enabled(self, enabled):
        self.adapter.set_animations_enabled(enabled)

    def showEvent(self, event):
        super().showEvent(event)
        self.adapter.set_host_visible(True)

    def hideEvent(self, event):
        self.adapter.set_host_visible(False)
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            self.adapter.set_host_enabled(self.isEnabled())


class StageRailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            self.rail = RailHost()
        self.addCleanup(destroy_widgets, self.rail)
        self.rail.resize(720, 52)
        self.rail.show()
        self.app.processEvents()
        self.root = self.rail.rootObject()
        self.indicator = self.root.findChild(QObject, "stageIndicator")

    def test_clicks_only_request_navigation_and_read_only_stage_has_no_status(self):
        self.rail.set_current("cable_loss")
        requests = []
        self.rail.stage_selected.connect(requests.append)
        self.rail.set_stage_enabled("driver_mapping", False)
        click_stage(self.rail, "driver_mapping")
        click_stage(self.rail, "visualization")

        buttons = stage_buttons(self.rail)
        self.assertEqual([item.property("text") for item in buttons], [
            stage.title for stage in MEASUREMENT_STAGES
        ])
        self.assertEqual(requests, ["visualization"])
        self.assertTrue(buttons[0].property("selected"))
        self.assertFalse(buttons[3].property("selected"))
        self.assertFalse(buttons[1].property("enabled"))
        self.assertEqual(buttons[1].property("statusText"), "未启用")
        self.assertFalse(buttons[3].findChild(QObject, "stageStatus").property("visible"))
        with self.assertRaises(ValueError):
            self.rail.set_state("visualization", StageState.ACTIVE)

    def test_keyboard_focus_skips_disabled_stage_and_activates_once_per_key(self):
        self.rail.set_stage_enabled("driver_mapping", False)
        cable = stage_button(self.rail, "cable_loss")
        amplifier = stage_button(self.rail, "amplifier")
        self.rail.setFocus()
        cable.forceActiveFocus(Qt.FocusReason.TabFocusReason)
        requests = []
        self.rail.stage_selected.connect(requests.append)

        QTest.keyClick(self.rail, Qt.Key.Key_Tab)
        self.assertIs(self.rail.quickWindow().activeFocusItem(), amplifier)
        self.assertTrue(amplifier.property("visualFocus"))
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            QTest.keyClick(self.rail, key)
        self.assertEqual(requests, ["amplifier"] * 3)

    def test_tab_traverses_between_widgets_and_quick_buttons_in_both_directions(self):
        parent = QWidget()
        self.addCleanup(destroy_widgets, parent)
        layout = QHBoxLayout(parent)
        previous = QPushButton("Previous", parent)
        rail = RailHost(parent=parent)
        following = QPushButton("Following", parent)
        for widget in (previous, rail, following):
            layout.addWidget(widget)
        rail.set_stage_enabled("driver_mapping", False)
        parent.show()
        previous.setFocus()
        self.app.processEvents()

        QTest.keyClick(previous, Qt.Key.Key_Tab)
        self.assertIs(self.app.focusWidget(), rail)
        for key in ("cable_loss", "amplifier", "visualization"):
            self.assertIs(rail.quickWindow().activeFocusItem(), stage_button(rail, key))
            QTest.keyClick(rail, Qt.Key.Key_Tab)
        self.assertIs(self.app.focusWidget(), following)

        QTest.keyClick(following, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
        self.assertIs(self.app.focusWidget(), rail)
        for key in ("visualization", "amplifier", "cable_loss"):
            self.assertIs(rail.quickWindow().activeFocusItem(), stage_button(rail, key))
            QTest.keyClick(rail, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
        self.assertIs(self.app.focusWidget(), previous)

    def test_state_names_and_marks_remain_distinct_without_motion(self):
        self.rail.set_current("cable_loss")
        self.rail.set_animations_enabled(False)
        cable = stage_button(self.rail, "cable_loss")
        mark = cable.findChild(QObject, "stageStatus")
        seen = set()
        for state in (StageState.ACTIVE, StageState.COMPLETED, StageState.STOPPED, StageState.FAILED):
            self.rail.set_state("cable_loss", state)
            self.assertEqual(cable.property("displayState"), state.value)
            seen.add((cable.property("statusText"), mark.property("text"), mark.property("color").name()))
        self.rail.set_stage_enabled("cable_loss", False)
        seen.add((cable.property("statusText"), mark.property("text"), mark.property("color").name()))
        self.assertEqual(len(seen), 5)
        self.rail.set_stage_enabled("cable_loss", True)
        self.assertEqual(cable.property("displayState"), "failed")

    def test_disabling_or_hiding_motion_lands_immediately_and_does_not_replay_completion(self):
        self.rail.set_current("cable_loss")
        self.rail.set_state("cable_loss", StageState.ACTIVE)
        self.assertTrue(pulse_running(self.rail))
        self.rail.set_state("cable_loss", StageState.COMPLETED)
        self.assertTrue(completion_running(self.rail, "cable_loss"))
        self.rail.set_current("amplifier")
        self.assertNotEqual(self.indicator.property("offset"), 0)

        self.rail.set_animations_enabled(False)
        self.assertEqual(self.indicator.property("offset"), 0)
        self.assertFalse(completion_running(self.rail, "cable_loss"))
        self.rail.set_animations_enabled(True)
        self.assertFalse(completion_running(self.rail, "cable_loss"))
        self.rail.set_state("amplifier", StageState.ACTIVE)
        self.rail.set_current("visualization")
        self.rail.hide()
        self.assertFalse(pulse_running(self.rail))
        self.assertEqual(self.indicator.property("offset"), 0)
        self.rail.set_state("amplifier", StageState.COMPLETED)
        self.rail.show()
        self.assertFalse(completion_running(self.rail, "amplifier"))

    def test_theme_and_spacing_control_the_rendered_rail(self):
        self.rail.set_current("cable_loss")
        self.assertEqual(self.indicator.property("color"), QColor(TOKENS["primary_soft"]))
        slide = self.indicator.findChild(QObject, "stageSlide")
        self.assertEqual(slide.property("duration"), MOTION_STAGE_MS)

        trial_theme = stage_rail_theme()
        trial_theme["primary_soft"] = TOKENS["success_soft"]
        trial_theme["slideMs"] = 240
        self.root.setProperty("theme", trial_theme)
        self.root.setProperty("stageGap", 12)
        self.assertEqual(self.indicator.property("color"), QColor(TOKENS["success_soft"]))
        self.assertEqual(slide.property("duration"), 240)
        first, second, *_ = stage_buttons(self.rail)
        self.assertTrue(wait_for_quick(lambda: abs(second.x() - first.x() - first.width() - 12) < 1))
        self.assertFalse(self.rail.grabFramebuffer().isNull())

    def test_parent_disabling_blocks_navigation_and_motion_but_keeps_run_state(self):
        parent = QWidget()
        self.addCleanup(destroy_widgets, parent)
        rail = RailHost(parent=parent)
        rail.set_stage_enabled("driver_mapping", False)
        rail.set_current("cable_loss")
        rail.set_state("cable_loss", StageState.ACTIVE)
        parent.show()
        self.app.processEvents()
        self.assertTrue(pulse_running(rail))
        requests = []
        rail.stage_selected.connect(requests.append)

        parent.setEnabled(False)
        cable = stage_button(rail, "cable_loss")
        visualization = stage_button(rail, "visualization")
        self.assertFalse(cable.property("enabled"))
        self.assertFalse(visualization.findChild(QObject, "stageStatus").property("visible"))
        self.assertFalse(pulse_running(rail))
        rail.adapter.requestStage("cable_loss")
        click_stage(rail, "cable_loss")
        self.assertEqual(requests, [])

        parent.setEnabled(True)
        self.assertTrue(cable.property("enabled"))
        self.assertEqual(cable.property("displayState"), "active")
        self.assertTrue(pulse_running(rail))
        self.assertFalse(stage_button(rail, "driver_mapping").property("enabled"))
        click_stage(rail, "cable_loss")
        self.assertEqual(requests, ["cable_loss"])

    def test_minimum_width_updates_in_parent_layout_and_elided_summary_has_tooltip(self):
        parent = QWidget()
        self.addCleanup(destroy_widgets, parent)
        layout = QHBoxLayout(parent)
        layout.setContentsMargins(0, 0, 0, 0)
        rail = RailHost(parent=parent)
        layout.addWidget(rail)
        parent.show()
        parent.resize(536, 52)
        self.assertTrue(wait_for_quick(lambda: rail.width() == 536))
        rail.rootObject().setProperty("stageGap", 12)
        self.assertTrue(wait_for_quick(lambda: parent.minimumWidth() == 548 and rail.width() == 548))

        rail.set_current("cable_loss")
        summary = "完整摘要：线损测量频点统计，包含所有已显示频点"
        rail.set_summary("cable_loss", summary)
        button = stage_button(rail, "cable_loss")
        detail = button.findChild(QObject, "stageDetail")
        tooltip = button.findChild(QObject, "stageTooltip")
        self.assertTrue(wait_for_quick(lambda: detail.property("truncated")))
        # QTest.mouseMove can move the real desktop cursor on Windows.
        pos = QPointF(35, 24)
        self.app.sendEvent(rail, QMouseEvent(
            QEvent.Type.MouseMove, pos, rail.mapToGlobal(pos),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        ))
        self.assertTrue(wait_for_quick(lambda: tooltip.property("opened")))
        self.assertIn(summary, tooltip.property("text"))
