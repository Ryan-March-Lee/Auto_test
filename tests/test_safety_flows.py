import unittest

from application.errors import ErrorCategory
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    SafetyCleanupError,
)
from instrument.session import InstrumentSessionError, ManagedInstrumentSession
from instrument.safety import (
    InstrumentSafetyError,
    close_accepts_safety_flags,
    shutdown_instruments,
)
from instrument.flow import (
    SafetyCleanupAdapter,
    SafetyShutdownError,
    SafetyShutdownFlow,
)
from instrument.simulation import (
    CommandRecorder,
    SimulatedPowerSupply,
    SimulatedSignalGenerator,
    SimulatedSpectrumAnalyzer,
)
from tests.fakes import MainAmplifierPowerTestDouble


class SafetyFlowTests(unittest.TestCase):
    def setUp(self):
        self.recorder = CommandRecorder()

    def test_shutdown_aggregates_errors_and_is_idempotent_after_success(self):
        signal = SimulatedSignalGenerator(self.recorder)
        signal.connect()
        signal.prepared = True
        signal.set_rf_enabled(True)
        events = []
        flow = SafetyShutdownFlow(
            rf_off=lambda: events.append("rf_off"),
            power_off=lambda: events.append("power_off"),
            close=lambda **_flags: events.append("close") or [],
        )
        flow.run()
        flow.run()
        self.assertEqual(events, ["rf_off", "power_off", "close"])

    def test_shutdown_reports_all_failures(self):
        flow = SafetyShutdownFlow(
            rf_off=lambda: (_ for _ in ()).throw(RuntimeError("rf")),
            power_off=lambda: (_ for _ in ()).throw(RuntimeError("power")),
            close=lambda **_flags: [RuntimeError("close")],
        )
        with self.assertRaises(SafetyShutdownError) as raised:
            flow.run()
        self.assertEqual([str(error) for error in raised.exception.errors], ["rf", "power", "close"])
        # 每个失败动作都必须能被追溯到具体安全动作，而不是只剩一串消息。
        self.assertEqual(
            raised.exception.actions, ("rf_output", "power_supplies", "resources")
        )
        self.assertEqual(
            [item.describe() for item in raised.exception.failures],
            ["rf_output: rf", "power_supplies: power", "resources: close"],
        )

    def test_direct_base_exception_propagates_without_starting_later_actions(self):
        events = []
        interrupted = KeyboardInterrupt("operator interrupt")

        def rf_off():
            events.append("rf_off")
            raise interrupted

        flow = SafetyShutdownFlow(
            rf_off=rf_off,
            power_off=lambda: events.append("power_off"),
            close=lambda **_flags: events.append("close") or [],
        )
        with self.assertRaises(KeyboardInterrupt) as raised:
            flow.run()
        self.assertIs(raised.exception, interrupted)
        self.assertEqual(events, ["rf_off"])

    def test_flow_can_release_resources_after_a_borrowed_cleanup(self):
        events = []
        flow = SafetyShutdownFlow(
            rf_off=lambda: events.append("rf_off"),
            power_off=lambda: events.append("power_off"),
            close=lambda **_flags: events.append("close") or [],
        )
        flow.run(close_resource=False)
        flow.run(close_resource=True)
        self.assertEqual(events, ["rf_off", "power_off", "rf_off", "power_off", "close"])

    def test_shutdown_can_leave_borrowed_resource_open(self):
        events = []
        flow = SafetyShutdownFlow(
            rf_off=lambda: events.append("rf_off"),
            power_off=lambda: events.append("power_off"),
            close=lambda **_flags: events.append("close") or [],
        )
        flow.run(close_resource=False)
        self.assertEqual(events, ["rf_off", "power_off"])

    def test_shutdown_still_closes_legacy_connections_after_power_failure(self):
        events = []

        def power_off():
            events.append("power_off")
            raise RuntimeError("power")

        def legacy_close(*, close_rf):
            events.append(("close", close_rf))
            return []

        flow = SafetyShutdownFlow(
            rf_off=lambda: events.append("rf_off"),
            power_off=power_off,
            close=legacy_close,
        )
        with self.assertRaises(SafetyShutdownError):
            flow.run()
        self.assertEqual(events, ["rf_off", "power_off", ("close", False)])


class SafetyCloseCallFormTests(unittest.TestCase):
    """关闭回调的调用形式按签名判定，不靠捕获 TypeError 猜测签名。"""

    def test_close_accepts_safety_flags_detects_both_conventions(self):
        self.assertTrue(close_accepts_safety_flags(lambda **_: None))
        self.assertTrue(close_accepts_safety_flags(lambda *, rf_safe, power_safe: None))
        self.assertTrue(close_accepts_safety_flags(lambda rf_safe, power_safe: None))
        self.assertFalse(close_accepts_safety_flags(lambda *, rf_safe: None))
        self.assertFalse(close_accepts_safety_flags(lambda *, power_safe: None))
        self.assertFalse(close_accepts_safety_flags(lambda *, close_rf: None))
        self.assertFalse(close_accepts_safety_flags(lambda: None))
        self.assertFalse(close_accepts_safety_flags(lambda rf_safe, power_safe, /: None))
        self.assertFalse(
            close_accepts_safety_flags(lambda rf_safe, power_safe, /, **_: None)
        )

    def test_flagged_close_type_error_is_reported_once_without_retry(self):
        calls = []

        def close(*, rf_safe, power_safe):
            calls.append((rf_safe, power_safe))
            raise TypeError("device write rejected")

        flow = SafetyShutdownFlow(rf_off=lambda: None, close=close)
        with self.assertRaises(SafetyShutdownError) as raised:
            flow.run()

        self.assertEqual(
            [str(error) for error in raised.exception.errors], ["device write rejected"]
        )
        self.assertEqual(calls, [(True, True)])

    def test_legacy_close_still_receives_close_rf_flag(self):
        calls = []

        flow = SafetyShutdownFlow(
            rf_off=lambda: None, close=lambda *, close_rf: calls.append(close_rf) or []
        )
        flow.run()

        self.assertEqual(calls, [False])

    def test_legacy_close_is_skipped_when_rf_close_failed(self):
        calls = []

        def close(*, close_rf):
            calls.append(close_rf)
            return []

        flow = SafetyShutdownFlow(
            rf_off=lambda: (_ for _ in ()).throw(RuntimeError("rf")), close=close
        )
        with self.assertRaises(SafetyShutdownError):
            flow.run()

        self.assertEqual(calls, [])

    def test_legacy_close_type_error_is_reported_as_is(self):
        def close(*, close_rf):
            raise TypeError("close_all rejected")

        flow = SafetyShutdownFlow(close=close)
        with self.assertRaises(SafetyShutdownError) as raised:
            flow.run()

        self.assertEqual([str(error) for error in raised.exception.errors], ["close_all rejected"])

    def test_positional_only_close_rf_is_not_called_with_a_keyword(self):
        for accepts_kwargs in (False, True):
            with self.subTest(accepts_kwargs=accepts_kwargs):
                calls = []

                if accepts_kwargs:
                    def close(rf_safe=True, power_safe=True, close_rf=True, /, **kwargs):
                        calls.append((rf_safe, power_safe, close_rf, kwargs))
                        return []
                else:
                    def close(close_rf, /):
                        calls.append(close_rf)
                        return []

                if accepts_kwargs:
                    SafetyShutdownFlow(close=close).run()
                    self.assertEqual(calls, [(True, True, True, {})])
                else:
                    with self.assertRaises(SafetyShutdownError) as raised:
                        SafetyShutdownFlow(close=close).run()
                    self.assertEqual(raised.exception.actions, ("resources",))
                    self.assertEqual(calls, [])


class ShutdownInstrumentCallFormTests(unittest.TestCase):
    def test_flagged_close_type_error_is_not_retried(self):
        calls = []

        def close(*, rf_safe, power_safe):
            calls.append((rf_safe, power_safe))
            raise TypeError("device rejected")

        with self.assertRaises(InstrumentSafetyError) as raised:
            shutdown_instruments(rf_off=lambda: None, close=close)

        self.assertEqual(calls, [(True, True)])
        self.assertEqual([str(error) for error in raised.exception.errors], ["device rejected"])

    def test_close_without_flags_is_called_once(self):
        calls = []

        def close():
            calls.append("closed")
            return []

        shutdown_instruments(rf_off=lambda: None, close=close)

        self.assertEqual(calls, ["closed"])

    def test_close_without_safety_flags_is_skipped_when_rf_close_failed(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                calls = []

                if legacy:
                    def close(*, close_rf):
                        calls.append(close_rf)
                        return []
                else:
                    def close():
                        calls.append("closed")
                        return []

                with self.assertRaises(InstrumentSafetyError) as raised:
                    shutdown_instruments(
                        rf_off=lambda: (_ for _ in ()).throw(RuntimeError("rf")),
                        close=close,
                    )
                self.assertEqual(raised.exception.actions, ("rf_output",))
                self.assertEqual(calls, [])


class _CleanupController:
    """只实现安全清理所需能力，不构造任何 VISA 对象。"""

    def __init__(self, *, has_signal_generator=True, rf_error=None, close_errors=(), close_error=None):
        if has_signal_generator:
            self.signal_gen = object()
        self.rf_error = rf_error
        self.close_errors = list(close_errors)
        self.close_error = close_error
        self.events = []

    def rf_output_off(self):
        self.events.append("rf_off")
        if self.rf_error is not None:
            raise self.rf_error

    def close_all(self, *, close_rf):
        self.events.append(("close", close_rf))
        if self.close_error is not None:
            raise self.close_error
        return list(self.close_errors)


class SafetyCleanupAdapterTests(unittest.TestCase):
    def test_cleanup_reports_each_step_in_rf_power_resource_order(self):
        controller = _CleanupController()
        record = SafetyCleanupAdapter(controller).cleanup(
            power_cleanup=lambda: controller.events.append("power_off")
        )

        self.assertIsInstance(record, CleanupRecord)
        self.assertTrue(record.succeeded)
        self.assertEqual(record.rf_output, CleanupStepStatus.PERFORMED)
        self.assertEqual(record.power_supplies, CleanupStepStatus.PERFORMED)
        self.assertEqual(record.resources, CleanupStepStatus.PERFORMED)
        self.assertEqual(controller.events, ["rf_off", "power_off", ("close", False)])

    def test_power_failure_is_recorded_and_resource_release_continues(self):
        controller = _CleanupController()

        def power_off():
            controller.events.append("power_off")
            raise RuntimeError("power")

        with self.assertRaises(SafetyCleanupError) as raised:
            SafetyCleanupAdapter(controller).cleanup(power_cleanup=power_off)

        record = raised.exception.record
        self.assertFalse(record.succeeded)
        self.assertEqual(record.rf_output, CleanupStepStatus.PERFORMED)
        self.assertEqual(record.power_supplies, CleanupStepStatus.FAILED)
        self.assertEqual(record.resources, CleanupStepStatus.PERFORMED)
        self.assertEqual(record.errors, ("power",))
        self.assertEqual(controller.events, ["rf_off", "power_off", ("close", False)])

    def test_rf_failure_keeps_connection_open_and_marks_resource_skipped(self):
        controller = _CleanupController(rf_error=RuntimeError("rf"))

        with self.assertRaises(SafetyCleanupError) as raised:
            SafetyCleanupAdapter(controller).cleanup()

        record = raised.exception.record
        self.assertEqual(record.rf_output, CleanupStepStatus.FAILED)
        self.assertEqual(record.resources, CleanupStepStatus.SKIPPED)
        self.assertIn("rf", record.errors)
        self.assertEqual(controller.events, ["rf_off"])

    def test_signal_generator_probe_failure_is_recorded_and_power_cleanup_continues(self):
        events = []
        probe_error = RuntimeError("signal generator probe failed")

        class _Controller:
            @property
            def signal_gen(self):
                raise probe_error

            def close_all(self, *, close_rf):  # pragma: no cover - RF 未确认时保留连接
                events.append(("close", close_rf))
                return []

        with self.assertRaises(SafetyCleanupError) as raised:
            SafetyCleanupAdapter(_Controller()).cleanup(
                power_cleanup=lambda: events.append("power_off")
            )

        record = raised.exception.record
        self.assertEqual(record.rf_output, CleanupStepStatus.FAILED)
        self.assertEqual(record.power_supplies, CleanupStepStatus.PERFORMED)
        self.assertEqual(record.resources, CleanupStepStatus.SKIPPED)
        self.assertEqual(record.errors, ("signal generator probe failed",))
        self.assertIs(raised.exception.__cause__, probe_error)
        self.assertEqual(events, ["power_off"])

    def test_none_signal_generator_is_skipped_and_resource_release_continues(self):
        events = []

        class _Controller:
            signal_gen = None

            def close_all(self, *, close_rf):
                events.append(("close", close_rf))
                return []

        record = SafetyCleanupAdapter(_Controller()).cleanup()

        self.assertTrue(record.succeeded)
        self.assertEqual(record.rf_output, CleanupStepStatus.SKIPPED)
        self.assertEqual(record.resources, CleanupStepStatus.PERFORMED)
        self.assertEqual(events, [("close", False)])

    def test_connection_errors_are_reported_as_failed_resources(self):
        controller = _CleanupController(close_errors=[RuntimeError("close")])

        with self.assertRaises(SafetyCleanupError) as raised:
            SafetyCleanupAdapter(controller).cleanup()

        record = raised.exception.record
        self.assertEqual(record.resources, CleanupStepStatus.FAILED)
        self.assertEqual(record.errors, ("close",))

    def test_close_all_type_error_is_reported_verbatim_without_retry(self):
        controller = _CleanupController(close_error=TypeError("device write rejected"))

        with self.assertRaises(SafetyCleanupError) as raised:
            SafetyCleanupAdapter(controller).cleanup()

        record = raised.exception.record
        self.assertEqual(record.resources, CleanupStepStatus.FAILED)
        self.assertEqual(record.errors, ("device write rejected",))
        self.assertEqual(controller.events, ["rf_off", ("close", False)])

    def test_borrowed_resource_and_absent_devices_are_marked_skipped(self):
        controller = _CleanupController(has_signal_generator=False)

        record = SafetyCleanupAdapter(controller).cleanup(release_resources=False)

        self.assertTrue(record.succeeded)
        self.assertEqual(record.rf_output, CleanupStepStatus.SKIPPED)
        self.assertEqual(record.power_supplies, CleanupStepStatus.SKIPPED)
        self.assertEqual(record.resources, CleanupStepStatus.SKIPPED)
        self.assertEqual(controller.events, [])

    def test_record_document_is_plain_and_serializable(self):
        record = SafetyCleanupAdapter(_CleanupController()).cleanup()
        self.assertEqual(
            record.to_dict(),
            {
                "rf_output": "performed",
                "power_supplies": "skipped",
                "resources": "performed",
                "errors": [],
                "failures": [],
                "succeeded": True,
            },
        )


class CleanupAggregationTests(unittest.TestCase):
    """多故障聚合与重复清理：每个失败动作都要留下记录。"""

    def test_adapter_records_every_failed_action_with_its_name(self):
        controller = _CleanupController(rf_error=RuntimeError("rf"))

        def power_off():
            raise RuntimeError("power")

        with self.assertRaises(SafetyCleanupError) as raised:
            SafetyCleanupAdapter(controller).cleanup(power_cleanup=power_off)

        record = raised.exception.record
        self.assertEqual(record.rf_output, CleanupStepStatus.FAILED)
        self.assertEqual(record.power_supplies, CleanupStepStatus.FAILED)
        # RF 未确认关闭时保留连接，既不清理也不谎报成功。
        self.assertEqual(record.resources, CleanupStepStatus.SKIPPED)
        self.assertEqual(raised.exception.actions, ("rf_output", "power_supplies"))
        self.assertEqual(
            record.to_dict()["failures"],
            [
                {"action": "rf_output", "message": "rf"},
                {"action": "power_supplies", "message": "power"},
            ],
        )
        self.assertEqual(controller.events, ["rf_off"])

    def test_adapter_can_be_repeated_after_a_failed_cleanup(self):
        controller = _CleanupController(close_errors=[RuntimeError("close")])
        adapter = SafetyCleanupAdapter(controller)

        with self.assertRaises(SafetyCleanupError):
            adapter.cleanup()

        # 设备恢复后重复清理：动作重新执行，并得到完整成功记录。
        controller.close_errors = []
        record = adapter.cleanup()
        self.assertTrue(record.succeeded)
        self.assertEqual(record.errors, ())
        self.assertEqual(record.failures, ())
        self.assertEqual(
            controller.events,
            ["rf_off", ("close", False), "rf_off", ("close", False)],
        )

    def test_failed_flow_retries_every_action_on_the_next_run(self):
        attempts = {"rf": 0, "power": 0}

        def rf_off():
            attempts["rf"] += 1
            if attempts["rf"] == 1:
                raise RuntimeError("rf")

        def power_off():
            attempts["power"] += 1
            if attempts["power"] == 1:
                raise RuntimeError("power")

        flow = SafetyShutdownFlow(
            rf_off=rf_off, power_off=power_off, close=lambda **_flags: []
        )
        with self.assertRaises(SafetyShutdownError) as raised:
            flow.run()
        self.assertEqual(raised.exception.actions, ("rf_output", "power_supplies"))

        flow.run()
        self.assertEqual(attempts, {"rf": 2, "power": 2})

    def test_session_cleanup_error_records_the_failed_actions(self):
        recorder = CommandRecorder()
        signal = SimulatedSignalGenerator(recorder)
        session = ManagedInstrumentSession(
            signal,
            SimulatedSpectrumAnalyzer(recorder=recorder),
            SimulatedPowerSupply(recorder),
            ("A", "B"),
        )
        session.validate()
        session.connect()
        session.prepare()
        signal.inject_failure("rf_off")

        with self.assertRaises(InstrumentSessionError) as raised:
            session.close()

        self.assertEqual(raised.exception.actions, ("rf_output",))
        self.assertEqual(raised.exception.category, ErrorCategory.CLEANUP)


class _CleanupEntryHarness:
    """用同一组动作替身运行三个公开清理入口。"""

    error_types = {
        "shutdown": InstrumentSafetyError,
        "flow": SafetyShutdownError,
        "adapter": SafetyCleanupError,
    }

    def __init__(self, *, rf_error=None, power_error=None, close_errors=(), close_error=None):
        self.rf_error = rf_error
        self.power_error = power_error
        self.close_errors = list(close_errors)
        self.close_error = close_error
        self._flow = None
        self.events = []

    def rf_off(self):
        self.events.append("rf_off")
        if self.rf_error is not None:
            raise self.rf_error

    def power_off(self):
        self.events.append("power_off")
        if self.power_error is not None:
            raise self.power_error

    def close(self, *, rf_safe=True, power_safe=True):
        if not rf_safe:
            # 资源所有者执行统一内核的所有权决策：RF 未确认时保留连接。
            return []
        self.events.append("close")
        if self.close_error is not None:
            raise self.close_error
        return list(self.close_errors)

    def run(self, entry, *, release_resource=True):
        close = self.close if release_resource else None
        if entry == "shutdown":
            shutdown_instruments(
                rf_off=self.rf_off, power_off=self.power_off, close=close
            )
        elif entry == "flow":
            if self._flow is None:
                self._flow = SafetyShutdownFlow(
                    rf_off=self.rf_off, power_off=self.power_off, close=close
                )
            self._flow.run(close_resource=release_resource)
        elif entry == "adapter":
            class _Controller:
                signal_gen = object()

                def rf_output_off(inner_self):
                    harness.rf_off()

                def close_all(inner_self, *, close_rf):
                    return harness.close()

            harness = self
            SafetyCleanupAdapter(_Controller()).cleanup(
                power_cleanup=self.power_off, release_resources=release_resource
            )
        else:  # pragma: no cover - 测试矩阵入口由常量限定
            raise AssertionError(f"未知清理入口: {entry}")


class CleanupEntryEquivalenceTests(unittest.TestCase):
    """三个入口共享设备层行为矩阵，所有权由调用参数显式表达。"""

    entries = ("shutdown", "flow", "adapter")

    def invoke(self, harness, entry, *, release_resource=True):
        try:
            harness.run(entry, release_resource=release_resource)
        except harness.error_types[entry] as error:
            return error
        self.fail(f"{entry} 未报告注入的清理失败")

    def test_all_entries_run_rf_power_resources_in_order(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                harness = _CleanupEntryHarness()
                harness.run(entry)
                self.assertEqual(harness.events, ["rf_off", "power_off", "close"])

    def test_power_failure_is_aggregated_and_resources_still_close(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                error = RuntimeError("power")
                harness = _CleanupEntryHarness(power_error=error)
                raised = self.invoke(harness, entry)
                self.assertEqual(raised.actions, ("power_supplies",))
                self.assertIs(raised.__cause__, error)
                self.assertEqual(harness.events, ["rf_off", "power_off", "close"])

    def test_returned_resource_errors_are_all_aggregated(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                errors = [RuntimeError("close-1"), RuntimeError("close-2")]
                harness = _CleanupEntryHarness(close_errors=errors)
                raised = self.invoke(harness, entry)
                self.assertEqual(raised.actions, ("resources", "resources"))
                self.assertEqual(tuple(raised.errors), tuple(errors))

    def test_returned_base_exceptions_are_preserved_as_failure_facts(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                errors = [KeyboardInterrupt("interrupted"), SystemExit("exiting")]
                harness = _CleanupEntryHarness(close_errors=errors)
                raised = self.invoke(harness, entry)
                self.assertEqual(raised.actions, ("resources", "resources"))
                self.assertEqual(tuple(raised.errors), tuple(errors))

    def test_rf_failure_keeps_owned_connection_open(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                harness = _CleanupEntryHarness(rf_error=RuntimeError("rf"))
                raised = self.invoke(harness, entry)
                self.assertEqual(raised.actions, ("rf_output",))
                self.assertEqual(harness.events, ["rf_off", "power_off"])

    def test_borrowed_resources_are_never_closed(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                harness = _CleanupEntryHarness()
                harness.run(entry, release_resource=False)
                self.assertEqual(harness.events, ["rf_off", "power_off"])

    def test_failed_resource_release_is_retried(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                harness = _CleanupEntryHarness(close_errors=[RuntimeError("close")])
                self.invoke(harness, entry)
                harness.close_errors.clear()
                harness.run(entry)
                self.assertEqual(
                    harness.events,
                    ["rf_off", "power_off", "close", "rf_off", "power_off", "close"],
                )

    def test_success_repeat_policy_is_explicit_for_each_entry(self):
        for entry in self.entries:
            with self.subTest(entry=entry):
                harness = _CleanupEntryHarness()
                harness.run(entry)
                harness.run(entry)
                expected = ["rf_off", "power_off", "close"]
                if entry != "flow":
                    expected *= 2
                self.assertEqual(harness.events, expected)

    def test_zero_argument_close_is_supported_by_kernel_and_compatibility_entry(self):
        for entry in ("shutdown", "flow"):
            with self.subTest(entry=entry):
                calls = []

                def close():
                    calls.append("close")
                    return []

                if entry == "shutdown":
                    shutdown_instruments(rf_off=lambda: None, close=close)
                else:
                    SafetyShutdownFlow(rf_off=lambda: None, close=close).run()
                self.assertEqual(calls, ["close"])


class ResumeStartupSafetyCleanupFlowTests(unittest.TestCase):
    """S3.2 启动失败与同一租约清理衔接：真实 ``SafetyCleanupAdapter`` 保证 RF->电源->连接 顺序。"""

    def test_gate_power_on_failure_uses_real_safety_cleanup_adapter_before_lease_exit(self):
        import tempfile
        import json
        from pathlib import Path

        from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
        from application.ports.measurement_session import ReconnectableMeasurementSessionBinding
        from application.resume.safety_gate import ExplicitContinueRequest, ResumeSafetyGate, ResumeStartupFailureError
        from domain.resume.models import (
            AttemptOutcome,
            AttemptRecord,
            InterruptionKind,
            InterruptionRecord,
            PlannedMeasurementGrid,
            StageTaskIdentity,
        )
        from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        events: list[str] = []

        class _Port(MainAmplifierPowerTestDouble):
            signal_gen = object()

            def set_power(self, p):
                events.append(("set_power", p))

            def rf_output_off(self):
                events.append("rf_off")

            def power_off_sequence(self):
                events.append("power_off")

            def setup_dut_power(self):
                events.append("setup_dut")

            def power_on_sequence(self):
                events.append("power_on_start")
                raise RuntimeError("dut rail fault")

            def close_all(self, *, close_rf=False):
                events.append(("close", close_rf))
                return []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SqliteResumeStore.for_production(root / "resume.sqlite3")
            run_id = "20261226T130000Z_flowtest"
            sid = f"{run_id}:amplifier"
            grid = PlannedMeasurementGrid(
                stage_task_id=sid, stage="amplifier", frequencies=(1.0, 2.0), power_points_dbm=(-10.0, -5.0)
            )
            cfg = json.dumps({"driver_mode": {"enabled": False}, "other_parameters": {"settle_delay_s": 0.0}}).encode()
            store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(run_id, "amplifier"),
                    grid=grid,
                    created_at="2026-12-26T13:00:00Z",
                    frozen_documents=(FrozenDocument(stage_task_id=sid, kind=FrozenDocumentKind.CONFIG, schema_version="stage-config/1.0", body=cfg),),
                )
            )
            store.save_attempt(
                sid,
                AttemptRecord(
                    stage_task_id=sid,
                    attempt_id=1,
                    started_at="2026-12-26T13:00:01Z",
                    ended_at="2026-12-26T13:00:02Z",
                    outcome=AttemptOutcome.STOPPED,
                    interruption=InterruptionRecord(
                        stage_task_id=sid,
                        attempt_id=1,
                        started_at="2026-12-26T13:00:01Z",
                        interrupted_at="2026-12-26T13:00:02Z",
                        time_known=True,
                        reason_known=True,
                        kind=InterruptionKind.MANUAL_STOP,
                        abnormal=False,
                    ),
                ),
            )
            port = _Port()
            session = ReconnectableMeasurementSessionBinding(port, SafetyCleanupAdapter(port))
            gate = ResumeSafetyGate(
                store=store,
                ownership=ResumeSessionOwnership(root),
                session_factory=lambda req: session,
                grid=grid,
                sleep_fn=lambda s: None,
            )
            opts = ExplicitContinueRequest(
                stage_task_id=sid,
                explicit_user_continue=True,
                instrument_connection_verified=True,
                wiring_confirmed=True,
                power_confirmed=True,
                configuration_confirmed=True,
                calibration_confirmed=True,
                communication_recovered=True,
                protection_cause_cleared=True,
                device_actual_safety_confirmed=True,
                dut_confirmed=True,
                original_data_applicable=True,
            )
            measured = []
            with self.assertRaises(ResumeStartupFailureError) as raised:
                gate.explicit_continue(opts, measure=lambda ctx: measured.append(ctx))

        self.assertIn("未开测", str(raised.exception))
        self.assertEqual(measured, [])
        # 安全启动阶段 set_power 低值在 power_on 之前；失败后清理严格 rf_off -> power_off -> close。
        idx_safe_power = next(i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "set_power")
        self.assertEqual(events[idx_safe_power][1], -40.0)
        self.assertLess(idx_safe_power, events.index("power_on_start"))
        idx_pw_start = events.index("power_on_start")
        idx_rf = events.index("rf_off", idx_pw_start)
        idx_pw = events.index("power_off", idx_rf)
        idx_close = next(i for i, e in enumerate(events) if i > idx_pw and isinstance(e, tuple) and e[0] == "close")
        self.assertLess(idx_rf, idx_pw)
        self.assertLess(idx_pw, idx_close)
        self.assertIsInstance(raised.exception.__cause__, RuntimeError)
        self.assertIn("dut rail fault", str(raised.exception.__cause__))


if __name__ == "__main__":
    unittest.main()
