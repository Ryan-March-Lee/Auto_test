"""worker 工厂：把页面冻结的显式校准输入来源交给对应 worker。"""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication

from application.dto.measurement_requests import StageResultDigest
from application.dto.measurement_results import MeasurementType
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind
from presentation.qt.measurement_worker_factories import (
    build_measurement_worker_factories,
)
from presentation.qt.workers import (
    AmplifierWorker,
    CableLossWorker,
    DriverMappingWorker,
)


def _prepared_run():
    return type(
        "PreparedRun",
        (),
        {
            "run_id": "run-factory",
            "run_directory": "runs/run-factory",
            "run_repository": object(),
            "hardware_connection_path": lambda self: None,
        },
    )()


def _measurement_factories():
    return {
        "create_cable_loss_measurement": Mock(name="create_cable_loss_measurement"),
        "create_driver_mapping_measurement": Mock(name="create_driver_mapping_measurement"),
        "create_amplifier_measurement": Mock(name="create_amplifier_measurement"),
    }


class WorkerFactoryCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QCoreApplication.instance() or QCoreApplication([])

    def test_driver_mapping_factory_forwards_the_cable_loss_path(self):
        cable = Path("test_results") / "cable_loss" / "a.json"
        digest = StageResultDigest(sha256="a" * 64, size_bytes=128)
        command = MeasurementCommand(
            "config.json",
            _prepared_run(),
            cable_loss_path=cable,
            cable_loss_digest=digest,
        )

        worker = build_measurement_worker_factories(measurement_factories=_measurement_factories())[MeasurementKind.DRIVER_MAPPING](
            command
        )

        self.assertIs(worker.prepared_run, command.prepared_run)
        self.assertEqual(worker.cable_loss_path, cable)
        self.assertEqual(worker.cable_loss_digest, digest)

    def test_amplifier_factory_forwards_both_calibration_paths(self):
        cable = Path("test_results") / "cable_loss" / "a.json"
        mapping = Path("test_results") / "driver_mapping" / "b.json"
        cable_digest = StageResultDigest(sha256="a" * 64, size_bytes=128)
        mapping_digest = StageResultDigest(sha256="b" * 64, size_bytes=256)
        command = MeasurementCommand(
            "config.json",
            _prepared_run(),
            cable_loss_path=cable,
            driver_mapping_path=mapping,
            cable_loss_digest=cable_digest,
            driver_mapping_digest=mapping_digest,
        )

        worker = build_measurement_worker_factories(measurement_factories=_measurement_factories())[MeasurementKind.AMPLIFIER](
            command
        )

        self.assertEqual(worker.cable_loss_path, cable)
        self.assertEqual(worker.driver_mapping_path, mapping)
        self.assertEqual(worker.cable_loss_digest, cable_digest)
        self.assertEqual(worker.driver_mapping_digest, mapping_digest)

    def test_commands_without_selections_keep_the_run_reference_fallback(self):
        command = MeasurementCommand("config.json", _prepared_run())
        factories = build_measurement_worker_factories(measurement_factories=_measurement_factories())

        mapping_worker = factories[MeasurementKind.DRIVER_MAPPING](command)
        amplifier_worker = factories[MeasurementKind.AMPLIFIER](command)

        self.assertIsNone(mapping_worker.cable_loss_path)
        self.assertIsNone(mapping_worker.cable_loss_digest)
        self.assertIsNone(amplifier_worker.cable_loss_path)
        self.assertIsNone(amplifier_worker.cable_loss_digest)
        self.assertIsNone(amplifier_worker.driver_mapping_path)
        self.assertIsNone(amplifier_worker.driver_mapping_digest)

    def test_command_requires_a_prepared_run(self):
        with self.assertRaisesRegex(ValueError, "必须携带运行契约"):
            MeasurementCommand("config.json")

    def test_unknown_execution_mode_is_no_longer_accepted(self):
        with self.assertRaises(TypeError):
            MeasurementCommand("config.json", _prepared_run(), mode="simulation")


class SimulatedDispatchFactoryTests(unittest.TestCase):
    """仿真运行分派：激活阶段、注入仿真路径与快放 sleep_fn。"""

    class _Port:
        def __init__(self, *, fail=False):
            self.activated = []
            self.fail = fail

        def activate(self, measurement_type):
            if self.fail:
                raise ValueError("端口激活失败")
            self.activated.append(measurement_type)

    class _Context:
        def __init__(self, port):
            self.port = port
            self.paths = object()
            self.time_scale = 50

    @classmethod
    def setUpClass(cls):
        cls.qt_app = QCoreApplication.instance() or QCoreApplication([])

    def _factories(self, port):
        context = self._Context(port)
        self.measurements = _measurement_factories()
        return build_measurement_worker_factories(
            measurement_factories=self.measurements,
            simulated_context_provider=lambda: context,
        ), context

    def test_each_kind_activates_its_measurement_type_and_injects_simulation_paths(self):
        cases = (
            (MeasurementKind.CABLE_LOSS, MeasurementType.CABLE_LOSS, CableLossWorker),
            (
                MeasurementKind.DRIVER_MAPPING,
                MeasurementType.DRIVER_POWER_MAPPING,
                DriverMappingWorker,
            ),
            (MeasurementKind.AMPLIFIER, MeasurementType.AMPLIFIER, AmplifierWorker),
        )
        for kind, measurement_type, worker_type in cases:
            with self.subTest(kind=kind.value):
                port = self._Port()
                factories, context = self._factories(port)
                worker = factories[kind](MeasurementCommand("config.json", _prepared_run()))
                self.assertIsInstance(worker, worker_type)
                self.assertEqual(port.activated, [measurement_type])
                self.assertIs(
                    worker.measurement_factory.keywords["paths"], context.paths
                )
                self.assertIn(
                    worker.measurement_factory.func,
                    self.measurements.values(),
                )

    def test_time_scale_only_shortens_sleeps(self):
        port = self._Port()
        factories, _context = self._factories(port)
        worker = factories[MeasurementKind.CABLE_LOSS](
            MeasurementCommand("config.json", _prepared_run())
        )
        with patch("time.sleep") as sleeper:
            worker.sleep_fn(10)
        sleeper.assert_called_once_with(0.2)

    def test_simulation_wait_is_woken_by_the_shared_cancellation_token(self):
        from threading import Event, Thread

        port = self._Port()
        factories, _context = self._factories(port)
        worker = factories[MeasurementKind.CABLE_LOSS](
            MeasurementCommand("config.json", _prepared_run())
        )
        token = worker.cancellation_token
        entered = Event()
        outcome = []

        def wait():
            entered.set()
            try:
                worker.sleep_fn.wait_cancellable(10, token)
            except Exception as error:
                outcome.append(getattr(error, "reason", str(error)))

        thread = Thread(target=wait)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            token.request_stop(reason="仿真停止")
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(outcome, ["仿真停止"])
        finally:
            token.request_stop()
            thread.join(1)

    def test_activation_failure_happens_before_a_worker_is_returned(self):
        factories, _context = self._factories(self._Port(fail=True))
        with self.assertRaisesRegex(ValueError, "激活失败"):
            factories[MeasurementKind.AMPLIFIER](
                MeasurementCommand("config.json", _prepared_run())
            )

    def test_formal_factories_are_unchanged_without_a_simulated_context(self):
        measurements = _measurement_factories()
        factories = build_measurement_worker_factories(
            measurement_factories=measurements,
            simulated_context_provider=lambda: None,
        )
        worker = factories[MeasurementKind.CABLE_LOSS](
            MeasurementCommand("config.json", _prepared_run())
        )
        self.assertIs(
            worker.measurement_factory, measurements["create_cable_loss_measurement"]
        )
        self.assertIsNone(worker.sleep_fn)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
