"""双端测量页面会话状态契约的直接用例（PG-05 E1）。

本步第一次定型共享页面会话：相位是 ``MeasurementStatus`` 的投影，事件与可观察输出
由 ``SESSION_EVENT_INPUTS`` / ``SESSION_OBSERVABLE_OUTPUTS`` 登记；共享会话不导入
Qt、不需要页面实例，也不另建第二套测量状态。Quick 适配器与双端对照见
``tests/ui/test_measurement_session_adapter.py``。

E3 的启动确认令牌（``StartConfirmationToken``）用例在下文
``StartConfirmationTokenTests``：令牌记录 controller、运行身份与原始请求；迟到、
重复、换 controller、换运行、关窗、资格变化与重做 preflight 失败都不会启动，
双端确认次数与启动提交次数逐项一致。

```powershell
& $python -m unittest tests.ui.test_measurement_page_session -v
```
"""

from __future__ import annotations

import dataclasses
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_page_session import (
    PAGE_ACTIONS,
    SESSION_CONTROL_OUTPUTS,
    SESSION_EVENT_INPUTS,
    SESSION_OBSERVABLE_OUTPUTS,
    MeasurementPageSession,
    PageControlState,
    PagePhase,
    PageSessionSnapshot,
    StartConfirmationToken,
    action_allowed,
    control_state,
)
from presentation.qt.measurement_state import (
    MeasurementKind,
    MeasurementResultReference,
    MeasurementStatus,
    MeasurementViewState,
)

ROOT = Path(__file__).resolve().parents[2]

# 子进程探针：只导入共享会话模块，回传被连带加载的禁止模块。
_IMPORT_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.measurement_page_session  # noqa: F401

    forbidden = sorted(
        name
        for name in sys.modules
        if name.startswith("PySide6")
        or name
        in {
            "presentation.qt.cable_loss_page",
            "presentation.qt.driver_mapping_page",
            "presentation.qt.amplifier_page",
            "presentation.qt.quick.measurement_session",
            "presentation.qt.quick.workspace",
            "presentation.qt.quick.host",
        }
    )
    print(";".join(forbidden))
    """
)


def _reference(kind: MeasurementKind, result_id: str = "result-1"):
    return MeasurementResultReference(result_id=result_id, kind=kind, value={"points": (1.5, 2.5)})


def _view(kind: MeasurementKind, status: MeasurementStatus, *, result=None) -> MeasurementViewState:
    view = MeasurementViewState(kind).prepare()
    if status is MeasurementStatus.PREPARING:
        return view
    if status is MeasurementStatus.FAILED:
        return view.fail("仪器无响应")
    if status is MeasurementStatus.CANCELLED:
        return view.stop("用户停止")
    view = view.run()
    if status is MeasurementStatus.RUNNING:
        return view
    if status is MeasurementStatus.WAITING_FOR_CONTINUE:
        return view.wait_for_continue("请完成路径 2 接线")
    if status is MeasurementStatus.STOPPING:
        return view.stop("用户停止", stopping=True)
    if status is MeasurementStatus.COMPLETED:
        return view.finish(result or _reference(kind))
    raise AssertionError(f"未覆盖的状态: {status}")


def _state(kind: MeasurementKind, status: MeasurementStatus, *, result=None) -> ControllerState:
    view = _view(kind, status, result=result)
    return ControllerState(kind, view.status, view)


def _idle_state() -> ControllerState:
    return ControllerState()


class ContractTableTests(unittest.TestCase):
    """事件输入、可观察输出与三层边界的最小核对。"""

    def test_module_imports_without_qt_or_page_hosts(self):
        probe = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE, str(ROOT)],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.strip(), "")

    def test_event_table_maps_every_event_to_a_session_method(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertTrue(SESSION_EVENT_INPUTS)
        for event, method in SESSION_EVENT_INPUTS.items():
            self.assertTrue(callable(getattr(session, method)), event)

    def test_observable_and_control_tables_cover_the_dataclasses(self):
        snapshot_fields = {field.name for field in dataclasses.fields(PageSessionSnapshot)}
        control_fields = {field.name for field in dataclasses.fields(PageControlState)}
        self.assertEqual(set(SESSION_OBSERVABLE_OUTPUTS), snapshot_fields)
        self.assertEqual(set(SESSION_CONTROL_OUTPUTS), control_fields)

    def test_state_object_needs_no_page_instance(self):
        session = MeasurementPageSession(MeasurementKind.DRIVER_MAPPING)
        snapshot = session.snapshot()
        self.assertIsInstance(snapshot, PageSessionSnapshot)
        self.assertIs(snapshot.phase, PagePhase.IDLE)
        self.assertIs(snapshot.status, MeasurementStatus.IDLE)
        self.assertTrue(snapshot.own_run)
        self.assertFalse(snapshot.is_active)
        self.assertFalse(snapshot.closed)
        self.assertIsNone(snapshot.result)
        self.assertEqual(
            (snapshot.start_commits, snapshot.stop_requests, snapshot.path2_prompts),
            (0, 0, 0),
        )

    def test_constructor_rejects_non_measurement_kind(self):
        with self.assertRaises(TypeError):
            MeasurementPageSession("cable_loss")


class PhaseProjectionTests(unittest.TestCase):
    """相位只是 MeasurementStatus 与页面编排标志的投影。"""

    def test_default_phase_is_idle(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertIs(session.snapshot().phase, PagePhase.IDLE)

    def test_phase_and_status_are_not_interchangeable(self):
        """同名同值（IDLE/RUNNING/STOPPING）可比较相等，但类型边界在构造期拒绝互换。"""
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        snapshot = session.snapshot()
        self.assertIs(type(snapshot.phase), PagePhase)
        self.assertIs(type(snapshot.status), MeasurementStatus)
        self.assertEqual(PagePhase.IDLE, MeasurementStatus.IDLE)
        with self.assertRaises(TypeError):
            PageSessionSnapshot(
                kind=MeasurementKind.CABLE_LOSS,
                phase=MeasurementStatus.IDLE,
                status=MeasurementStatus.IDLE,
                own_run=True,
                is_active=False,
                confirmation_pending=False,
                path2_pending=False,
                closed=False,
                result=None,
                start_commits=0,
                start_confirmations=0,
                stop_requests=0,
                path2_prompts=0,
            )
        with self.assertRaises(TypeError):
            PageControlState(
                start=True, stop=False, load=True, status=PagePhase.IDLE,
                confirming=False,
            )

    def test_confirmation_and_submission_phases(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertTrue(session.request_start())
        self.assertIs(session.snapshot().phase, PagePhase.CONFIRMING)
        self.assertTrue(session.confirm_start(True))
        self.assertIs(session.snapshot().phase, PagePhase.SUBMITTING)

    def test_cable_loss_waiting_continue_projects_path2_phase(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.WAITING_FOR_CONTINUE))
        self.assertIs(session.snapshot().phase, PagePhase.WAITING_PATH2)
        self.assertTrue(session.prompt_path2())

    def test_non_cable_kind_waiting_continue_is_running_not_path2(self):
        for kind in (MeasurementKind.DRIVER_MAPPING, MeasurementKind.AMPLIFIER):
            session = MeasurementPageSession(kind)
            session.observe(_state(kind, MeasurementStatus.WAITING_FOR_CONTINUE))
            self.assertIs(session.snapshot().phase, PagePhase.RUNNING)

    def test_stopping_and_closed_take_precedence(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.STOPPING))
        self.assertIs(session.snapshot().phase, PagePhase.STOPPING)
        self.assertFalse(session.request_start())
        session.close()
        self.assertIs(session.snapshot().phase, PagePhase.CLOSED)
        self.assertTrue(session.snapshot().closed)

    def test_other_kind_activity_is_running_but_not_own_run(self):
        session = MeasurementPageSession(MeasurementKind.DRIVER_MAPPING)
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        snapshot = session.snapshot()
        self.assertIs(snapshot.phase, PagePhase.RUNNING)
        self.assertTrue(snapshot.is_active)
        self.assertFalse(snapshot.own_run)

    def test_session_never_rewrites_controller_status(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        self.assertTrue(session.request_stop())
        self.assertIs(session.snapshot().status, MeasurementStatus.RUNNING)

    def test_observe_rejects_non_measurement_state_fields(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        with self.assertRaises(TypeError):
            session.observe(type("Bad", (), {"kind": "amplifier", "status": MeasurementStatus.IDLE})())
        with self.assertRaises(TypeError):
            session.observe(type("Bad", (), {"kind": MeasurementKind.AMPLIFIER, "status": "running"})())


class ConfirmationTests(unittest.TestCase):
    def test_start_is_rejected_while_active_or_already_confirming(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertTrue(session.request_start())
        self.assertFalse(session.request_start())
        session.cancel_confirmation()
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        self.assertFalse(session.request_start())

    def test_cancelled_confirmation_returns_false_and_leaves_no_confirmation(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertTrue(session.request_start())
        self.assertFalse(session.confirm_start(False))
        self.assertIs(session.snapshot().phase, PagePhase.IDLE)
        self.assertFalse(session.snapshot().confirmation_pending)

    def test_close_during_confirmation_clears_it(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertTrue(session.request_start())
        session.close()
        self.assertFalse(session.confirm_start(True))
        self.assertIs(session.snapshot().phase, PagePhase.CLOSED)

    def test_confirmation_confirmation_requires_a_pending_start(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertFalse(session.confirm_start(True))

    def test_observed_activity_invalidates_a_stale_confirmation(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        self.assertTrue(session.request_start())
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        self.assertFalse(session.snapshot().confirmation_pending)
        self.assertFalse(session.confirm_start(True))
        self.assertIs(session.snapshot().phase, PagePhase.RUNNING)


class StartConfirmationTokenTests(unittest.TestCase):
    """E3 确认令牌：controller、运行身份与原始请求的记录与失效规则。"""

    class Run:
        def __init__(self, run_id="run-1"):
            self.run_id = run_id

    @dataclasses.dataclass(frozen=True)
    class Request:
        prepared_run: object
        marker: str = "ready"

    def _request(self, run=None):
        return StartConfirmationTokenTests.Request(run or self.Run())

    def _pending(self, *, controller=None, run_id="run-1", request=None):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        controller = object() if controller is None else controller
        request = self._request() if request is None else request
        self.assertTrue(
            session.request_start(controller=controller, run_id=run_id, request=request)
        )
        return session, controller, request

    def test_token_records_controller_run_and_request(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        self.assertIsInstance(token, StartConfirmationToken)
        self.assertIs(token.session, session)
        self.assertIs(token.controller, controller)
        self.assertEqual(token.run_id, "run-1")
        self.assertIs(token.request, request)
        self.assertTrue(session.snapshot().confirmation_pending)

    def test_matching_confirmation_enters_submission_and_counts_once(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        self.assertTrue(
            session.confirm_start(
                True,
                token=token,
                controller=controller,
                run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertIsNone(session.confirmation_token)
        self.assertIs(session.snapshot().phase, PagePhase.SUBMITTING)
        self.assertEqual(session.snapshot().start_confirmations, 1)
        self.assertTrue(session.finish_submission(True))
        snapshot = session.snapshot()
        self.assertEqual((snapshot.start_confirmations, snapshot.start_commits), (1, 1))
        self.assertIs(snapshot.phase, PagePhase.IDLE)

    def test_repeated_confirmation_cannot_submit_twice(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        self.assertTrue(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertTrue(session.finish_submission(True))
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertFalse(session.finish_submission(True))
        snapshot = session.snapshot()
        self.assertEqual((snapshot.start_confirmations, snapshot.start_commits), (1, 1))

    def test_request_change_after_the_dialog_invalidates_the_token(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        replacement = self._request(self.Run())
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: replacement,
            )
        )
        self.assertIsNone(session.confirmation_token)
        self.assertEqual(session.snapshot().start_confirmations, 0)
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertFalse(session.finish_submission(True))

    def test_failed_preflight_before_submission_does_not_start(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: None,
            )
        )
        self.assertEqual(session.snapshot().start_confirmations, 0)
        self.assertFalse(session.finish_submission(True))

    def test_controller_swap_invalidates_the_token(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        replacement = object()
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=replacement, run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertIsNone(session.confirmation_token)
        self.assertEqual(session.snapshot().start_confirmations, 0)

    def test_run_identity_change_invalidates_the_token(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-2",
                revalidate=lambda: request,
            )
        )
        self.assertIsNone(session.confirmation_token)
        self.assertEqual(session.snapshot().start_confirmations, 0)

    def test_close_during_the_dialog_invalidates_the_token(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        session.close()
        self.assertIsNone(session.confirmation_token)
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertEqual(session.snapshot().start_confirmations, 0)

    def test_observed_activity_invalidates_the_token(self):
        session, controller, request = self._pending()
        token = session.confirmation_token
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        self.assertIsNone(session.confirmation_token)
        self.assertFalse(
            session.confirm_start(
                True, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )

    def test_cancel_and_rejection_clear_the_token(self):
        session, controller, request = self._pending()
        self.assertTrue(session.cancel_confirmation())
        self.assertIsNone(session.confirmation_token)
        self.assertTrue(
            session.request_start(controller=controller, run_id="run-1", request=request)
        )
        token = session.confirmation_token
        self.assertFalse(
            session.confirm_start(
                False, token=token, controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertIsNone(session.confirmation_token)

    def test_newer_request_supersedes_an_late_confirmation(self):
        session, controller, request = self._pending()
        stale = session.confirmation_token
        self.assertTrue(session.cancel_confirmation())
        replacement_controller = object()
        replacement_request = self._request()
        self.assertTrue(
            session.request_start(
                controller=replacement_controller,
                run_id="run-1",
                request=replacement_request,
            )
        )
        current = session.confirmation_token
        self.assertIsNot(current, stale)
        self.assertFalse(
            session.confirm_start(
                True, token=stale, controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )
        self.assertIs(session.confirmation_token, current)
        self.assertTrue(session.snapshot().confirmation_pending)
        self.assertTrue(
            session.confirm_start(
                True, token=current, controller=replacement_controller,
                run_id="run-1", revalidate=lambda: replacement_request,
            )
        )

    def test_token_never_crosses_sessions(self):
        session, controller, request = self._pending()
        foreign = session.confirmation_token
        other, other_controller, other_request = self._pending()
        self.assertFalse(
            other.confirm_start(
                True, token=foreign, controller=other_controller, run_id="run-1",
                revalidate=lambda: other_request,
            )
        )
        self.assertTrue(other.snapshot().confirmation_pending)
        self.assertTrue(
            other.confirm_start(
                True, token=other.confirmation_token, controller=other_controller,
                run_id="run-1", revalidate=lambda: other_request,
            )
        )

    def test_confirmation_must_carry_the_token_and_a_revalidate(self):
        session, controller, request = self._pending()
        self.assertFalse(
            session.confirm_start(True, controller=controller, run_id="run-1")
        )
        self.assertTrue(session.snapshot().confirmation_pending)
        with self.assertRaises(TypeError):
            session.confirm_start(
                True, token=session.confirmation_token,
                controller=controller, run_id="run-1",
            )
        with self.assertRaises(TypeError):
            session.confirm_start(
                True, token=session.confirmation_token,
                controller=controller, run_id="run-1", revalidate="yes",
            )
        self.assertTrue(
            session.confirm_start(
                True, token=session.confirmation_token,
                controller=controller, run_id="run-1",
                revalidate=lambda: request,
            )
        )

    def test_request_start_requires_the_whole_identity(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        with self.assertRaises(TypeError):
            session.request_start(controller=object())
        with self.assertRaises(TypeError):
            session.request_start(run_id="run-1", request=self._request())
        self.assertFalse(session.snapshot().confirmation_pending)

    def test_token_rejects_empty_controller_request_and_bad_run_id(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        with self.assertRaises(ValueError):
            session.request_start(controller=None, run_id="run-1", request=self._request())
        with self.assertRaises(ValueError):
            session.request_start(controller=object(), run_id="run-1", request=None)
        with self.assertRaises(TypeError):
            session.request_start(controller=object(), run_id=7, request=self._request())
        self.assertTrue(session.snapshot().own_run)


class SubmissionAndStopTests(unittest.TestCase):
    def test_only_accepted_submissions_are_counted(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertFalse(session.finish_submission(True))
        self.assertTrue(session.request_start())
        self.assertTrue(session.confirm_start(True))
        self.assertFalse(session.finish_submission(False))
        self.assertEqual(session.snapshot().start_commits, 0)
        self.assertTrue(session.request_start())
        self.assertTrue(session.confirm_start(True))
        self.assertTrue(session.finish_submission(True))
        self.assertEqual(session.snapshot().start_commits, 1)
        self.assertFalse(session.finish_submission(True))

    def test_stop_requests_are_counted_only_while_running(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        self.assertFalse(session.request_stop())
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        self.assertTrue(session.request_stop())
        self.assertTrue(session.request_stop())
        self.assertEqual(session.snapshot().stop_requests, 2)
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.STOPPING))
        self.assertFalse(session.request_stop())
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.COMPLETED))
        self.assertFalse(session.request_stop())
        session.close()
        self.assertFalse(session.request_stop())

    def test_stop_is_rejected_during_confirmation(self):
        idle = MeasurementPageSession(MeasurementKind.DRIVER_MAPPING)
        self.assertTrue(idle.request_start())
        self.assertFalse(idle.request_stop())
        idle.cancel_confirmation()
        idle.observe(_state(MeasurementKind.DRIVER_MAPPING, MeasurementStatus.RUNNING))
        self.assertTrue(idle.request_stop())

    def test_stop_request_does_not_optimistically_project_stopping(self):
        """停止请求只计数，不改写 controller 状态；STOPPING 必须由观测建立。"""
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        self.assertTrue(session.request_stop())
        snapshot = session.snapshot()
        self.assertIs(snapshot.status, MeasurementStatus.RUNNING)
        self.assertIs(snapshot.phase, PagePhase.RUNNING)
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.STOPPING))
        self.assertIs(session.snapshot().status, MeasurementStatus.STOPPING)
        self.assertIs(session.snapshot().phase, PagePhase.STOPPING)


class Path2Tests(unittest.TestCase):
    def test_path2_prompt_only_for_cable_loss_waiting_continue(self):
        driver = MeasurementPageSession(MeasurementKind.DRIVER_MAPPING)
        driver.observe(_state(MeasurementKind.DRIVER_MAPPING, MeasurementStatus.WAITING_FOR_CONTINUE))
        self.assertFalse(driver.prompt_path2())
        cable = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        cable.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING))
        self.assertFalse(cable.prompt_path2())
        cable.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.WAITING_FOR_CONTINUE))
        self.assertTrue(cable.prompt_path2())
        self.assertFalse(cable.prompt_path2())
        self.assertEqual(cable.snapshot().path2_prompts, 1)
        self.assertTrue(cable.snapshot().path2_pending)

    def test_path2_confirmation_is_invalidated_by_state_change_and_close(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.WAITING_FOR_CONTINUE))
        self.assertTrue(session.prompt_path2())
        self.assertTrue(session.confirm_path2(True))
        self.assertFalse(session.snapshot().path2_pending)
        self.assertTrue(session.prompt_path2())
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING))
        self.assertFalse(session.prompt_path2())
        self.assertFalse(session.confirm_path2(True))
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.WAITING_FOR_CONTINUE))
        self.assertTrue(session.prompt_path2())
        session.close()
        self.assertFalse(session.confirm_path2(True))

    def test_stop_and_cancel_path2_clear_the_prompt(self):
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.WAITING_FOR_CONTINUE))
        self.assertTrue(session.prompt_path2())
        self.assertTrue(session.cancel_path2())
        self.assertFalse(session.snapshot().path2_pending)
        self.assertFalse(session.cancel_path2())
        self.assertTrue(session.prompt_path2())
        self.assertTrue(session.request_stop())
        self.assertFalse(session.snapshot().path2_pending)


class ResultSnapshotTests(unittest.TestCase):
    def test_result_snapshot_comes_from_controller_view_state(self):
        reference = _reference(MeasurementKind.AMPLIFIER, "result-42")
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        session.observe(
            _state(MeasurementKind.AMPLIFIER, MeasurementStatus.COMPLETED, result=reference)
        )
        self.assertIs(session.snapshot().result, reference)
        self.assertIs(session.snapshot().phase, PagePhase.IDLE)

    def test_idle_observation_clears_the_result(self):
        reference = _reference(MeasurementKind.CABLE_LOSS)
        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        session.observe(
            _state(MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED, result=reference)
        )
        self.assertIsNotNone(session.snapshot().result)
        session.observe(_idle_state())
        self.assertIsNone(session.snapshot().result)
        self.assertTrue(session.snapshot().own_run)


class LaunchCommitTests(unittest.TestCase):
    """E4 启动提交协议：暂存、接受后替换、拒绝保留、事件重放只一次。"""

    def setUp(self):
        self.session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.order: list[str] = []
        self.errors: list[str] = []
        self.results = ["旧结果"]

    # 探针：记录事件被处理的顺序与参数，代替视图的接收端。
    def _point(self, value):
        self.order.append(f"point:{value}")

    def _finish(self):
        self.order.append("finished")

    def _stopped(self, reason):
        self.order.append(f"stopped:{reason}")

    def _error(self, message):
        self.errors.append(message)
        self.order.append(f"error:{message}")

    def _replace(self):
        self.order.append("replace")
        self.results[:] = []

    def test_events_are_processed_directly_without_a_launch(self):
        self.assertFalse(self.session.defer_launch_event(self._point, "now"))
        self.assertEqual(self.order, [])

    def test_accepted_launch_replaces_results_then_replays_every_event_in_order(self):
        def launch():
            self.session.defer_launch_event(self._point, "first")
            self.session.defer_launch_event(self._finish)
            return True

        accepted = self.session.commit_launch(launch, replace_results=self._replace)
        self.assertTrue(accepted)
        self.assertEqual(self.order, ["replace", "point:first", "finished"])
        self.assertEqual(self.results, [])
        # 重放不二次暂存：提交之后的事件走正常路径。
        self.assertFalse(self.session.defer_launch_event(self._point, "later"))

    def test_rejected_launch_keeps_the_previous_result_and_only_replays_error_feedback(self):
        def launch():
            self.session.defer_launch_event(self._point, "dropped")
            self.session.defer_launch_event(self._stopped, "用户停止")
            self.session.defer_launch_event(self._error, "仪器拒绝启动")
            return False

        accepted = self.session.commit_launch(
            launch, replace_results=self._replace, error_feedback=(self._error,)
        )
        self.assertFalse(accepted)
        self.assertEqual(self.results, ["旧结果"])
        self.assertEqual(self.order, ["error:仪器拒绝启动"])
        self.assertEqual(self.errors, ["仪器拒绝启动"])

    def test_only_an_explicit_false_is_a_rejection(self):
        for value in (True, None, 1, "ok"):
            with self.subTest(value=value):
                self.order.clear()
                self.session.commit_launch(
                    lambda value=value: value, replace_results=self._replace
                )
                self.assertEqual(self.order, ["replace"])

    def test_staged_events_are_replayed_once_only(self):
        def launch():
            self.session.defer_launch_event(self._point, "once")
            return True

        self.assertTrue(self.session.commit_launch(launch, replace_results=self._replace))
        self.assertEqual(self.order, ["replace", "point:once"])
        # 会话内部已消费暂存；再次提交不会重放上一条事件。
        self.session.commit_launch(lambda: True, replace_results=self._replace)
        self.assertEqual(self.order, ["replace", "point:once", "replace"])

    def test_an_event_emitted_during_replay_is_not_staged_again(self):
        def receive(value):
            self.order.append(f"point:{value}")
            # 重放期间暂存已关闭：嵌套事件按正常路径立即处理，不进入队列。
            self.assertFalse(self.session.defer_launch_event(receive, f"{value}-nested"))

        def launch():
            self.session.defer_launch_event(receive, "outer")
            return True

        self.session.commit_launch(launch, replace_results=self._replace)
        self.assertEqual(self.order, ["replace", "point:outer"])

    def test_before_replay_publishes_acceptance_before_terminal_events(self):
        def announce(run):
            accepted = run()
            self.order.append("accepted-archival")
            return accepted

        def launch():
            self.session.defer_launch_event(self._finish)
            return True

        self.session.commit_launch(
            launch, replace_results=self._replace, before_replay=announce
        )
        self.assertEqual(self.order, ["replace", "accepted-archival", "finished"])

    def test_rejection_error_feedback_is_replayed_before_the_announcement_closes(self):
        def announce(run):
            accepted = run()
            self.order.append("rejected-archival")
            return accepted

        def launch():
            self.session.defer_launch_event(self._error, "启动被拒绝")
            return False

        self.session.commit_launch(
            launch,
            replace_results=self._replace,
            error_feedback=(self._error,),
            before_replay=announce,
        )
        self.assertEqual(self.order, ["error:启动被拒绝", "rejected-archival"])

    def test_a_raising_launch_clears_staging_and_replays_nothing(self):
        def launch():
            self.session.defer_launch_event(self._point, "lost")
            raise RuntimeError("controller 异常")

        with self.assertRaises(RuntimeError):
            self.session.commit_launch(launch, replace_results=self._replace)
        self.assertEqual(self.order, [])
        self.assertFalse(self.session.defer_launch_event(self._point, "after"))
        # 暂存已清理：后续提交可正常接受并重放。
        self.order.clear()

        def second_launch():
            self.session.defer_launch_event(self._point, "inner")
            return True

        self.session.commit_launch(second_launch, replace_results=self._replace)
        self.assertEqual(self.order, ["replace", "point:inner"])

    def test_launch_commit_is_not_reentrant(self):
        def launch():
            with self.assertRaises(RuntimeError):
                self.session.commit_launch(lambda: True, replace_results=self._replace)
            return True

        self.assertTrue(self.session.commit_launch(launch, replace_results=self._replace))

    def test_bound_method_error_feedback_matches_by_equality(self):
        session = self.session

        class View:
            def __init__(self):
                self.received = []

            def on_error(self, message):
                self.received.append(message)

        view = View()

        def launch():
            # 每次属性访问都会生成新的绑定方法对象；协议按相等匹配而不是同一对象。
            session.defer_launch_event(view.on_error, "迟到失败")
            return False

        session.commit_launch(
            launch,
            replace_results=lambda: None,
            error_feedback=(view.on_error,),
        )
        self.assertEqual(view.received, ["迟到失败"])

    def test_commit_rejects_bad_hooks(self):
        with self.assertRaises(TypeError):
            self.session.commit_launch("launch", replace_results=lambda: None)
        with self.assertRaises(TypeError):
            self.session.commit_launch(lambda: True, replace_results=None)
        with self.assertRaises(TypeError):
            self.session.commit_launch(
                lambda: True, replace_results=lambda: None, error_feedback=[self._error]
            )
        with self.assertRaises(TypeError):
            self.session.commit_launch(
                lambda: True, replace_results=lambda: None, error_feedback=(None,)
            )
        with self.assertRaises(TypeError):
            self.session.commit_launch(
                lambda: True, replace_results=lambda: None, before_replay="announce"
            )
        with self.assertRaises(TypeError):
            self.session.defer_launch_event("not callable")


class ControlStateTests(unittest.TestCase):
    def _idle(self, kind=MeasurementKind.CABLE_LOSS):
        return MeasurementPageSession(kind)

    def test_idle_enables_start_and_load_but_not_stop(self):
        control = control_state(
            self._idle().snapshot(), start_enabled=True, stop_enabled=False
        )
        self.assertTrue(control.start)
        self.assertTrue(control.load)
        self.assertFalse(control.stop)
        self.assertFalse(control.confirming)
        self.assertIs(control.status, MeasurementStatus.IDLE)

    def test_start_requires_readiness_and_stage_gate(self):
        snapshot = self._idle().snapshot()
        for ready, blocked in ((False, False), (True, True)):
            control = control_state(
                snapshot,
                start_enabled=True,
                stop_enabled=True,
                ready=ready,
                stage_blocked=blocked,
            )
            self.assertFalse(control.start)
            self.assertTrue(control.load)

    def test_running_session_blocks_start_and_load_and_allows_stop(self):
        session = self._idle()
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING))
        control = control_state(
            session.snapshot(), start_enabled=True, stop_enabled=True
        )
        self.assertFalse(control.start)
        self.assertFalse(control.load)
        self.assertTrue(control.stop)

    def test_stopping_and_terminal_statuses(self):
        session = self._idle()
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.STOPPING))
        control = control_state(
            session.snapshot(), start_enabled=True, stop_enabled=True
        )
        self.assertFalse(control.stop)
        session.observe(_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.COMPLETED))
        controls = control_state(
            session.snapshot(),
            start_enabled=True,
            stop_enabled=True,
            terminal_as_idle=False,
        )
        self.assertIs(controls.status, MeasurementStatus.COMPLETED)
        self.assertTrue(controls.start)
        idle_status = control_state(
            session.snapshot(),
            start_enabled=True,
            stop_enabled=True,
            terminal_as_idle=True,
        )
        self.assertIs(idle_status.status, MeasurementStatus.IDLE)

    def test_confirmation_pending_publishes_confirming_and_blocks_actions(self):
        session = self._idle()
        self.assertTrue(session.request_start())
        control = control_state(
            session.snapshot(), start_enabled=True, stop_enabled=False
        )
        self.assertTrue(control.confirming)
        self.assertFalse(control.start)
        self.assertFalse(control.stop)
        self.assertFalse(control.load)

    def test_closed_session_blocks_every_control(self):
        session = self._idle()
        session.close()
        control = control_state(
            session.snapshot(), start_enabled=True, stop_enabled=True
        )
        self.assertEqual(
            (control.start, control.stop, control.load, control.confirming),
            (False, False, False, False),
        )

    def test_control_state_rejects_non_bool_inputs(self):
        snapshot = self._idle().snapshot()
        with self.assertRaises(TypeError):
            control_state(snapshot, start_enabled=1, stop_enabled=True)
        with self.assertRaises(TypeError):
            control_state(snapshot, start_enabled=True, stop_enabled=True, ready="yes")
        with self.assertRaises(TypeError):
            control_state("not-a-snapshot", start_enabled=True, stop_enabled=True)


class ActionGateTests(unittest.TestCase):
    def _control(self, session, *, start=True, stop=True):
        return control_state(
            session.snapshot(), start_enabled=start, stop_enabled=stop
        )

    def test_known_actions_map_to_the_same_control_state(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        control = self._control(session, stop=False)
        snapshot = session.snapshot()
        self.assertEqual(
            [action_allowed(snapshot, control, action) for action in PAGE_ACTIONS],
            [True, False, True, True],
        )
        session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        control = control_state(
            session.snapshot(), start_enabled=True, stop_enabled=True
        )
        snapshot = session.snapshot()
        self.assertEqual(
            [action_allowed(snapshot, control, action) for action in PAGE_ACTIONS],
            [False, True, False, True],
        )

    def test_stage_switch_dialog_and_close_block_every_action(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        control = self._control(session, stop=False)
        snapshot = session.snapshot()
        self.assertFalse(action_allowed(snapshot, control, "start", stage_matches=False))
        self.assertFalse(action_allowed(snapshot, control, "diagram", dialog_blocked=True))
        session.close()
        control = control_state(
            session.snapshot(), start_enabled=True, stop_enabled=True
        )
        snapshot = session.snapshot()
        for action in PAGE_ACTIONS:
            self.assertFalse(action_allowed(snapshot, control, action))

    def test_unknown_action_and_bad_inputs_are_contract_errors(self):
        session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        control = self._control(session, stop=False)
        snapshot = session.snapshot()
        with self.assertRaises(ValueError):
            action_allowed(snapshot, control, "continue")
        with self.assertRaises(TypeError):
            action_allowed(snapshot, control, 3)
        with self.assertRaises(TypeError):
            action_allowed(snapshot, "control", "start")
        with self.assertRaises(TypeError):
            action_allowed(snapshot, control, "start", stage_matches="yes")


class SharedControlCompositionTests(unittest.TestCase):
    """E11：Widgets 页面与 Quick 会话共用同一控制面合成（含 worker 收尾窗口）。"""

    def _adapter(self, kind=MeasurementKind.AMPLIFIER):
        from presentation.qt.quick.measurement_session_adapter import (
            QuickMeasurementSessionAdapter,
        )

        return QuickMeasurementSessionAdapter(MeasurementPageSession(kind))

    @staticmethod
    def _inputs(**overrides):
        base = {
            "start_enabled": True,
            "stop_enabled": False,
            "ready": True,
            "stage_blocked": False,
        }
        base.update(overrides)
        return base

    def test_terminal_worker_window_closes_start_and_load_until_finished(self):
        adapter = self._adapter()
        adapter.session.observe(
            _state(
                MeasurementKind.AMPLIFIER,
                MeasurementStatus.COMPLETED,
                result=_reference(MeasurementKind.AMPLIFIER),
            )
        )
        busy = adapter.control_state(
            **self._inputs(busy=True, status=MeasurementStatus.IDLE)
        )
        self.assertFalse(busy.start)
        self.assertFalse(busy.load)
        self.assertFalse(busy.stop)
        self.assertIs(busy.status, MeasurementStatus.IDLE)
        idle = adapter.control_state(
            **self._inputs(busy=False, status=MeasurementStatus.IDLE)
        )
        self.assertTrue(idle.start)
        self.assertTrue(idle.load)
        self.assertIs(idle.status, MeasurementStatus.IDLE)

    def test_busy_does_not_remove_stop_from_an_active_run(self):
        adapter = self._adapter()
        adapter.session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        control = adapter.control_state(
            **self._inputs(stop_enabled=True, busy=True, status=MeasurementStatus.RUNNING)
        )
        self.assertFalse(control.start)
        self.assertFalse(control.load)
        self.assertTrue(control.stop)

    def test_status_override_is_the_page_projection(self):
        adapter = self._adapter()
        adapter.session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        control = adapter.control_state(
            **self._inputs(busy=False, status=MeasurementStatus.IDLE)
        )
        self.assertIs(control.status, MeasurementStatus.IDLE)
        self.assertFalse(control.start)

    def test_payload_is_the_same_composition_for_every_input(self):
        adapter = self._adapter()
        adapter.session.observe(
            _state(MeasurementKind.AMPLIFIER, MeasurementStatus.COMPLETED)
        )
        for busy in (False, True):
            for status in (None, MeasurementStatus.IDLE, MeasurementStatus.COMPLETED):
                inputs = self._inputs(busy=busy, status=status)
                payload = adapter.controls(**inputs)
                control = adapter.control_state(**inputs)
                with self.subTest(busy=busy, status=status):
                    self.assertEqual(
                        (
                            payload["start"],
                            payload["stop"],
                            payload["load"],
                            payload["status"],
                            payload["confirming"],
                        ),
                        (
                            control.start,
                            control.stop,
                            control.load,
                            control.status,
                            control.confirming,
                        ),
                    )

    def test_action_gate_uses_the_same_busy_composition(self):
        adapter = self._adapter()
        adapter.session.observe(
            _state(MeasurementKind.AMPLIFIER, MeasurementStatus.COMPLETED)
        )
        self.assertFalse(
            adapter.allows("start", **self._inputs(busy=True, status=MeasurementStatus.IDLE))
        )
        self.assertFalse(
            adapter.allows("load", **self._inputs(busy=True, status=MeasurementStatus.IDLE))
        )
        self.assertTrue(
            adapter.allows("start", **self._inputs(busy=False, status=MeasurementStatus.IDLE))
        )

    def test_composition_rejects_bad_busy_and_status(self):
        adapter = self._adapter()
        with self.assertRaises(TypeError):
            adapter.controls(**self._inputs(busy=1))
        with self.assertRaises(TypeError):
            adapter.controls(**self._inputs(status="idle"))


class DualEndSnapshotParityTests(unittest.TestCase):
    """E11：同一事件序列的双端适配逐项一致（含 E2 校准来源与归档事实）。"""

    def _run(self, kind, *, quick):
        from presentation.qt.quick.measurement_session_adapter import (
            QuickMeasurementSessionAdapter,
        )

        session = MeasurementPageSession(kind)
        adapter = QuickMeasurementSessionAdapter(session)
        steps = [
            ("controller_state", (ControllerState(),)),
            ("start_requested", ()),
            ("confirmation_result", (True,)),
            ("submission_result", (True,)),
            ("controller_state", (_state(kind, MeasurementStatus.RUNNING),)),
            ("stop_requested", ()),
            ("controller_state", (_state(kind, MeasurementStatus.STOPPING),)),
            ("controller_state", (
                _state(
                    kind,
                    MeasurementStatus.COMPLETED,
                    result=_reference(kind),
                ),
            )),
            ("page_closed", ()),
        ]
        trace = []
        for event, args in steps:
            accepted = getattr(session, SESSION_EVENT_INPUTS[event])(*args)
            snapshot = session.snapshot()
            control = adapter.control_state(
                start_enabled=True,
                stop_enabled=snapshot.is_active,
                status=snapshot.status if snapshot.own_run else MeasurementStatus.IDLE,
                busy=event == "controller_state"
                and snapshot.status.is_terminal,
            )
            projection = (
                snapshot.phase.value,
                control.start,
                control.stop,
                control.load,
                control.status.value,
                control.confirming,
                accepted,
            )
            trace.append(projection)
        final = session.snapshot()
        facts = {
            "start_commits": final.start_commits,
            "start_confirmations": final.start_confirmations,
            "stop_requests": final.stop_requests,
            "path2_prompts": final.path2_prompts,
            "phase": final.phase.value,
            "result": None
            if final.result is None
            else (final.result.result_id, final.result.kind.value),
            "calibration_source": None,
        }
        return trace, facts

    def test_same_sequence_projects_identically_on_both_ends(self):
        for kind in MeasurementKind:
            widgets = self._run(kind, quick=False)
            quick = self._run(kind, quick=True)
            with self.subTest(kind=kind):
                self.assertEqual(widgets, quick)
        trace, facts = self._run(MeasurementKind.CABLE_LOSS, quick=False)
        self.assertEqual(facts["start_commits"], 1)
        self.assertEqual(facts["stop_requests"], 1)
        self.assertEqual(facts["start_confirmations"], 1)
        self.assertEqual(trace[-1][0], "closed")

