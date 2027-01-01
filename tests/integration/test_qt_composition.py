"""PG-04 C4/C5：app 组合根显式绑定运行工厂与窗口基础设施。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication

from app.qt_composition import (
    build_coordinator_factory_kwargs,
    build_coordinator_kwargs,
    build_device_scanner_factory,
    build_instrument_worker_factories,
    build_runtime_factories,
    build_simulation_history_service_factory,
    build_stage_result_adoption,
    default_paths,
)
from application.dto.device_registration import DeviceRegistrationRequest
from application.dto.prepared_run import PreparedRun
from application.ports.device_discovery import SCAN_MODE_NETWORK, SCAN_MODE_SIMULATED
from domain.instruments.models import InstrumentEndpoint, InstrumentIdentity
from infrastructure.filesystem.paths import DEFAULT_PATHS, PathService
from presentation.qt.coordinator_factories import CoordinatorFactories
from presentation.qt.workers import (
    AmplifierWorker,
    CableLossWorker,
    DriverMappingWorker,
    InstrumentRecoveryWorker,
    InstrumentWorker,
)


class QtCompositionFactoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QCoreApplication.instance() or QCoreApplication([])

    def test_composition_root_binds_real_adapters_and_all_measurement_factories(self):
        factories = build_runtime_factories()
        self.assertIsInstance(factories, CoordinatorFactories)
        self.assertEqual(factories.run_preparation.__class__.__name__, "GuiRunPreparation")
        self.assertTrue(callable(factories.simulation_port))
        self.assertEqual(
            set(factories.measurement_workers(simulated_context_provider=None)),
            {"cable_loss", "driver_mapping", "amplifier"},
        )

    def test_coordinator_kwargs_include_every_required_factory(self):
        kwargs = build_coordinator_factory_kwargs()
        self.assertEqual(
            set(kwargs),
            {
                "factories",
                "instrument_worker_factory",
                "instrument_recovery_worker_factory",
            },
        )

    def test_window_entry_kwargs_include_all_explicit_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            kwargs = build_coordinator_kwargs(paths, config_path=paths.config_file)

            self.assertEqual(
                set(kwargs),
                {
                    "factories",
                    "instrument_worker_factory",
                    "instrument_recovery_worker_factory",
                    "paths",
                    "config_path",
                    "configuration_snapshots",
                    "stage_result_adoption_factory",
                    "mock_paths",
                    "gui_data_service",
                    "configuration_template",
                    "configuration_migration_preview",
                    "configuration_migration_execute_root",
                    "configuration_migration_execute_snapshot",
                },
            )
            self.assertIs(kwargs["paths"], paths)
            self.assertEqual(kwargs["config_path"], paths.config_file)
            self.assertTrue(callable(kwargs["configuration_template"]))
            self.assertTrue(callable(kwargs["stage_result_adoption_factory"]))
            self.assertTrue(callable(kwargs["configuration_migration_preview"]))
            self.assertTrue(callable(kwargs["configuration_migration_execute_root"]))
            self.assertTrue(callable(kwargs["configuration_migration_execute_snapshot"]))

    def test_default_paths_are_owned_by_the_application_composition_root(self):
        self.assertIs(default_paths(), DEFAULT_PATHS)

    def test_window_registration_uses_supplied_paths_and_scanning_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            service = build_coordinator_kwargs(paths, include_device_registration=True)[
                "device_registration"
            ]
            raw_idn = "Ceyear,4082F,12345678,1.0"
            identity = InstrumentIdentity.from_idn(raw_idn)
            request = DeviceRegistrationRequest(
                identity, raw_idn, "spectrum_analyzer", InstrumentEndpoint("192.0.2.5"),
                SCAN_MODE_NETWORK,
            )
            scanner_factory = build_device_scanner_factory(paths)
            self.assertFalse(paths.instruments_file.exists())
            service.register(request)
            before = paths.instruments_file.read_bytes()

            with patch("app.qt_composition.InstrumentRegistry.register_new") as register:
                result = scanner_factory(SCAN_MODE_SIMULATED).scan("192.0.2.5/32")
                register.assert_not_called()
            self.assertTrue(any(device.registered and device.device_key == identity.device_key
                                for device in result.devices))
            self.assertEqual(paths.instruments_file.read_bytes(), before)

    def test_simulation_history_factory_keeps_the_simulation_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            service = build_simulation_history_service_factory(paths)()

            self.assertEqual(
                service.results.paths.root, paths.simulation_resume_paths.root
            )
            self.assertEqual(
                service.resume_services.mode, "mock"
            )
            self.assertEqual(
                Path(service.run_history.statuses._histories[0].runs.root),
                paths.simulation_resume_runs_root,
            )

    def test_simulation_history_factory_rejects_linked_mock_roots_before_scanning(self):
        from application.errors import ConfigurationError
        from tests.test_mock_data_paths import (
            _create_directory_link,
            _remove_link,
        )

        for kind in ("resume_root", "legacy_root"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                paths = PathService(root)
                target = root / "test_results"
                target.mkdir()
                sentinel = target / "sentinel.txt"
                sentinel.write_text("keep", encoding="utf-8")
                if kind == "resume_root":
                    link = root / "simulation_resume"
                else:
                    (root / "temp").mkdir()
                    link = root / "temp" / "simulation_runs"
                _create_directory_link(self, target, link)
                try:
                    factory = build_simulation_history_service_factory(paths)
                    with self.assertRaises(ConfigurationError):
                        factory()
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
                    self.assertEqual(
                        sorted(item.name for item in target.iterdir()),
                        ["sentinel.txt"],
                    )
                finally:
                    _remove_link(link)

    def test_simulation_history_factory_keeps_nested_root_named_simulation_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "simulation_resume"
            paths = PathService(root)
            service = build_simulation_history_service_factory(paths)()
            expected_resume = (root / "simulation_resume").resolve()
            self.assertEqual(service.results.paths.root, expected_resume)
            self.assertEqual(
                Path(service.run_history.statuses._histories[0].runs.root),
                expected_resume / "runs",
            )
            self.assertFalse((root / "test_results").exists())

    def test_production_connection_workers_receive_connect_factory(self):
        connect = Mock()
        instrument, recovery = build_instrument_worker_factories(connect)
        self.assertIs(instrument(Mock()).connect_factory, connect)
        self.assertIs(recovery(Mock()).connect_factory, connect)

    def test_coordinator_factories_expose_only_bound_application_entry_points(self):
        factories = build_runtime_factories()
        self.assertEqual(
            set(factories.__dataclass_fields__),
            {
                "run_preparation", "simulation_preparation", "simulation_discard",
                "simulation_port", "measurement_workers", "resume_workers",
            },
        )
        self.assertTrue(callable(factories.resume_workers))

    def test_simulation_adapter_matches_the_preparation_port(self):
        import inspect
        from application.ports.simulation import SimulationPreparationPort
        from app.qt_composition import GuiSimulationLifecycle

        lifecycle = GuiSimulationLifecycle(time_scale=12)
        expected = inspect.signature(SimulationPreparationPort.prepare).parameters
        expected = {name: value for name, value in expected.items() if name != "self"}
        actual = inspect.signature(lifecycle.prepare).parameters
        self.assertEqual(list(actual), list(expected))
        for name, parameter in expected.items():
            self.assertEqual(actual[name].kind, parameter.kind)
            self.assertEqual(actual[name].default, parameter.default)
        with patch("app.qt_composition.prepare_simulated_run") as prepare:
            lifecycle.prepare({}, object(), mock_paths=object(), paths=object())
        self.assertEqual(prepare.call_args.kwargs["time_scale"], 12)

    def test_formal_measurements_bind_the_window_data_root(self):
        from application.dto.measurement_results import MeasurementType
        from application.ports.stage_result_repository import MeasurementStage

        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            factories = build_runtime_factories(paths)
            workers = factories.measurement_workers(simulated_context_provider=None)
            command = SimpleNamespace(
                prepared_run=object(), cable_loss_path=None, cable_loss_digest=None,
                driver_mapping_path=None, driver_mapping_digest=None,
            )
            worker = workers["cable_loss"](command)
            with patch("app.gui_runtime.CableLossMeasurementRequest") as request, patch(
                "app.gui_runtime.CableLossUseCase"
            ), patch("app.gui_runtime.require_run_contract"), patch(
                "app.gui_runtime._ensure_run_snapshots_are_intact"
            ), patch("app.gui_runtime._stage_recorder"):
                worker.measurement_factory(prepared_run=object(), measurement_port=Mock())
            repository = request.call_args.kwargs["stage_result_repository"]
            self.assertEqual(
                repository._directory_for(MeasurementStage.CABLE_LOSS),
                paths.cable_loss_results_dir,
            )
            self.assertEqual(worker.measurement_factory.keywords["paths"], paths)
            for kind in ("driver_mapping", "amplifier"):
                bound = workers[kind](command)
                self.assertEqual(bound.measurement_factory.keywords["paths"], paths)

            simulated = SimpleNamespace(
                port=Mock(), paths=paths.simulation_paths, time_scale=50
            )
            simulated_workers = factories.measurement_workers(
                simulated_context_provider=lambda: simulated
            )
            bound = simulated_workers["cable_loss"](command)
            self.assertEqual(
                bound.measurement_factory.keywords["paths"], paths.simulation_paths
            )
            simulated.port.activate.assert_called_once_with(
                MeasurementType.CABLE_LOSS
            )

    def test_stage_adoption_factory_keeps_each_result_scope_isolated(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            build = build_coordinator_kwargs(paths)["stage_result_adoption_factory"]
            formal = build(paths)
            simulated = build(paths.simulation_paths)
            selected = paths.cable_loss_results_dir / "selected.json"
            selected.parent.mkdir(parents=True)
            selected.write_text("{}", encoding="utf-8")

            with self.assertRaises(ValueError):
                formal._stage_results.load("cable_loss", selected)
            with self.assertRaisesRegex(ValueError, "阶段目录"):
                simulated._stage_results.load("cable_loss", selected)

    def test_workers_reject_missing_factories(self):
        with self.assertRaises(TypeError):
            InstrumentWorker(Mock(spec=PreparedRun))
        with self.assertRaises(TypeError):
            InstrumentRecoveryWorker(Mock(spec=PreparedRun))
        with self.assertRaises(TypeError):
            CableLossWorker(prepared_run=Mock(spec=PreparedRun))
        with self.assertRaises(TypeError):
            DriverMappingWorker(prepared_run=Mock(spec=PreparedRun))
        with self.assertRaises(TypeError):
            AmplifierWorker(prepared_run=Mock(spec=PreparedRun))


if __name__ == "__main__":
    unittest.main()
