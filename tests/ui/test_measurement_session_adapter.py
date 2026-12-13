"""共享页面会话的 Quick 适配器与双端对照用例（PG-05 E1）。

E1 的第一条不变量是“三层边界”：共享会话负责状态/事件，Quick 适配器只把同一快照
映射成 QML 控制面载荷，视图只保留表格、读数、图表与弹窗绑定。这里用同一事件序列
分别驱动 Widgets 侧（直接读快照）与 Quick 侧（经适配器），逐项比较相位、按钮、
状态、计数、结果快照与归档事实；校准来源在 E2 定型，本步两端口径都为空并显式登记。

```powershell
$python -m unittest tests.ui.test_measurement_session_adapter -v
```
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from application.dto.measurement_results import MeasurementStatus
from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_page_session import (
    PAGE_ACTIONS,
    SESSION_EVENT_INPUTS,
    MeasurementPageSession,
    action_allowed,
    control_state,
)
from presentation.qt.measurement_state import (
    MeasurementKind,
    MeasurementResultReference,
    MeasurementViewState,
)
from presentation.qt.quick.measurement_controls_adapter import ControlAdapter
from presentation.qt.quick.measurement_session_adapter import (
    QuickMeasurementSessionAdapter,
)

ROOT = Path(__file__).resolve().parents[2]

_IMPORT_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.quick.measurement_session_adapter  # noqa: F401

    forbidden = sorted(
        name
        for name in sys.modules
        if name.startswith("PySide6")
        or name
        in {
            "presentation.qt.quick.measurement_session",
            "presentation.qt.quick.workspace",
            "presentation.qt.quick.host",
            "presentation.qt.cable_loss_page",
            "presentation.qt.driver_mapping_page",
            "presentation.qt.amplifier_page",
        }
    )
    print(";".join(forbidden))
    """
)

_ARCHIVAL_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.archival_page  # noqa: F401

    forbidden = sorted(name for name in sys.modules if name.startswith("PySide6"))
    print(";".join(forbidden))
    """
)


def _reference(kind: MeasurementKind, result_id: str = "result-1"):
    return MeasurementResultReference(
        result_id=result_id, kind=kind, value={"points": (1.5, 2.5)}
    )


def _view(kind, status, *, result=None):
    view = MeasurementViewState(kind).prepare()
    if status is MeasurementStatus.RUNNING:
        return view.run()
    if status is MeasurementStatus.WAITING_FOR_CONTINUE:
        return view.run().wait_for_continue("请完成路径 2 接线")
    if status is MeasurementStatus.STOPPING:
        return view.run().stop("用户停止", stopping=True)
    if status is MeasurementStatus.COMPLETED:
        return view.run().finish(result or _reference(kind))
    if status is MeasurementStatus.CANCELLED:
        return view.run().stop("用户停止")
    raise AssertionError(f"未覆盖的状态: {status}")


def _state(kind, status, *, result=None):
    view = _view(kind, status, result=result)
    return ControllerState(kind, view.status, view)


_IDLE = ControllerState()


class _ArchivalProbe:
    """只复用 ``ArchivalPageMixin`` 的纯状态部分，不创建任何控件或窗口。"""

    def __init__(self, kind):
        from presentation.qt.archival_page import ArchivalPageMixin

        class Probe(ArchivalPageMixin):
            def __init__(self, page_kind):
                self.messages = []
                self.controller = None
                self._log_callback = self.messages.append
                self._setup_archival(page_kind, run_id_provider=lambda: "run-1")

        self.mixin = Probe(kind)


def _inputs(**overrides):
    """页面专属门禁输入；``stop_enabled`` 由各端按 controller 状态给出。"""
    base = {
        "start_enabled": True,
        "stop_enabled": False,
        "ready": True,
        "stage_blocked": False,
        "terminal_as_idle": False,
    }
    base.update(overrides)
    return base


def _run_sequence(kind, steps, inputs_per_step, *, quick):
    """同一事件序列在一个方向上跑一遍，返回逐步投影与最终事实。"""
    session = MeasurementPageSession(kind)
    adapter = QuickMeasurementSessionAdapter(session)
    trace = []
    for step, inputs in zip(steps, inputs_per_step, strict=True):
        event, args = step
        accepted = getattr(session, SESSION_EVENT_INPUTS[event])(*args)
        snapshot = session.snapshot()
        if quick:
            payload = adapter.controls(**inputs)
            projection = (
                snapshot.phase.value,
                payload["start"],
                payload["stop"],
                payload["load"],
                payload["status"].value,
                payload["confirming"],
                accepted,
            )
        else:
            control = control_state(snapshot, **inputs)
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
        "stop_requests": final.stop_requests,
        "path2_prompts": final.path2_prompts,
        "phase": final.phase.value,
        "status": final.status.value,
        "own_run": final.own_run,
        "result": None
        if final.result is None
        else (final.result.result_id, final.result.kind.value),
        # E1 尚未定型校准来源快照（E2），两侧都为空且必须一致。
        "calibration_source": None,
    }
    return trace, facts


class AdapterBoundaryTests(unittest.TestCase):
    def test_adapter_imports_without_qt_or_page_hosts(self):
        probe = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE, str(ROOT)],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.strip(), "")

    def test_archival_pure_state_part_imports_without_qt(self):
        probe = subprocess.run(
            [sys.executable, "-c", _ARCHIVAL_PROBE, str(ROOT)],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.strip(), "")

    def test_adapter_rejects_foreign_session(self):
        with self.assertRaises(TypeError):
            QuickMeasurementSessionAdapter(object())


class AdapterPayloadTests(unittest.TestCase):
    def _adapter(self, kind=MeasurementKind.CABLE_LOSS):
        return QuickMeasurementSessionAdapter(MeasurementPageSession(kind))

    def test_payload_matches_shared_control_state(self):
        adapter = self._adapter()
        inputs = _inputs()
        payload = adapter.controls(**inputs)
        control = adapter.control_state(**inputs)
        self.assertEqual(payload["start"], control.start)
        self.assertEqual(payload["stop"], control.stop)
        self.assertEqual(payload["load"], control.load)
        self.assertEqual(payload["status"], control.status)
        self.assertEqual(payload["confirming"], control.confirming)
        self.assertEqual(set(payload), {"start", "stop", "load", "status", "confirming"})

    def test_payload_drives_the_qml_control_adapter_properties(self):
        adapter = self._adapter()
        controls = ControlAdapter(None, {})
        controls.publish(**adapter.controls(**_inputs()))
        self.assertTrue(controls.canStart)
        self.assertFalse(controls.canStop)
        self.assertTrue(controls.canLoad)
        self.assertEqual(controls.statusText, "等待测量")

    def test_confirmation_payload_drives_the_confirming_status_text(self):
        adapter = self._adapter()
        self.assertTrue(adapter.session.request_start())
        controls = ControlAdapter(None, {})
        controls.publish(**adapter.controls(**_inputs()))
        self.assertFalse(controls.canStart)
        self.assertFalse(controls.canStop)
        self.assertFalse(controls.canLoad)
        self.assertEqual(controls.statusText, "等待确认路径 1 接线")

    def test_terminal_status_projection(self):
        adapter = self._adapter()
        adapter.session.observe(
            _state(
                MeasurementKind.CABLE_LOSS,
                MeasurementStatus.COMPLETED,
                result=_reference(MeasurementKind.CABLE_LOSS),
            )
        )
        literal = adapter.controls(**_inputs(terminal_as_idle=False))
        self.assertIs(literal["status"], MeasurementStatus.COMPLETED)
        idle = adapter.controls(**_inputs(terminal_as_idle=True))
        self.assertIs(idle["status"], MeasurementStatus.IDLE)
        self.assertEqual(
            (literal["start"], literal["load"]), (idle["start"], idle["load"])
        )
        controls = ControlAdapter(None, {})
        controls.publish(**literal)
        self.assertEqual(controls.statusText, "测量已完成")

    def test_action_gate_mirrors_the_shared_implementation(self):
        adapter = self._adapter()
        for stage_matches, dialog_blocked in ((True, False), (False, False), (True, True)):
            for action in PAGE_ACTIONS:
                inputs = _inputs()
                with self.subTest(action=action, stage=stage_matches, dialog=dialog_blocked):
                    self.assertEqual(
                        adapter.allows(
                            action,
                            **inputs,
                            stage_matches=stage_matches,
                            dialog_blocked=dialog_blocked,
                        ),
                        action_allowed(
                            adapter.session.snapshot(),
                            adapter.control_state(**inputs),
                            action,
                            stage_matches=stage_matches,
                            dialog_blocked=dialog_blocked,
                        ),
                    )

    def test_adapter_payload_is_the_only_qml_projection(self):
        """适配器不产生第二份状态：载荷逐项来自会话快照的控制面结论。"""
        adapter = self._adapter(MeasurementKind.AMPLIFIER)
        adapter.session.observe(_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING))
        payload = adapter.controls(**_inputs())
        control = control_state(adapter.session.snapshot(), **_inputs())
        self.assertEqual(
            (payload["start"], payload["stop"], payload["load"], payload["confirming"]),
            (control.start, control.stop, control.load, control.confirming),
        )


class DualEndParityTests(unittest.TestCase):
    """同一事件序列驱动两个独立会话，Widgets 投影与 Quick 载荷逐项一致。"""

    def _compare(self, kind, steps, inputs_per_step):
        widgets_trace, widgets_facts = _run_sequence(
            kind, steps, inputs_per_step, quick=False
        )
        quick_trace, quick_facts = _run_sequence(
            kind, steps, inputs_per_step, quick=True
        )
        self.assertEqual(widgets_trace, quick_trace)
        self.assertEqual(widgets_facts, quick_facts)
        return widgets_trace, widgets_facts

    def test_start_rejected_keeps_counts_at_zero(self):
        steps = (
            ("controller_state", (_IDLE,)),
            ("start_requested", ()),
            ("confirmation_result", (True,)),
            ("submission_result", (False,)),
            ("page_closed", ()),
        )
        trace, facts = self._compare(
            MeasurementKind.CABLE_LOSS, steps, [_inputs()] * len(steps)
        )
        self.assertEqual(facts["start_commits"], 0)
        self.assertEqual(trace[0][0], "idle")
        self.assertEqual(trace[1][0], "confirming")
        self.assertEqual(trace[2][0], "submitting")
        self.assertEqual(trace[3][0], "idle")
        self.assertEqual(trace[4][0], "closed")
        self.assertFalse(trace[1][1])

    def test_confirmation_invalidated_by_activity_cannot_start(self):
        steps = (
            ("controller_state", (_IDLE,)),
            ("start_requested", ()),
            ("controller_state", (_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING),)),
            ("confirmation_result", (True,)),
        )
        trace, facts = self._compare(
            MeasurementKind.DRIVER_MAPPING, steps, [_inputs()] * len(steps)
        )
        self.assertEqual(facts["start_commits"], 0)
        self.assertEqual(trace[2][0], "running")
        self.assertFalse(trace[3][6])
        self.assertFalse(trace[3][1])

    def test_synchronous_first_point_runs_inside_submission_phase(self):
        steps = (
            ("controller_state", (_IDLE,)),
            ("start_requested", ()),
            ("confirmation_result", (True,)),
            ("controller_state", (_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING),)),
            ("submission_result", (True,)),
            (
                "controller_state",
                (
                    _state(
                        MeasurementKind.AMPLIFIER,
                        MeasurementStatus.COMPLETED,
                        result=_reference(MeasurementKind.AMPLIFIER, "result-sync"),
                    ),
                ),
            ),
        )
        trace, facts = self._compare(
            MeasurementKind.AMPLIFIER, steps, [_inputs()] * len(steps)
        )
        self.assertEqual(trace[3][0], "submitting")
        self.assertEqual(trace[4][0], "running")
        self.assertEqual(trace[5][0], "idle")
        self.assertEqual(facts["start_commits"], 1)
        self.assertEqual(facts["result"], ("result-sync", "amplifier"))

    def test_stop_then_cancelled_terminal(self):
        steps = (
            ("controller_state", (_state(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING),)),
            ("stop_requested", ()),
            ("controller_state", (_state(MeasurementKind.AMPLIFIER, MeasurementStatus.STOPPING),)),
            ("controller_state", (_state(MeasurementKind.AMPLIFIER, MeasurementStatus.CANCELLED),)),
        )
        trace, facts = self._compare(
            MeasurementKind.AMPLIFIER,
            steps,
            [_inputs(stop_enabled=True)] * 3 + [_inputs()],
        )
        self.assertEqual(facts["stop_requests"], 1)
        self.assertEqual(facts["result"], None)
        self.assertTrue(trace[1][2])
        self.assertFalse(trace[3][2])

    def test_gate_input_changes_both_projections_identically(self):
        """只覆盖门禁输入（ready/阶段门禁）；驱动模式切换属 E2 定型。"""
        steps = (
            ("controller_state", (_IDLE,)),
            ("controller_state", (_IDLE,)),
            ("controller_state", (_IDLE,)),
            ("controller_state", (_IDLE,)),
        )
        inputs = (
            _inputs(stage_blocked=True),
            _inputs(),
            _inputs(ready=False),
            _inputs(),
        )
        trace, _facts = self._compare(MeasurementKind.AMPLIFIER, steps, list(inputs))
        self.assertEqual([row[1] for row in trace], [False, True, False, True])

    def test_result_cleanup_clears_the_snapshot(self):
        reference = _reference(MeasurementKind.CABLE_LOSS, "result-loaded")
        steps = (
            (
                "controller_state",
                (
                    _state(
                        MeasurementKind.CABLE_LOSS,
                        MeasurementStatus.COMPLETED,
                        result=reference,
                    ),
                ),
            ),
            ("controller_state", (_IDLE,)),
        )
        trace, facts = self._compare(
            MeasurementKind.CABLE_LOSS, steps, [_inputs()] * len(steps)
        )
        self.assertEqual(trace[0][0], "idle")
        self.assertEqual(facts["result"], None)

    def test_path2_prompt_and_close(self):
        steps = (
            (
                "controller_state",
                (_state(MeasurementKind.CABLE_LOSS, MeasurementStatus.WAITING_FOR_CONTINUE),),
            ),
            ("path2_prompt", ()),
            ("path2_confirmation", (True,)),
            ("path2_prompt", ()),
            ("page_closed", ()),
        )
        trace, facts = self._compare(
            MeasurementKind.CABLE_LOSS, steps, [_inputs()] * len(steps)
        )
        self.assertEqual(trace[0][0], "waiting_path2")
        self.assertEqual(trace[1][0], "waiting_path2")
        self.assertEqual(trace[2][0], "waiting_path2")
        self.assertEqual(trace[4][0], "closed")
        self.assertEqual(facts["path2_prompts"], 2)
        self.assertEqual(facts["stop_requests"], 0)

    def test_archival_facts_come_from_the_shared_pure_state(self):
        widgets = _ArchivalProbe(MeasurementKind.CABLE_LOSS)
        quick = _ArchivalProbe(MeasurementKind.CABLE_LOSS)
        for probe in (widgets, quick):
            self.assertTrue(probe.mixin._archival_try_start(lambda: True, "未能启动"))
        for probe in (widgets, quick):
            probe.mixin._archival_test_finished()
        self.assertEqual(widgets.mixin.messages, quick.mixin.messages)
        self.assertEqual(widgets.mixin._archival_summary, quick.mixin._archival_summary)
        self.assertEqual(widgets.mixin._archival_summary.run_id, "run-1")
        self.assertTrue(all("归档" in message for message in widgets.mixin.messages))


if __name__ == "__main__":
    unittest.main()
