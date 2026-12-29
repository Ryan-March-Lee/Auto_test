"""步骤 7 测试：GUI 收敛为“配置阶段 + 测量阶段”两阶段流程。

覆盖验收标准：

- 配置页面通过“连接仪器”在后台创建执行上下文 ``PreparedRun``；用户界面不再暴露
  “创建运行/加载运行”入口，配置只以命名快照保存和加载。
- 三个测量页面只接受当前 ``PreparedRun``，不再在开始前重新保存 GUI 配置。
- controller / worker 直接消费运行契约，不再重复执行配置预检。
- 重新打开 GUI 后可以仅凭 ``run_id`` 重建运行上下文，不依赖 GUI 内存配置。
"""

import json
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.fakes import MainAmplifierPowerTestDouble
from application.dto.prepared_run import PreparedRun
from app.run_context import load_prepared_run
from app.gui_runtime import (
    create_amplifier_measurement,
    create_cable_loss_measurement,
    create_driver_mapping_measurement,
    prepare_configuration,
)
from application.configuration_authoring import author_official_configuration
from application.run_service import RunNotResumable
from application.run_stages import RunStageRecorder
from application.dto import (
    CableLossMeasurementResult,
    CableLossRow,
    generate_measurement_id,
)
from application.ports.stage_result_repository import MeasurementStage
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DRIVER_MAPPING_INPUT_PATH,
    HARDWARE_CONFIG_INPUT_PATH,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    RunStatus,
    StageStatus,
)
from infrastructure.persistence.result_repository import FileMeasurementResultRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from infrastructure.filesystem.paths import PathService
from tests.support.gui_contract_doubles import fully_valid_gui_config as _fully_valid_gui_config
from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.workers import AmplifierWorker, CableLossWorker, DriverMappingWorker

from tests.contract_doubles import contract_run


RUN_ID = "20261022T153000Z_a1b2c3d4"


def _broken_contract_run(hardware_config_path=None):
    """运行契约存在但冻结硬件快照不可用的替身（缺失、空路径、被删除或指向目录）。

    绑定 :class:`PreparedRun` 的真实方法，保证替身与生产对象的判定规则一致。
    """
    from application.dto.prepared_run import PreparedRun

    return type(
        "BrokenContractRun",
        (),
        {
            "run_id": RUN_ID,
            "run_directory": Path("runs") / RUN_ID,
            "run_repository": object(),
            "config_path": Path("global-config.json"),
            "has_run_contract": PreparedRun.has_run_contract,
            "hardware_config_path": (
                None if hardware_config_path is None else Path(hardware_config_path)
            ),
            "hardware_connection_path": PreparedRun.hardware_connection_path,
            "_verified_hardware_snapshot": PreparedRun._verified_hardware_snapshot,
        },
    )()


def _resolvable_contract_run(path="frozen-hardware.json"):
    """可正常解析硬件快照的运行替身，供只关心门控顺序的测试使用。"""
    return type(
        "ResolvableContractRun",
        (),
        {
            "run_id": RUN_ID,
            "run_directory": Path("runs") / RUN_ID,
            "hardware_connection_path": lambda self, _path=path: Path(_path),
        },
    )()


class _ClosedPort:
    """可正常关闭的仪器端口替身：``close_all()`` 返回空错误列表。"""

    def __init__(self):
        self.close_calls = 0
        self.stage_calls = 0

    def end_stage(self, *, timeout_s=30.0):
        self.stage_calls += 1

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        return []


class _FailingPort:
    """关闭必然失败的端口替身：``close_all()`` 返回逐项清理错误。"""

    def __init__(self, message="RF 未确认关闭"):
        self.errors = [RuntimeError(message)]
        self.close_calls = 0

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        return list(self.errors)


class _RecordingWorker:
    """只记录启动的连接 worker 替身（不启动真实 QThread）。"""

    def __init__(self, run):
        self.run = run
        self.started = False

    def start(self):
        self.started = True


class _CableService:
    def __init__(self):
        self.last_result = {"cable_losses": {"2.4": {"cable1": 1.0}}}
        self.measure_called = threading.Event()
        self.continue_called = threading.Event()

    def set_step_pause_callback(self, _callback):
        pass

    def measure_all_frequencies(self):
        self.measure_called.set()

    def continue_to_step2(self):
        self.continue_called.set()

    def stop_measurement(self):
        pass


class _MappingService:
    def __init__(self):
        self.last_result = {
            "raw_points": {
                "2.4": [
                    {
                        "source_power_dbm": -10.0,
                        "driver_output_power_dbm": 1.0,
                        "gain_db": 11.0,
                    }
                ]
            }
        }
        self.measure_called = threading.Event()

    def measure_all_frequencies(self):
        self.measure_called.set()

    def stop_measurement(self):
        pass


class _AmplifierSweepInstrument(MainAmplifierPowerTestDouble):
    """测量链路假仪器：记录下发功率，按源功率返回固定增益读数。

    既可驱动主功放扫描，也可驱动映射服务；映射用例通过不同的 ``gain_db`` 表示
    驱放接线下的补偿后输出。
    """

    def __init__(self, *, gain_db=20.0):
        self.gain_db = gain_db
        self.powers = []
        self.measured = 0
        self.rf_on_calls = 0
        self.rf_off_calls = 0
        self._source_power = 0.0

    def setup_driver_amplifier_power(self): pass
    def power_on_driver(self): pass
    def setup_dut_power(self): pass
    def power_on_sequence(self): pass
    def power_off_sequence(self): pass
    def power_off_driver(self): pass

    def set_power(self, power):
        self._source_power = float(power)
        self.powers.append(float(power))

    def set_frequency(self, _frequency): pass
    def set_center_frequency(self, _frequency): pass
    def set_span(self, _span): pass
    def rf_output_on(self): self.rf_on_calls += 1
    def rf_output_off(self): self.rf_off_calls += 1

    def measure_power_with_average(self):
        self.measured += 1
        return self._source_power + self.gain_db

    def read_voltage(self, _name, _channel): return 28.0
    def read_current(self, _name, _channel): return 1.0

    def close_all(self, *, close_rf=False):
        return []


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self, *args):
        for slot in tuple(self.slots):
            slot(*args)


class _ControllerSignals:
    def __init__(self):
        for name in (
            "progress", "message", "data_update", "result", "finished",
            "stopped", "error", "step_pause", "rejected", "state_changed",
            "thread_finished",
        ):
            setattr(self, name, _Signal())


class _Worker:
    def __init__(self):
        self.signals = _ControllerSignals()
        self.started = False

    def start(self):
        self.started = True

    def stop(self):
        pass


class RunContractReopenTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.repository = RunRepository(self.base / "runs")

    def _create_run(self, run_id=RUN_ID):
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
        prepared = prepare_configuration(
            str(config_path),
            run_id=run_id,
            run_repository=self.repository,
        )
        return prepared, config_path

    def test_reopen_by_run_id_uses_the_frozen_snapshot(self):
        created, config_path = self._create_run()

        # 修改 GUI 配置文件后，重新打开仍必须使用运行目录中的冻结快照。
        changed = _fully_valid_gui_config()
        changed["test_frequencies"] = [9.9]
        config_path.write_text(json.dumps(changed), encoding="utf-8")

        reopened = load_prepared_run(
            RUN_ID, config_path=config_path, run_repository=self.repository
        )

        self.assertIsInstance(reopened, PreparedRun)
        self.assertTrue(reopened.has_run_contract)
        self.assertEqual(reopened.run_id, RUN_ID)
        self.assertEqual(reopened.run_directory, created.run_directory)
        self.assertEqual(reopened.configuration.test_plan.frequencies, [2.4])

    def test_reopen_unknown_run_fails(self):
        with self.assertRaises(FileNotFoundError):
            load_prepared_run("20260101T000000Z_deadbeef", run_repository=self.repository)

    def test_reopened_run_carries_a_stage_recorder_capable_repository(self):
        self._create_run()
        reopened = load_prepared_run(RUN_ID, run_repository=self.repository)
        # 运行上下文可以被阶段记录器直接消费，说明重开后的运行与创建时等价。
        self.assertIs(reopened.run_repository, self.repository)
        self.assertEqual(reopened.run_repository.load_manifest(RUN_ID).run_id, RUN_ID)

    def test_reopened_run_hardware_config_is_frozen_inside_the_run(self):
        created, config_path = self._create_run()

        # 修改全局兼容配置后重新打开：硬件连接仍必须使用运行目录内的冻结快照。
        changed = _fully_valid_gui_config()
        changed["test_frequencies"] = [9.9]
        config_path.write_text(json.dumps(changed), encoding="utf-8")

        reopened = load_prepared_run(
            RUN_ID, config_path=config_path, run_repository=self.repository
        )

        frozen = created.run_directory / HARDWARE_CONFIG_INPUT_PATH
        self.assertEqual(reopened.hardware_config_path, frozen)
        self.assertEqual(reopened.hardware_connection_path(), frozen)
        self.assertTrue(frozen.is_file())
        self.assertEqual(reopened.hardware_config["test_frequencies"], [2.4])
        self.assertNotEqual(reopened.hardware_config["test_frequencies"], [9.9])

    def test_terminal_run_cannot_be_reopened(self):
        self._create_run()
        manifest = self.repository.load_manifest(RUN_ID)
        self.repository.update_manifest(
            RUN_ID,
            manifest.with_status(RunStatus.FAILED, error="硬件异常"),
            baseline=manifest,
        )

        with self.assertRaises(RunNotResumable):
            load_prepared_run(RUN_ID, run_repository=self.repository)

    def test_run_without_hardware_config_snapshot_is_not_resumable(self):
        # 直接创建一个只有领域快照的运行，模拟创建中断或旧版本运行目录。
        self.repository.create_run(
            {"schema_version": 1, "test_plan": {}, "run_mapping": {}},
            run_id=RUN_ID,
        )
        with self.assertRaises(RunNotResumable):
            load_prepared_run(RUN_ID, run_repository=self.repository)

    def test_tampered_hardware_config_is_rejected_on_reopen(self):
        created, _config_path = self._create_run()
        tampered = created.run_directory / HARDWARE_CONFIG_INPUT_PATH
        payload = json.loads(tampered.read_text(encoding="utf-8"))
        payload["test_frequencies"] = [1.0]
        tampered.write_text(json.dumps(payload), encoding="utf-8")

        with self.assertRaises(RunNotResumable):
            load_prepared_run(RUN_ID, run_repository=self.repository)

    def test_deleted_hardware_snapshot_cannot_be_used_for_connection(self):
        created, _config_path = self._create_run()
        frozen = created.run_directory / HARDWARE_CONFIG_INPUT_PATH
        self.assertTrue(frozen.is_file())
        frozen.unlink()

        with self.assertRaises(RunNotResumable) as raised:
            created.hardware_connection_path()
        self.assertIn("硬件配置快照", str(raised.exception))

    def test_snapshot_tampered_after_reopen_cannot_be_used_for_connection(self):
        created, _config_path = self._create_run()
        reopened = load_prepared_run(RUN_ID, run_repository=self.repository)
        frozen = created.run_directory / HARDWARE_CONFIG_INPUT_PATH
        self.assertEqual(reopened.hardware_connection_path(), frozen)

        # 加载后快照被替换：SHA-256 不再匹配，必须拒绝连接而不是继续使用。
        frozen.write_text(json.dumps({"test_frequencies": [1.0]}), encoding="utf-8")

        with self.assertRaises(RunNotResumable) as raised:
            reopened.hardware_connection_path()
        self.assertIn("硬件配置快照", str(raised.exception))

    def test_deregistered_hardware_snapshot_cannot_be_used_for_connection(self):
        created, _config_path = self._create_run()
        manifest = self.repository.load_manifest(RUN_ID)
        self.repository.update_manifest(RUN_ID, replace(manifest, inputs=()), baseline=manifest)

        # 文件仍在磁盘上，但 manifest 不再登记它：仍然必须拒绝连接。
        self.assertTrue(
            (created.run_directory / HARDWARE_CONFIG_INPUT_PATH).is_file()
        )
        with self.assertRaises(RunNotResumable) as raised:
            created.hardware_connection_path()
        self.assertIn("硬件配置快照", str(raised.exception))


class MeasurementCommandRunContractTests(unittest.TestCase):
    def test_command_carries_the_current_run_contract(self):
        run = contract_run()
        command = MeasurementCommand("config.json", prepared_run=run)
        self.assertIs(command.prepared_run, run)
        self.assertEqual(command.config_path, "config.json")

    def test_command_requires_a_run_contract_at_construction(self):
        # 构造即满足契约（D1/D10）：缺少运行对象、或运行对象不带契约，都在构造期失败。
        with self.assertRaises(ValueError):
            MeasurementCommand("config.json", None)
        # 省略 prepared_run 仍是正式模式；它只在模拟模式下允许为空。
        with self.assertRaises(ValueError):
            MeasurementCommand("config.json")

    def test_command_rejects_a_run_object_without_the_contract(self):
        # 非空但不满足契约的替身不得进入测量链路（清单 3.0 第 3 条：空替身不算契约）。
        incomplete_runs = {
            "缺少运行目录": contract_run(run_directory=None),
            "缺少运行仓储": contract_run(run_repository=None),
            "缺少快照解析入口": contract_run(hardware_connection_path=None),
            "缺少运行标识": contract_run(run_id=""),
        }
        for label, run in incomplete_runs.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError) as raised:
                    MeasurementCommand("config.json", prepared_run=run)
                self.assertIn("不满足运行契约", str(raised.exception))


class ControllerRunContractTests(unittest.TestCase):
    def test_controller_forwards_prepared_run_to_worker_factory(self):
        captured = {}
        run = contract_run()

        def factory(command, *, measurement_port=None):
            captured["command"] = command
            captured["port"] = measurement_port
            return _Worker()

        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: factory}, lambda: "runtime-config.json"
        )
        self.assertTrue(
            controller.start_amplifier(
                MeasurementCommand("stale.json", prepared_run=run)
            )
        )

        self.assertIs(captured["command"].prepared_run, run)
        # 运行时配置路径仍由 provider 提供，页面路径只作为输入元数据。
        self.assertEqual(captured["command"].config_path, "runtime-config.json")


class WorkerReusesPreparedRunTests(unittest.TestCase):
    @staticmethod
    def _contract_run():
        return SimpleNamespace(
            run_repository=object(),
            run_id=RUN_ID,
            run_directory=Path("runs") / RUN_ID,
            hardware_connection_path=lambda: None,
        )

    @classmethod
    def setUpClass(cls):
        # 这个模块里有 GUI 用例；先建 QApplication，别让 QCoreApplication 抢先成为
        # ``instance()``。QCoreApplication 一旦存在就无法再创建 QApplication，
        # 之后任何 QWidget 构造都会直接终止进程（0xC0000409）。
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.qt_app = QApplication.instance() or QApplication([])

    def test_cable_loss_worker_does_not_reprepare_when_run_is_given(self):
        service = _CableService()
        run = self._contract_run()
        worker = CableLossWorker(
            sleep_fn=lambda _: None,
            prepared_run=run,
            measurement_factory=lambda *args, **kwargs: service,
        )
        results = []
        worker.signals.result.connect(results.append)
        with patch("app.gui_runtime.prepare_configuration") as prepare:
            worker.start()
            self.assertTrue(service.measure_called.wait(1))
            worker.continue_stage2_measurement()
            self.assertTrue(service.continue_called.wait(1))
            worker.wait(1000)

        prepare.assert_not_called()
        # 运行契约运行直接消费注入的运行，不经过任何预检/快照重建。
        self.assertIs(worker.service, service)

    def test_driver_mapping_worker_uses_injected_run_without_preflight(self):
        service = _MappingService()
        run = self._contract_run()
        calls = []

        def factory(*args, **kwargs):
            calls.append(kwargs.get("prepared_run"))
            return service

        worker = DriverMappingWorker(
            sleep_fn=lambda _: None,
            prepared_run=run,
            measurement_factory=factory,
        )
        with patch("app.gui_runtime.prepare_configuration") as prepare:
            worker.run()

        prepare.assert_not_called()
        self.assertEqual(calls, [run])
        self.assertTrue(service.measure_called.is_set())

    def test_amplifier_worker_uses_injected_run_without_preflight(self):
        service = _MappingService()
        run = self._contract_run()
        calls = []

        def factory(*args, **kwargs):
            calls.append(kwargs.get("prepared_run"))
            return service

        worker = AmplifierWorker(
            sleep_fn=lambda _: None,
            prepared_run=run,
            measurement_factory=factory,
        )
        with patch("app.gui_runtime.prepare_configuration") as prepare:
            worker.run()

        prepare.assert_not_called()
        self.assertEqual(calls, [run])
        self.assertTrue(service.measure_called.is_set())


class ApplicationCoordinatorRunLifecycleTests(unittest.TestCase):
    """步骤 10：运行创建/加载与仪器连接由协调器承担，窗口只做组装。"""

    def _coordinator(self, **overrides):
        from presentation.qt.application_coordinator import ApplicationCoordinator

        kwargs = {
            "log": MagicMock(),
            "warn": MagicMock(),
            "error": MagicMock(),
            "gui_data_service": MagicMock(),
            "controller": MagicMock(),
            "config_path": Path("global-config.json"),
        }
        from tests.support.qt_runtime_factories import coordinator_factory_kwargs

        kwargs.update(coordinator_factory_kwargs())
        kwargs.update(overrides)
        return ApplicationCoordinator(**kwargs)

    def test_resolve_measurement_run_requires_contract_and_instrument(self):
        run = _resolvable_contract_run()
        errors = []
        coordinator = self._coordinator(error=errors.append)
        coordinator.prepared_run = run
        coordinator.instrument_ctrl = object()
        coordinator._set_state(RunFlowState.CONNECTED)

        self.assertIs(coordinator.resolve_measurement_run(), run)
        self.assertEqual(errors, [])

        coordinator.prepared_run = None
        self.assertIsNone(coordinator.resolve_measurement_run())
        self.assertEqual(len(errors), 1)

        coordinator.prepared_run = run
        coordinator.instrument_ctrl = None
        self.assertIsNone(coordinator.resolve_measurement_run())
        self.assertEqual(len(errors), 2)

    def test_invalid_contract_blocks_measurement_run_resolution(self):
        cases = {
            "缺少快照字段": None,
            "快照文件不存在": Path("missing-hardware.json"),
        }
        for label, value in cases.items():
            with self.subTest(case=label):
                errors = []
                coordinator = self._coordinator(error=errors.append)
                coordinator.prepared_run = _broken_contract_run(value)
                coordinator.instrument_ctrl = object()
                coordinator._set_state(RunFlowState.CONNECTED)

                self.assertIsNone(coordinator.resolve_measurement_run())
                self.assertEqual(len(errors), 1)
                self.assertIn("硬件配置快照", errors[0])

    def test_finalize_configuration_freezes_pending_run_and_starts_worker(self):
        page = MagicMock()
        page.validate.return_value = True
        warn = MagicMock()
        coordinator = self._coordinator(
            warn=warn,
            instrument_worker_factory=_RecordingWorker,
        )
        coordinator.test_config_page = page
        coordinator.config = {}
        coordinator.update_configuration_from_ui = MagicMock()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        prepared = _resolvable_contract_run()
        with patch(
            "app.gui_runtime.prepare_configuration",
            return_value=prepared,
        ) as create:
            started = coordinator.finalize_configuration()

        self.assertTrue(started)
        # 待提交运行只进入事务内部，连接成功前不能成为当前运行。
        self.assertIs(coordinator._pending_run, prepared)
        self.assertIsNone(coordinator.prepared_run)
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        self.assertIs(coordinator.instrument_worker.run, prepared)
        self.assertTrue(coordinator.instrument_worker.started)
        coordinator._configuration_editing.save_configuration.assert_called_once_with()
        create.assert_called_once()
        args, kwargs = create.call_args
        self.assertEqual(args, (str(coordinator.config_path),))
        self.assertNotIn("run_contract", kwargs)
        self.assertEqual(kwargs["hardware_config"], coordinator.config)
        warn.assert_not_called()

    def test_finalize_configuration_aborts_when_validation_fails(self):
        page = MagicMock()
        page.validate.return_value = False
        coordinator = self._coordinator()
        coordinator.test_config_page = page

        with patch(
            "app.gui_runtime.prepare_configuration"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        create.assert_not_called()
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.instrument_worker)

    def test_prepare_pending_run_needs_only_parameter_validation(self):
        """最终化只做参数校验：校验通过就直接冻结待提交运行。"""
        page = MagicMock()
        page.validate.return_value = True
        coordinator = self._coordinator()
        coordinator.test_config_page = page
        coordinator.update_configuration_from_ui = MagicMock()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        prepared = _resolvable_contract_run()
        with patch(
            "app.gui_runtime.prepare_configuration",
            return_value=prepared,
        ):
            self.assertIs(coordinator.prepare_pending_run(), prepared)
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)

    def test_prepare_pending_run_releases_previous_instrument_port(self):
        port = _ClosedPort()
        page = MagicMock()
        page.validate.return_value = True
        coordinator = self._coordinator()
        coordinator.test_config_page = page
        coordinator.config = {}
        coordinator.instrument_ctrl = port
        coordinator.update_configuration_from_ui = MagicMock()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        prepared = _resolvable_contract_run()
        with patch(
            "app.gui_runtime.prepare_configuration",
            return_value=prepared,
        ):
            result = coordinator.prepare_pending_run()

        # 新运行冻结前必须释放旧端口；但新运行此时只是待提交，不能成为当前运行。
        self.assertIs(result, prepared)
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator._pending_run, prepared)
        self.assertIsNone(coordinator.prepared_run)

    def test_save_failure_keeps_previous_run_and_port(self):
        port = _ClosedPort()
        previous_run = object()
        page = MagicMock()
        page.validate.return_value = True
        warn = MagicMock()
        coordinator = self._coordinator(warn=warn)
        coordinator.test_config_page = page
        coordinator.config = {}
        coordinator.instrument_ctrl = port
        coordinator.prepared_run = previous_run
        coordinator.update_configuration_from_ui = MagicMock()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=False)
        coordinator._configuration_editing.last_save_error = RuntimeError("配置保存失败：磁盘已满")

        with patch(
            "app.gui_runtime.prepare_configuration"
        ) as create:
            result = coordinator.finalize_configuration()

        # 保存失败不得切换运行、释放端口或创建待提交运行。
        self.assertFalse(result)
        create.assert_not_called()
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(port.close_calls, 0)
        self.assertIsNone(coordinator._pending_run)
        warn.assert_called_once()

    def test_freeze_failure_after_release_requires_reconnect(self):
        port = _ClosedPort()
        previous_run = _resolvable_contract_run()
        page = MagicMock()
        page.validate.return_value = True
        coordinator = self._coordinator()
        coordinator.test_config_page = page
        coordinator.config = {}
        coordinator.instrument_ctrl = port
        coordinator.prepared_run = previous_run
        coordinator.update_configuration_from_ui = MagicMock()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        with patch(
            "app.gui_runtime.prepare_configuration",
            side_effect=RuntimeError("创建运行失败：磁盘已满"),
        ):
            result = coordinator.finalize_configuration()

        self.assertFalse(result)
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(coordinator._pending_run)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_measurement_config_path_prefers_frozen_run_config(self):
        coordinator = self._coordinator()
        frozen = Path("runs") / RUN_ID / HARDWARE_CONFIG_INPUT_PATH
        coordinator.prepared_run = type(
            "PreparedRun",
            (),
            {"hardware_connection_path": lambda self: frozen},
        )()

        self.assertEqual(coordinator.measurement_config_path(), str(frozen))

        # 未创建运行不再回退全局配置：没有运行就没有本次运行的仪器地址。
        coordinator.prepared_run = None
        with self.assertRaises(RunNotResumable) as raised:
            coordinator.measurement_config_path()
        self.assertIn("尚未创建执行会话", str(raised.exception))
        self.assertNotIn("global-config.json", str(raised.exception))

    def test_measurement_config_path_does_not_fallback_for_contract_run(self):
        cases = {
            "缺少快照字段": None,
            "空路径": "",
            "快照文件不存在": Path("missing-hardware.json"),
            "快照路径指向目录": Path(__file__).parent,
        }
        for label, value in cases.items():
            with self.subTest(case=label):
                coordinator = self._coordinator()
                coordinator.prepared_run = _broken_contract_run(value)

                # 运行契约存在但冻结硬件快照不可用：必须明确失败，绝不回退全局配置。
                with self.assertRaises(RunNotResumable) as raised:
                    coordinator.measurement_config_path()

                self.assertIn("硬件配置快照", str(raised.exception))
                self.assertNotIn("global-config.json", str(raised.exception))
                self.assertIsInstance(raised.exception, ValueError)

    def test_missing_contract_resolver_is_rejected(self):
        coordinator = self._coordinator()
        # 对象没有契约校验入口（例如被替换成错误类型）也必须明确失败。
        coordinator.prepared_run = object()

        with self.assertRaisesRegex(RunNotResumable, "契约不可用"):
            coordinator.measurement_config_path()

    def test_invalid_contract_blocks_instrument_connection(self):
        cases = {
            "缺少快照字段": None,
            "快照文件不存在": Path("missing-hardware.json"),
        }
        for label, value in cases.items():
            with self.subTest(case=label):
                log = MagicMock()
                warn = MagicMock()
                worker = MagicMock()
                coordinator = self._coordinator(
                    log=log, warn=warn, instrument_worker_factory=worker
                )
                coordinator.prepared_run = _broken_contract_run(value)

                started = coordinator.connect_instruments()

                # 不得构造 InstrumentWorker，也不得留下工作线程引用。
                self.assertFalse(started)
                worker.assert_not_called()
                self.assertIsNone(coordinator.instrument_worker)
                # 用户可以看到明确的失败提示。
                warn.assert_called_once()
                self.assertIn("硬件配置快照", str(warn.call_args.args[1]))
                self.assertTrue(
                    any("无法连接仪器" in str(call.args[0]) for call in log.call_args_list)
                )

    def test_connecting_without_a_run_fails_instead_of_saving_global_config(self):
        """没有运行就没有仪器连接：不保存全局配置、不构造 worker、不打开设备。"""
        log = MagicMock()
        warn = MagicMock()
        worker_factory = MagicMock()
        coordinator = self._coordinator(
            log=log, warn=warn, instrument_worker_factory=worker_factory
        )
        coordinator.save_configuration = MagicMock()

        started = coordinator.connect_instruments()

        self.assertFalse(started)
        coordinator.save_configuration.assert_not_called()
        worker_factory.assert_not_called()
        self.assertIsNone(coordinator.instrument_worker)
        warn.assert_called_once()
        self.assertIn("尚未创建执行会话", str(warn.call_args.args[1]))
        self.assertTrue(
            any("无法连接仪器" in str(call.args[0]) for call in log.call_args_list)
        )

    def test_connecting_logs_unfrozen_page_changes_instead_of_ignoring_them(self):
        """连接一律使用冻结快照：界面上的未冻结修改必须被说出来，不能静默忽略。"""
        log = MagicMock()
        worker_factory = MagicMock()
        coordinator = self._coordinator(
            log=log, warn=MagicMock(), instrument_worker_factory=worker_factory
        )
        coordinator.prepared_run = _resolvable_contract_run()
        coordinator.test_config_page = MagicMock()
        coordinator.test_config_page.is_dirty.return_value = True

        self.assertTrue(coordinator.connect_instruments())

        worker_factory.assert_called_once()
        self.assertTrue(
            any(
                "尚未连接使用的修改" in str(call.args[0])
                for call in log.call_args_list
            )
        )

    def test_connecting_stays_quiet_when_the_test_config_page_is_clean(self):
        log = MagicMock()
        coordinator = self._coordinator(
            log=log, warn=MagicMock(), instrument_worker_factory=MagicMock()
        )
        coordinator.prepared_run = _resolvable_contract_run()
        coordinator.test_config_page = MagicMock()
        coordinator.test_config_page.is_dirty.return_value = False

        self.assertTrue(coordinator.connect_instruments())

        self.assertFalse(
            any(
                "尚未连接使用的修改" in str(call.args[0])
                for call in log.call_args_list
            )
        )

    def test_load_run_releases_previous_instrument_port(self):
        port = _ClosedPort()
        page = MagicMock()
        coordinator = self._coordinator()
        coordinator.test_config_page = page
        coordinator.instrument_ctrl = port

        prepared = type(
            "PreparedRun",
            (),
            {"run_id": RUN_ID, "run_directory": Path("runs") / RUN_ID,
             "hardware_config": {"test_frequencies": [2.4]}},
        )()
        with patch(
            "app.gui_runtime.load_prepared_run",
            return_value=prepared,
        ):
            result = coordinator.load_prepared_run(RUN_ID)

        self.assertIs(result, prepared)
        page.apply_config.assert_called_once_with({"test_frequencies": [2.4]})
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator.prepared_run, prepared)
        self.assertEqual(coordinator.config, {"test_frequencies": [2.4]})

    def test_load_run_reports_backfill_failure_instead_of_success(self):
        from presentation.qt.config_projection import ConfigBackfillError

        current_port = _ClosedPort()
        current_run = object()
        log = MagicMock()
        warn = MagicMock()
        page = MagicMock()
        page.apply_config.side_effect = ConfigBackfillError("坏配置")
        coordinator = self._coordinator(log=log, warn=warn)
        coordinator.test_config_page = page
        coordinator.instrument_ctrl = current_port
        coordinator.prepared_run = current_run
        coordinator.config = {"sentinel": True}

        prepared = type(
            "PreparedRun",
            (),
            {"run_id": RUN_ID, "run_directory": Path("runs") / RUN_ID,
             "hardware_config": {"test_frequencies": [2.4]}},
        )()
        with patch(
            "app.gui_runtime.load_prepared_run",
            return_value=prepared,
        ):
            result = coordinator.load_prepared_run(RUN_ID)

        # 两阶段提交：回填失败必须放弃切换，绝不报告为加载成功。
        self.assertIsNone(result)
        self.assertIs(coordinator.prepared_run, current_run)
        self.assertEqual(coordinator.config, {"sentinel": True})
        self.assertIs(coordinator.instrument_ctrl, current_port)
        self.assertEqual(current_port.close_calls, 0)
        warn.assert_called_once()
        messages = [str(call.args[0]) for call in log.call_args_list if call.args]
        self.assertTrue(any("回填失败" in message for message in messages))
        self.assertFalse(any("已重新打开执行会话" in message for message in messages))

    def test_measurement_port_is_owned_by_the_coordinator(self):
        port = MagicMock()
        coordinator = self._coordinator()

        coordinator.accept_instrument_controller(port)

        self.assertIs(coordinator.instrument_ctrl, port)
        coordinator.controller.set_measurement_port.assert_called_once_with(port)

    def test_measurement_completion_settles_port_only_for_measurement_kinds(self):
        coordinator = self._coordinator()
        coordinator.controller.state.kind = MeasurementKind.CABLE_LOSS
        coordinator.controller.state.status = MeasurementStatus.COMPLETED
        coordinator.prepared_run = _resolvable_contract_run()
        coordinator._set_state(RunFlowState.CONNECTED)
        port = _ClosedPort()
        coordinator.instrument_ctrl = port

        self.assertTrue(coordinator.release_port_after_measurement())

        # 成功阶段保留同一端口供下一阶段复用，不重新打开 VISA 资源。
        self.assertEqual(port.stage_calls, 1)
        self.assertEqual(port.close_calls, 0)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertIs(coordinator.state, RunFlowState.CONNECTED)

        failed = _ClosedPort()
        coordinator.controller.state.status = MeasurementStatus.FAILED
        coordinator.instrument_ctrl = failed
        coordinator.release_port_after_measurement()
        self.assertEqual(failed.stage_calls, 0)
        self.assertEqual(failed.close_calls, 1)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

        idle_port = _ClosedPort()
        coordinator.controller.state.kind = None
        coordinator.instrument_ctrl = idle_port
        coordinator.release_port_after_measurement()
        self.assertEqual(idle_port.close_calls, 0)
        self.assertIs(coordinator.instrument_ctrl, idle_port)


class FrozenSnapshotValidationBoundaryTests(unittest.TestCase):
    """步骤 E：领域配置快照与硬件装配快照使用各自独立的校验规则。

    硬件快照不得再被当作领域运行配置解析，只做 JSON 对象校验与 manifest
    SHA-256/大小校验；领域快照则继续按领域运行配置校验。

    独立性用例在**创建运行时**就冻结不同 schema 的硬件配置（不事后改写登记项），
    默认可变性用例则只改文件、不更新 manifest，从而验证完整性校验而非受控覆盖。
    """

    def setUp(self):
        import tempfile

        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.repository = RunRepository(self.base / "runs")
        self.config_path = self.base / "config.json"
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config()), encoding="utf-8"
        )

    def _create_run(self, *, hardware_config=None):
        return prepare_configuration(
            str(self.config_path),
            run_id=RUN_ID,
            run_repository=self.repository,
            hardware_config=hardware_config,
        )

    def _assemble_cable_loss(self, prepared):
        with patch(
            "app.gui_runtime.connect_instruments", return_value=object()
        ) as connect, patch("app.gui_runtime.CableLossUseCase", return_value=object()):
            create_cable_loss_measurement(prepared_run=prepared)
        return connect

    def test_independent_schema_hardware_config_is_loadable_and_connectable(self):
        # 创建运行时冻结的硬件装配快照与领域配置字段集合完全不同：
        # 它必须能通过加载校验并被用于连接，说明两种 schema 互不套用。
        independent = {
            "hardware": {
                "signal_generator": {"address": "sim::sg"},
                "power_supplies": {"PS1": {"address": "sim::ps1"}},
            },
            "meta": {"assembler": "lab"},
        }
        prepared = self._create_run(hardware_config=independent)
        frozen = prepared.run_directory / HARDWARE_CONFIG_INPUT_PATH
        self.assertEqual(
            json.loads(frozen.read_text(encoding="utf-8")), independent
        )

        reopened = load_prepared_run(RUN_ID, run_repository=self.repository)
        self.assertEqual(reopened.hardware_config, independent)
        self.assertEqual(reopened.hardware_connection_path(), frozen)

        connect = self._assemble_cable_loss(reopened)
        connect.assert_called_once()
        self.assertEqual(
            Path(reopened.hardware_connection_path()), frozen
        )

    def test_non_object_hardware_snapshot_is_rejected(self):
        # 已登记、SHA-256 一致但根节点不是 JSON 对象的硬件快照必须被拒绝。
        prepared = self._create_run()
        frozen = prepared.run_directory / HARDWARE_CONFIG_INPUT_PATH
        frozen.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        self.repository.register_file(
            RUN_ID, HARDWARE_CONFIG_INPUT_PATH, description="硬件组装配置快照"
        )

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaises(RunNotResumable) as raised:
                create_cable_loss_measurement(prepared_run=prepared)

        connect.assert_not_called()
        self.assertIn("硬件配置快照", str(raised.exception))
        self.assertTrue(frozen.is_file())

    def test_hardware_snapshot_tampering_without_manifest_update_is_rejected(self):
        # 创建后只改硬件快照文件、不更新 manifest：SHA-256 不一致必须被拒绝。
        prepared = self._create_run()
        frozen = prepared.run_directory / HARDWARE_CONFIG_INPUT_PATH
        payload = json.loads(frozen.read_text(encoding="utf-8"))
        payload["test_frequencies"] = [9.9]
        frozen.write_text(json.dumps(payload), encoding="utf-8")

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaises(RunNotResumable) as raised:
                create_cable_loss_measurement(prepared_run=prepared)

        connect.assert_not_called()
        self.assertIn("硬件配置快照", str(raised.exception))

    def test_domain_snapshot_tampering_without_manifest_update_is_rejected(self):
        # 创建后只改领域快照文件、不更新 manifest：同样必须被拒绝。
        prepared = self._create_run()
        domain_snapshot = prepared.run_directory / "config.json"
        payload = json.loads(domain_snapshot.read_text(encoding="utf-8"))
        payload["test_plan"] = {"frequencies": [9.9]}
        domain_snapshot.write_text(json.dumps(payload), encoding="utf-8")

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaises(ValueError) as raised:
                create_cable_loss_measurement(prepared_run=prepared)

        connect.assert_not_called()
        self.assertIn("配置快照", str(raised.exception))

    def test_global_config_change_is_ignored(self):
        prepared = self._create_run()
        changed = _fully_valid_gui_config()
        changed["test_frequencies"] = [9.9]
        self.config_path.write_text(json.dumps(changed), encoding="utf-8")

        connect = self._assemble_cable_loss(prepared)
        connect.assert_called_once()
        # 装配入口拿到的是运行对象本身，硬件配置文件仍是本次运行的冻结快照。
        self.assertIs(connect.call_args.args[0], prepared)
        self.assertEqual(
            Path(prepared.hardware_connection_path()),
            Path(prepared.hardware_config_path),
        )


class ContractRepositoryCapabilityTests(unittest.TestCase):
    """运行契约仓储能力不完整时必须明确失败，绝不静默跳过快照校验。"""

    def setUp(self):
        import tempfile

        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.repository = RunRepository(self.base / "runs")
        self.config_path = self.base / "config.json"
        self.config_path.write_text(
            json.dumps(_fully_valid_gui_config()), encoding="utf-8"
        )

    def _incomplete_contract_run(self, *, run_repository):
        """构造“判据成立但仓储能力不完整”的运行对象。

        判据（运行标识、运行目录、运行仓储、解析入口）与生产一致，仓储能力由传入的
        替身决定，因此失败点落在仓储能力校验上。
        """
        return type(
            "IncompleteContractRun",
            (),
            {
                "run_id": RUN_ID,
                "context": SimpleNamespace(run_id=RUN_ID),
                "run_directory": self.base / "runs" / RUN_ID,
                "run_repository": run_repository,
                "has_run_contract": PreparedRun.has_run_contract,
                "hardware_config_path": Path(__file__),
                "hardware_connection_path": PreparedRun.hardware_connection_path,
                "_verified_hardware_snapshot": PreparedRun._verified_hardware_snapshot,
            },
        )()

    def test_contract_run_with_incomplete_repository_is_rejected(self):
        # 契约对象指向一个存在的普通文件，但仓储缺少全部校验能力。
        prepared = self._incomplete_contract_run(run_repository=object())

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaisesRegex(RunNotResumable, "仓储不完整"):
                create_cable_loss_measurement(prepared_run=prepared)

        connect.assert_not_called()

    def test_contract_run_missing_hardware_reader_is_rejected(self):
        class _PartialRepository:
            """具备领域快照读取与 manifest 校验，但缺少已登记 JSON 读取能力。"""

            def read_config(self, run_id, *, verify=True):
                return {}

            def load_manifest(self, run_id):
                raise AssertionError("不应读取 manifest")

            def verify_file(self, run_id, reference):
                raise AssertionError("不应校验登记文件")

        prepared = self._incomplete_contract_run(run_repository=_PartialRepository())

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaisesRegex(RunNotResumable, "read_run_json"):
                create_cable_loss_measurement(prepared_run=prepared)

        connect.assert_not_called()

    def test_prepared_run_rejects_incomplete_contract_repository(self):
        # 运行上下文层使用同一能力契约：仓储不完整时不得放行未校验的快照。
        run = type(
            "IncompleteContractRun",
            (),
            {
                "run_id": RUN_ID,
                "run_directory": Path("runs") / RUN_ID,
                "run_repository": object(),
                "has_run_contract": PreparedRun.has_run_contract,
                "hardware_config_path": Path(__file__),
                "hardware_connection_path": PreparedRun.hardware_connection_path,
                "_verified_hardware_snapshot": PreparedRun._verified_hardware_snapshot,
            },
        )()

        with self.assertRaisesRegex(RunNotResumable, "仓储不完整"):
            run.hardware_connection_path()


class MultiPlanGuiToMeasurementFlowTests(unittest.TestCase):
    """步骤 5.3：GUI 多段计划经 authoring、冻结运行和正式测量端到端一致。

    集成测试从真实配置页读数开始，不直接拼内部 DTO：配置页 → 正式 authoring →
    运行目录冻结快照 → 正式测量输入。驱动用例继续串起真实驱动映射产物与主功放
    扫描，验证同一条目标点列贯穿全链路。
    """

    PLANS = [
        {"start_power": -20.0, "step": 2.0, "stop_power": -16.0},
        {"start_power": -16.0, "step": 1.0, "stop_power": -13.0},
    ]
    TARGETS = (-20.0, -18.0, -16.0, -15.0, -14.0, -13.0)

    @classmethod
    def setUpClass(cls):
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import tempfile

        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.repository = RunRepository(self.base / "runs")
        self.result_repository = FileMeasurementResultRepository(
            results_directory=self.base / "test_results"
        )
        self.paths = PathService(self.base)
        self.stage_repository = FileStageResultRepository(paths=self.paths)

    def _page_with_multi_plan(self, *, driver_enabled=False):
        """从共享测试编辑会话填写两段计划，返回真实读数入口。"""
        from PySide6.QtCore import QObject
        from presentation.qt.quick.test_edit_session import TestEditSession

        class _Wizard(QObject):
            page = "test"

            def write_block_reason(self):
                return ""

            def run_edit_block_reason(self):
                return ""

            def can_return_to_measurement(self):
                return False

            def return_to_measurement(self):
                pass

            def report_message(self, _message):
                pass

            def show_page(self, _page):
                pass

            def open_snapshot_name(self):
                pass

            coordinator = SimpleNamespace(can_reconnect_current_run=lambda: False)

        authored = _fully_valid_gui_config(driver_enabled=driver_enabled)
        editing = {
            key: value
            for key, value in authored.items()
            if key not in {"test_plan", "run_mapping"}
        }
        editing["signal_source"] = {"power_scan_plans": [dict(plan) for plan in self.PLANS]}
        page = TestEditSession(_Wizard(), None)
        page.apply_config(editing)
        return page

    def _official_from_page(self, page, *, driver_enabled=False):
        """会话读数经正式 authoring 生成正式配置（而不是手工拼 DTO）。"""
        flat = page.build_config()
        # 正式段是 authoring 的产物，不属于编辑文档；页面只提交编辑字段。
        flat.pop("test_plan", None)
        flat.pop("run_mapping", None)
        official = author_official_configuration(flat)
        self.assertEqual(
            official["test_plan"]["signal_source"]["power_scan_plans"], self.PLANS
        )
        self.assertEqual(
            official["test_plan"]["driver_mode"]["enabled"], driver_enabled
        )
        return official

    def _create_run(self, official):
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(official), encoding="utf-8")
        prepared = prepare_configuration(
            str(config_path),
            run_id=RUN_ID,
            run_repository=self.repository,
        )
        self.assertEqual(
            [
                plan.to_dict()
                for plan in prepared.configuration.test_plan.power_scan_plans
            ],
            self.PLANS,
        )
        return prepared, config_path

    def _seed_cable_loss(self, *, cable_losses=None):
        """种入一份正式线损阶段结果并登记到运行引用（前置阶段的正常产物）。"""
        created_at = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)
        losses = cable_losses or {
            "2.4": {
                "cable1": 1.0,
                "cable2": 0.0,
                "cable3": 0.0,
                "cable4": 0.0,
            }
        }
        result = CableLossMeasurementResult(
            run_id=RUN_ID,
            measurement_id=generate_measurement_id(),
            points=tuple(
                CableLossRow(frequency_ghz=frequency, cable_losses=values)
                for frequency, values in losses.items()
            ),
        )
        reference = self.stage_repository.save(
            MeasurementStage.CABLE_LOSS, result
        )
        recorder = RunStageRecorder(
            self.repository, RUN_ID, stage_results=self.stage_repository
        )
        recorder.start(STAGE_CABLE_LOSS, now=created_at)
        recorder.complete_with_stage_result(
            STAGE_CABLE_LOSS, reference, now=created_at
        )
        return reference

    def _measure_amplifier(
        self,
        prepared,
        instrument,
        *,
        cable_loss_path,
        driver_mapping_path=None,
    ):
        return create_amplifier_measurement(
            prepared_run=prepared,
            measurement_port=instrument,
            result_repository=self.result_repository,
            paths=self.paths,
            cable_loss_path=cable_loss_path,
            driver_mapping_path=driver_mapping_path,
            sleep_fn=lambda _: None,
        ).measure_all_frequencies()

    def test_gui_multi_plan_reaches_frozen_run_and_measurement_unchanged(self):
        page = self._page_with_multi_plan()
        official = self._official_from_page(page)
        prepared, _config_path = self._create_run(official)
        cable_reference = self._seed_cable_loss()

        instrument = _AmplifierSweepInstrument()
        result = self._measure_amplifier(
            prepared, instrument, cable_loss_path=cable_reference.path
        )

        sweep = result.frequencies[0].sweep_data
        self.assertEqual(sweep["input_power_dut"], self.TARGETS)
        self.assertEqual(
            sweep["sg_power"], tuple(value + 1.0 for value in self.TARGETS)
        )
        self.assertEqual(
            instrument.powers,
            [-40.0] + [value + 1.0 for value in self.TARGETS],
        )

        pointer = json.loads(
            (prepared.run_directory / AMPLIFIER_RESULT_PATH).read_text(
                encoding="utf-8"
            )
        )
        saved = json.loads(Path(pointer["path"]).read_text(encoding="utf-8"))
        self.assertEqual(
            saved["results"]["2.4"]["sweep_data"]["input_power_dut"],
            list(self.TARGETS),
        )
        self.assertTrue(
            (prepared.run_directory / CABLE_LOSS_INPUT_PATH).is_file()
        )
        self.assertEqual(
            self.repository.load_manifest(RUN_ID).status, RunStatus.COMPLETED
        )

    def test_gui_multi_plan_driver_flow_reaches_mapping_and_amplifier(self):
        """同一条多段点列：配置页 → 冻结运行 → 驱动映射产物 → 主功放扫描。"""

        page = self._page_with_multi_plan(driver_enabled=True)
        self.assertTrue(page.driver_mode_requested())
        official = self._official_from_page(page, driver_enabled=True)
        _prepared, config_path = self._create_run(official)

        # 冻结证据：改写全局编辑文档后，按 run_id 重开仍使用运行目录内的多段计划
        # 与驱动设置；后续测量也只接收这个重开出来的运行契约。
        changed = _fully_valid_gui_config(driver_enabled=True)
        changed["test_plan"]["signal_source"] = {
            "power_scan_plans": [
                {"start_power": 0.0, "step": 1.0, "stop_power": 1.0}
            ]
        }
        changed["test_plan"]["driver_mode"]["enabled"] = False
        config_path.write_text(json.dumps(changed), encoding="utf-8")
        frozen = load_prepared_run(
            RUN_ID, config_path=config_path, run_repository=self.repository
        )
        self.assertEqual(
            [
                plan.to_dict()
                for plan in frozen.configuration.test_plan.power_scan_plans
            ],
            self.PLANS,
        )
        self.assertTrue(frozen.configuration.test_plan.driver_enabled)

        # 线损：cable2=2 dB，衰减器 30 dB。映射假仪器返回源功率 -11 dB 的读数，
        # 补偿后输出 = 源功率 + 21 dB，因此每个目标都能在源功率范围内命中。
        cable_reference = self._seed_cable_loss(
            cable_losses={
                "2.4": {
                    "cable1": 1.0,
                    "cable2": 2.0,
                    "cable3": 0.0,
                    "cable4": 0.0,
                }
            }
        )
        mapping_case = create_driver_mapping_measurement(
            prepared_run=frozen,
            measurement_port=_AmplifierSweepInstrument(gain_db=-11.0),
            result_repository=self.result_repository,
            paths=self.paths,
            cable_loss_path=cable_reference.path,
            sleep_fn=lambda _: None,
        )
        mapping_case.measure_all_frequencies()

        mapping_path = frozen.run_directory / DRIVER_MAPPING_INPUT_PATH
        pointer = json.loads(mapping_path.read_text(encoding="utf-8"))
        mapping = json.loads(Path(pointer["path"]).read_text(encoding="utf-8"))
        rows = mapping["target_mapping"]["2.4"]
        self.assertEqual(
            tuple(row["target_input_power_dbm"] for row in rows), self.TARGETS
        )

        instrument = _AmplifierSweepInstrument(gain_db=0.0)
        result = self._measure_amplifier(
            frozen,
            instrument,
            cable_loss_path=cable_reference.path,
            driver_mapping_path=Path(pointer["path"]),
        )

        sweep = result.frequencies[0].sweep_data
        sources = tuple(row["source_power_dbm"] for row in rows)
        driver_outputs = tuple(row["driver_output_power_dbm"] for row in rows)
        # 主功放直接消费映射产物的目标表：信号源功率与 DUT 输入都逐点来自文件。
        self.assertEqual(sweep["sg_power"], sources)
        self.assertEqual(sweep["input_power_dut"], driver_outputs)
        self.assertEqual(instrument.powers, [-40.0] + list(sources))

        pointer = json.loads(
            (frozen.run_directory / AMPLIFIER_RESULT_PATH).read_text(
                encoding="utf-8"
            )
        )
        saved = json.loads(Path(pointer["path"]).read_text(encoding="utf-8"))
        saved_sweep = saved["results"]["2.4"]["sweep_data"]
        self.assertEqual(tuple(saved_sweep["sg_power"]), sources)
        self.assertEqual(
            tuple(saved_sweep["input_power_dut"]), driver_outputs
        )

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(
            manifest.stage(STAGE_DRIVER_MAPPING).status, StageStatus.COMPLETED
        )
        self.assertEqual(manifest.status, RunStatus.COMPLETED)


if __name__ == "__main__":
    unittest.main()
