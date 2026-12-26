"""测量页面公共按钮状态绑定测试（GUI 重构步骤 10，不需要 QApplication）。

三个测量页面共享的“测量状态 -> 开始/停止按钮可用性”映射在这里
验证；页面自己的接线图、日志、归档与结果展示仍由各自的页面测试覆盖。本模块不启动
Qt，也不连接 controller signal。
"""

import ast
import unittest
from pathlib import Path

from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_controls import (
    MeasurementAction,
    MeasurementControlAvailability,
    MeasurementControlPresenter,
    set_auxiliary_inputs_enabled,
    state_is_active,
)
from presentation.qt.measurement_state import (
    MeasurementKind,
    MeasurementStatus,
    MeasurementViewState,
)

ROOT = Path(__file__).resolve().parents[2]
QT_ROOT = ROOT / "presentation" / "qt"
CONTROLS_SOURCE = QT_ROOT / "measurement_controls.py"


class _Sink:
    """记录最后一次可用性的按钮替身。"""

    def __init__(self):
        self.enabled = None
        self.writes = []

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)
        self.writes.append(self.enabled)


def _controller_state(kind, status=MeasurementStatus.RUNNING):
    view = MeasurementViewState(kind).prepare()
    if status is MeasurementStatus.RUNNING:
        view = view.run()
    elif status is MeasurementStatus.WAITING_FOR_CONTINUE:
        view = view.run().wait_for_continue("请重新接线")
    elif status is MeasurementStatus.CANCELLED:
        view = view.run().stop("用户停止")
    return ControllerState(kind, view.status, view)


def _presenter(kind, actions):
    return MeasurementControlPresenter(kind, actions)


class MeasurementControlAvailabilityTests(unittest.TestCase):
    def test_idle_enables_only_start_among_declared_actions(self):
        availability = MeasurementControlAvailability(
            frozenset({MeasurementAction.START})
        )
        self.assertTrue(availability.is_enabled(MeasurementAction.START))
        self.assertFalse(availability.is_enabled(MeasurementAction.STOP))

    def test_availability_normalizes_and_rejects_bad_actions(self):
        availability = MeasurementControlAvailability([MeasurementAction.START])
        self.assertIsInstance(availability.enabled, frozenset)
        with self.assertRaises(TypeError):
            availability.is_enabled("start")
        with self.assertRaises(TypeError):
            MeasurementControlAvailability({"start"})


class MeasurementControlPresenterTests(unittest.TestCase):
    def setUp(self):
        self.start = _Sink()
        self.stop = _Sink()
        self.presenter = _presenter(
            MeasurementKind.CABLE_LOSS,
            {
                MeasurementAction.START: self.start,
                MeasurementAction.STOP: self.stop,
            },
        )

    def test_show_idle_enables_start_and_disables_other_actions(self):
        self.presenter.show_idle()

        self.assertTrue(self.start.enabled)
        self.assertFalse(self.stop.enabled)

    def test_active_measurement_of_this_page_disables_start(self):
        availability = self.presenter.apply(
            _controller_state(MeasurementKind.CABLE_LOSS)
        )

        self.assertFalse(self.start.enabled)
        self.assertTrue(self.stop.enabled)
        self.assertEqual(
            availability.enabled,
            frozenset(
                {
                    MeasurementAction.STOP,
                }
            ),
        )

    def test_measurement_of_another_page_keeps_this_page_idle(self):
        self.presenter.apply(_controller_state(MeasurementKind.AMPLIFIER))

        self.assertTrue(self.start.enabled)
        self.assertFalse(self.stop.enabled)

    def test_terminal_state_restores_the_idle_buttons(self):
        self.presenter.apply(_controller_state(MeasurementKind.CABLE_LOSS))
        self.presenter.apply(
            _controller_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.CANCELLED)
        )

        self.assertTrue(self.start.enabled)
        self.assertFalse(self.stop.enabled)

    def test_view_state_without_is_active_is_accepted(self):
        running = MeasurementViewState(MeasurementKind.CABLE_LOSS).prepare().run()

        availability = self.presenter.availability(running)

        self.assertNotIn(MeasurementAction.START, availability.enabled)
        self.assertIn(MeasurementAction.STOP, availability.enabled)

    def test_explicit_activity_flag_is_honoured_over_the_status(self):
        state = type(
            "State",
            (),
            {
                "kind": MeasurementKind.CABLE_LOSS,
                "status": MeasurementStatus.RUNNING,
                "is_active": False,
            },
        )()

        availability = self.presenter.availability(state)

        self.assertIn(MeasurementAction.START, availability.enabled)
        self.assertNotIn(MeasurementAction.STOP, availability.enabled)

    def test_non_boolean_activity_flag_is_a_contract_error(self):
        for value in ("false", 0, 1, None, []):
            with self.subTest(value=value):
                state = type(
                    "State",
                    (),
                    {
                        "kind": MeasurementKind.CABLE_LOSS,
                        "status": MeasurementStatus.RUNNING,
                        "is_active": value,
                    },
                )()
                with self.assertRaises(TypeError):
                    self.presenter.availability(state)

    def test_actions_the_page_does_not_declare_are_not_written(self):
        stop_only = _Sink()
        start_only = _Sink()
        presenter = _presenter(
            MeasurementKind.AMPLIFIER,
            {
                MeasurementAction.START: start_only,
                MeasurementAction.STOP: stop_only,
            },
        )

        presenter.apply(_controller_state(MeasurementKind.AMPLIFIER))

        self.assertFalse(start_only.enabled)
        self.assertTrue(stop_only.enabled)
        self.assertEqual(presenter.supported_actions, {
            MeasurementAction.START,
            MeasurementAction.STOP,
        })

    def test_unsupported_action_is_absent_from_availability(self):
        start_only = _presenter(
            MeasurementKind.CABLE_LOSS,
            {MeasurementAction.START: self.start},
        )

        running = start_only.apply(_controller_state(MeasurementKind.CABLE_LOSS))

        self.assertEqual(running.enabled, frozenset())
        self.assertFalse(self.start.enabled)

        start_only.show_idle()
        self.assertTrue(self.start.enabled)

    def test_constructor_and_state_contract_errors_raise_type_error(self):
        with self.assertRaises(TypeError):
            MeasurementControlPresenter("cable_loss", {})
        with self.assertRaises(TypeError):
            MeasurementControlPresenter(MeasurementKind.CABLE_LOSS, [])
        with self.assertRaises(TypeError):
            MeasurementControlPresenter(
                MeasurementKind.CABLE_LOSS, {"start": self.start}
            )
        with self.assertRaises(TypeError):
            MeasurementControlPresenter(
                MeasurementKind.CABLE_LOSS,
                {MeasurementAction.START: object()},
            )
        with self.assertRaises(TypeError):
            self.presenter.availability(
                type("State", (), {"kind": "cable_loss", "status": MeasurementStatus.IDLE})()
            )
        with self.assertRaises(TypeError):
            self.presenter.availability(
                type("State", (), {"kind": None, "status": "running"})()
            )

    def test_presenter_keeps_a_snapshot_of_the_button_mapping(self):
        buttons = {
            MeasurementAction.START: self.start,
            MeasurementAction.STOP: self.stop,
        }
        presenter = MeasurementControlPresenter(MeasurementKind.CABLE_LOSS, buttons)
        replacement = _Sink()
        buttons[MeasurementAction.STOP] = replacement

        presenter.show_idle()

        self.assertFalse(self.stop.enabled)
        self.assertIsNone(replacement.enabled)


class StateIsActiveTests(unittest.TestCase):
    """读数条等展示件只消费“是否活动”，与按钮使用同一份快照规则。"""

    def test_running_and_waiting_states_are_active(self):
        self.assertTrue(
            state_is_active(_controller_state(MeasurementKind.CABLE_LOSS))
        )
        self.assertTrue(
            state_is_active(
                _controller_state(
                    MeasurementKind.CABLE_LOSS,
                    MeasurementStatus.WAITING_FOR_CONTINUE,
                )
            )
        )

    def test_idle_and_terminal_states_are_not_active(self):
        self.assertFalse(state_is_active(ControllerState()))
        self.assertFalse(
            state_is_active(
                _controller_state(
                    MeasurementKind.CABLE_LOSS, MeasurementStatus.CANCELLED
                )
            )
        )

    def test_explicit_flag_wins_over_status(self):
        state = type(
            "State",
            (),
            {
                "kind": MeasurementKind.CABLE_LOSS,
                "status": MeasurementStatus.RUNNING,
                "is_active": False,
            },
        )()

        self.assertFalse(state_is_active(state))

    def test_invalid_flag_is_a_contract_error(self):
        state = type(
            "State",
            (),
            {
                "kind": MeasurementKind.CABLE_LOSS,
                "status": MeasurementStatus.RUNNING,
                "is_active": "true",
            },
        )()

        with self.assertRaises(TypeError):
            state_is_active(state)


class MeasurementControlsModuleTests(unittest.TestCase):
    def test_auxiliary_inputs_follow_the_external_session_fact(self):
        first = _Sink()
        second = _Sink()

        set_auxiliary_inputs_enabled((first, second), False)
        self.assertEqual([first.enabled, second.enabled], [False, False])

        set_auxiliary_inputs_enabled((first, second), True)
        self.assertEqual([first.enabled, second.enabled], [True, True])

    def test_auxiliary_inputs_reject_invalid_arguments(self):
        with self.assertRaises(TypeError):
            set_auxiliary_inputs_enabled((_Sink(),), 1)
        with self.assertRaises(TypeError):
            set_auxiliary_inputs_enabled(object(), True)
        with self.assertRaises(TypeError):
            set_auxiliary_inputs_enabled((object(),), True)

    def test_controls_module_is_pure_python(self):
        tree = ast.parse(
            CONTROLS_SOURCE.read_text(encoding="utf-8"), str(CONTROLS_SOURCE)
        )
        imported_roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(alias.name.split(".")[0] for alias in node.names)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.level == 0
            ):
                imported_roots.add(node.module.split(".")[0])
        self.assertNotIn("PySide6", imported_roots)
        source = CONTROLS_SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("Signal(", source)


class ResumeStartAndRestartControlTests(unittest.TestCase):
    """S3.3：加载未完成任务后按钮文案切换为「继续测量」，支持重新开始可用性。"""

    def test_start_button_text_switches_only_with_resume_loaded(self):
        from presentation.qt.measurement_controls import (
            CONTINUE_BUTTON_TEXT,
            RESTART_BUTTON_TEXT,
            START_BUTTON_TEXT,
            start_button_text,
        )

        self.assertEqual(start_button_text(), START_BUTTON_TEXT)
        self.assertEqual(start_button_text(False), "开始测试")
        self.assertEqual(start_button_text(True), "继续测量")
        self.assertEqual(CONTINUE_BUTTON_TEXT, "继续测量")
        self.assertEqual(RESTART_BUTTON_TEXT, "重新开始")
        with self.assertRaises(TypeError):
            start_button_text("yes")

    def test_restart_action_only_available_when_resume_loaded_and_idle(self):
        restart_sink = _Sink()
        presenter = _presenter(
            MeasurementKind.AMPLIFIER,
            {
                MeasurementAction.START: _Sink(),
                MeasurementAction.RESTART: restart_sink,
            },
        )
        idle = presenter.availability(
            ControllerState(), resume_loaded=True
        )
        self.assertTrue(idle.is_enabled(MeasurementAction.START))
        self.assertTrue(idle.is_enabled(MeasurementAction.RESTART))

        idle_plain = presenter.availability(ControllerState(), resume_loaded=False)
        self.assertTrue(idle_plain.is_enabled(MeasurementAction.START))
        self.assertFalse(idle_plain.is_enabled(MeasurementAction.RESTART))

        running = presenter.apply(
            _controller_state(MeasurementKind.AMPLIFIER), resume_loaded=True
        )
        self.assertFalse(running.is_enabled(MeasurementAction.START))
        self.assertFalse(running.is_enabled(MeasurementAction.RESTART))
        self.assertFalse(restart_sink.enabled)

    def test_presenter_still_declares_pure_python_without_qt_signals(self):
        source = CONTROLS_SOURCE.read_text(encoding="utf-8")
        self.assertIn("def start_button_text(", source)
        self.assertNotIn("Signal(", source)


if __name__ == "__main__":
    unittest.main()
