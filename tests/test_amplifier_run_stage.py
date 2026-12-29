"""步骤 6 测试：把主功放的输入和结果迁移到运行目录契约。

覆盖验收标准：

- 省略显式来源时，主功放从当前运行目录读取 ``inputs/cable_loss.json``，驱动模式
  启用时再读取 ``inputs/driver_mapping.json``；当前运行缺少必需输入时在硬件动作前
  失败。显式选择的阶段结果（步骤 15）优先于运行引用。
- 主功放不会扫描全局目录选择最新校准数据；另一个运行目录的输入只有在用户显式
  选择并通过阶段契约/摘要校验后才会被使用。
- 驱动模式关闭时不要求映射文件存在，映射阶段在 manifest 中标记为 ``skipped``。
- 所有最终结果写入独立阶段目录（``test_results/<stage>/<measurement_id>.json``），
  运行目录只保存引用文档与拆分审计文件，完成时阶段状态与运行状态更新为
  ``completed``；未装配阶段结果仓库的旧兼容调用方仍写入运行目录。
"""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pyvisa import constants, errors

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.errors import MeasurementError
from app.gui_runtime import (
    build_external_stage_result_adoption,
    create_amplifier_measurement,
    create_cable_loss_measurement,
    prepare_configuration,
)
from application.dto import (
    AmplifierCalibrationInputs,
    AmplifierInputError,
    AmplifierMeasurementRequest,
    CableLossMeasurementResult,
    CableLossRow,
    DriverMappingInput,
    DriverMappingRawPoint,
    DriverMappingTargetPoint,
    DriverPowerMappingMeasurementResult,
    generate_measurement_id,
)
from application.dto.measurement_requests import StageResultDigest
from application.inputs import ResultInputReader
from application.measurements import AmplifierCalibrationError, AmplifierMeasurementUseCase
from application.measurements.amplifier_test import AMPLIFIER_SPLIT_SCHEMA_VERSION
from application.run_stages import (
    CALIBRATION_INPUTS_INPUT_PATH,
    RunStageRecorder,
    StageInputUnavailable,
    StageResultNotRecorded,
)
from application.ports.stage_result_repository import MeasurementStage
from domain.measurement.values import Frequency
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DRIVER_MAPPING_INPUT_PATH,
    HARDWARE_CONFIG_INPUT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    RunStatus,
    StageStatus,
)
from infrastructure.persistence.result_repository import FileMeasurementResultRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.filesystem.paths import PathService
from application.configuration_authoring import author_official_configuration
from tests.contract_doubles import MappingInputReader, amplifier_inputs
from tests.fakes import safety_cleanup_for
from instrument.measurement_factory import create_measurement_port
from tests.support.spectrum_bandwidth import SPECTRUM_IDENTITY, BandwidthState


RUN_ID = "20261022T153000Z_a1b2c3d4"
OTHER_RUN_ID = "20261022T160000Z_b2c3d4e5"
CREATED_AT = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)

CABLE_LOSSES = {"1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}}
# 目标 DUT 输入 -20 dBm 与默认 amplifier_inputs 的单点扫描计划一致；驱动映射
# 目标表必须与配置生成的目标点逐点相同（4.4）。
POWER_MAPPING = {"1.0": {"-20.0": -20.0}}


def _raw_mapping_view(driver_input):
    """按频点/源功率展示原始实测点；正式目标表仍由 ``target_mapping()`` 提供。"""
    return {
        point.frequency_ghz: {
            str(point.source_power_dbm): point.driver_output_power_dbm
        }
        for point in driver_input.raw_points
    }

# 步骤 17：新测量链路只消费显式选择的阶段结果或组合入口预检对象。用例测试用
# 预检对象代替真实文件读取，阶段目录边界另由显式输入用例覆盖。
_UNSET = object()


def _fully_valid_gui_config(*, driver_enabled=False) -> dict:
    """完整有效的 GUI 组合配置（默认驱动模式关闭，DUT 通道已确认接线）。"""
    return author_official_configuration({
        "schema_version": "1.1",
        "test_frequencies": [1.0],
        "signal_source": {"start_power": -20.0, "stop_power": -20.0, "step": 1.0},
        "compression_point": {"type": "1dB"},
        "driver_mode": (
            {"enabled": True, "max_input_power": 20.0}
            if driver_enabled
            else {"enabled": False}
        ),
        "attenuator": {"type": "30dB"},
        "dut_config": {
            "max_input_power": 30.0,
            "power_supply_count": 1,
            "drain_channel": {"supply_id": "PS1", "channel": "CH2"},
        },
        "instruments": {
            "signal_generator": {"address": "sim::sg", "model": "SG", "enabled": True},
            "spectrum_analyzer": {"address": "sim::sa", "model": "SA", "enabled": True},
            "power_supplies": {
                "PS1": {
                    "address": "sim::ps1",
                    "label": "PS1",
                    "model": "DP832A",
                    "full_code": "SIM1519",
                    "device_key": "rigol technologies:ps1",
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
        "power_supply_assignment": {
            "driver_amplifier": {
                "power_supply_count": 0,
                "supplies": {},
                "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0},
            },
            "dut_amplifier": {
                "power_supply_count": 1,
                "supplies": {"carrier": {"supply_id": "PS1", "channel": ["CH1", "CH2"]}},
                "power_plan": {
                    "power_sequence": [
                        {"supply_id": "PS1", "channel": "CH1"},
                        {"supply_id": "PS1", "channel": "CH2"},
                    ],
                    "inter_channel_delay_s": 2.0,
                },
            },
        },
    })


def _amplifier_config(*, driver_enabled=False) -> dict:
    """主功放服务契约使用的组合配置（映射已解析为服务载荷形状）。"""
    return {
        "test_frequencies": [1.0],
        "attenuator": {"type": "10dB"},
        "signal_source": {"start_power": -20, "stop_power": -20, "step": 1},
        "compression_point": {"type": "1dB"},
        "driver_mode": (
            {"enabled": True, "max_input_power": 20.0}
            if driver_enabled
            else {"enabled": False}
        ),
        "power_supply_assignment": {
            "dut_amplifier": {"supplies": {"PS1": {"name": "PS1", "channel": ["CH2"]}}}
        },
        "dut_config": {"max_input_power": 100},
    }


class _Instrument:
    """同时满足线损、驱动映射和主功放服务的最小仪器替身。"""

    def __init__(self, *, fail=False):
        self.measured = 0
        self.fail = fail
        self.rf_on_calls = 0
        self.rf_off_calls = 0
        self.powers = []

    def setup_driver_amplifier_power(self): pass
    def power_on_driver(self): pass
    def setup_dut_power(self): pass
    def power_on_sequence(self): pass
    def main_amplifier_power_plan(self): return ("PS1/CH2",)
    def power_on_main_amplifier(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()
    def verify_main_amplifier_power(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()
    def power_off_main_amplifier(self, *, timeout_s=10.0): pass
    def power_off_sequence(self): pass
    def set_power(self, power): self.powers.append(power)
    def set_frequency(self, _frequency): pass
    def set_center_frequency(self, _frequency): pass
    def set_span(self, _span): pass
    def rf_output_on(self): self.rf_on_calls += 1
    def rf_output_off(self): self.rf_off_calls += 1
    def power_off_driver(self): pass
    def read_voltage(self, _name, _channel): return 28.0
    def read_current(self, _name, _channel): return 1.0

    def measure_power_with_average(self):
        if self.fail:
            raise RuntimeError("measurement failed")
        self.measured += 1
        return -10.0

    def close_all(self, close_rf=False):
        return []


class _CompressingInstrument(_Instrument):
    """按当前信号源功率返回带压缩的读数。

    默认曲线在源功率高于 -16 dBm 后把增益降到 19 dB（下降 1 dB）。测试也可以传入
    ``gain_for`` 自定义增益曲线，用于验证跨段扫描时压缩判据仍沿用全局小信号增益。
    测试令线损与衰减器为 0，补偿后的 DUT 输出就等于这里返回的原始功率，因此增益
    下降完全来自被测件曲线，与线损计算无关。
    """

    def __init__(self, gain_for=None):
        super().__init__()
        self._source_power = 0.0
        self._gain_for = (
            gain_for
            if gain_for is not None
            else (lambda source: 20.0 if source <= -16.0 else 19.0)
        )

    def set_power(self, power):
        self._source_power = float(power)
        super().set_power(power)

    def measure_power_with_average(self):
        self.measured += 1
        return self._source_power + self._gain_for(self._source_power)


class _Context:
    def __init__(self, run_id):
        self.run_id = run_id


class _FailingCommitRepository:
    """把主功放阶段提交为 completed 时的 manifest 写入注入失败。"""

    def __init__(self, repository):
        self.repository = repository

    def __getattr__(self, name):
        return getattr(self.repository, name)

    def commit_stage_files(self, run_id, stage, files, **kwargs):
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("manifest commit failed"),
        ):
            return self.repository.commit_stage_files(run_id, stage, files, **kwargs)

    def mutate_manifest(self, run_id, mutation, *, operation, now=None, **kwargs):
        if operation.startswith("complete:"):
            raise OSError("manifest commit failed")
        return self.repository.mutate_manifest(
            run_id, mutation, operation=operation, now=now, **kwargs
        )

    def update_manifest(self, run_id, manifest, *, now=None, **kwargs):
        return self.repository.update_manifest(run_id, manifest, now=now, **kwargs)


class _FailingRunCompleteRepository:
    """把运行级状态写为 completed 时的 manifest 写入注入失败。"""

    def __init__(self, repository):
        self.repository = repository

    def __getattr__(self, name):
        return getattr(self.repository, name)

    def mutate_manifest(self, run_id, mutation, *, operation, now=None, **kwargs):
        if operation == "complete_run":
            raise OSError("run complete failed")
        return self.repository.mutate_manifest(
            run_id, mutation, operation=operation, now=now, **kwargs
        )

    def update_manifest(self, run_id, manifest, *, now=None, **kwargs):
        return self.repository.update_manifest(run_id, manifest, now=now, **kwargs)


class AmplifierRunStageTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.paths = PathService(self.base)
        self.repository = RunRepository(self.base / "runs")
        self.result_repository = FileMeasurementResultRepository(
            results_directory=self.base / "test_results"
        )
        self.stage_repository = FileStageResultRepository(paths=self.paths)

    def _create_run(self, run_id=RUN_ID):
        layout, _manifest = self.repository.create_run(
            {"run_id": run_id}, run_id=run_id, now=CREATED_AT
        )
        return layout

    def _complete_cable_loss(self, run_id=RUN_ID, *, cable_losses=CABLE_LOSSES):
        recorder = RunStageRecorder(self.repository, run_id)
        recorder.start(STAGE_CABLE_LOSS, now=CREATED_AT)
        recorder.complete(
            STAGE_CABLE_LOSS,
            {"run_id": run_id, "cable_losses": cable_losses},
            now=CREATED_AT,
        )
        if run_id == RUN_ID:
            self._seeded_cable_losses = cable_losses
        return recorder

    def _driver_mapping_result(self, run_id=RUN_ID, *, mapping=POWER_MAPPING):
        return DriverPowerMappingMeasurementResult(
            run_id=run_id,
            measurement_id=generate_measurement_id(),
            raw_points=tuple(
                DriverMappingRawPoint(
                    frequency_ghz=frequency,
                    source_power_dbm=float(source),
                    driver_output_power_dbm=float(output),
                )
                for frequency, bucket in mapping.items()
                for source, output in bucket.items()
            ),
            # 正式输入要求每个测试频点都有目标点；测试用目标输入等于原始输出。
            target_points=tuple(
                DriverMappingTargetPoint(
                    frequency_ghz=frequency,
                    target_input_power_dbm=float(output),
                    source_power_dbm=float(source),
                    driver_output_power_dbm=float(output),
                )
                for frequency, bucket in mapping.items()
                for source, output in bucket.items()
            ),
        )

    def _save_stage_cable_loss(self, *, cable_losses=CABLE_LOSSES, run_id=RUN_ID):
        """把一份正式线损结果写入阶段目录，返回其引用（不登记运行引用）。"""
        result = CableLossMeasurementResult(
            run_id=run_id,
            measurement_id=generate_measurement_id(),
            points=tuple(
                CableLossRow(frequency_ghz=frequency, cable_losses=values)
                for frequency, values in cable_losses.items()
            ),
        )
        return self.stage_repository.save(MeasurementStage.CABLE_LOSS, result)

    def _save_stage_driver_mapping(self, *, mapping=POWER_MAPPING):
        """把一份正式驱动映射结果写入阶段目录，返回其引用。"""
        return self.stage_repository.save(
            MeasurementStage.DRIVER_MAPPING,
            self._driver_mapping_result(mapping=mapping),
        )

    def _complete_driver_mapping(self, run_id=RUN_ID, *, mapping=POWER_MAPPING):
        recorder = RunStageRecorder(self.repository, run_id)
        result = self._driver_mapping_result(run_id, mapping=mapping)
        recorder.start(STAGE_DRIVER_MAPPING, now=CREATED_AT)
        recorder.complete(
            STAGE_DRIVER_MAPPING,
            result.to_dict(),
            now=CREATED_AT,
        )
        if run_id == RUN_ID:
            self._seeded_driver_mapping = DriverMappingInput.from_result(result)
        return recorder

    def _request(
        self,
        run_id=RUN_ID,
        *,
        instrument=None,
        token=None,
        repository=None,
        driver_enabled=False,
        inputs=None,
        reader=None,
        recorder=None,
        loss_data=_UNSET,
        cable_loss_path=None,
        cable_loss_digest=None,
        driver_mapping_path=None,
        driver_mapping_digest=None,
    ):
        layout = self.repository.layout(run_id)
        instrument = instrument or _Instrument()
        calibration_inputs = None
        if loss_data is not _UNSET and loss_data is not None:
            calibration_inputs = AmplifierCalibrationInputs(loss_data=loss_data)
        elif cable_loss_path is None:
            seeded_losses = getattr(self, "_seeded_cable_losses", None)
            if seeded_losses is not None:
                calibration_inputs = AmplifierCalibrationInputs(
                    loss_data={"cable_losses": seeded_losses},
                    driver_mapping=getattr(
                        self, "_seeded_driver_mapping", None
                    ),
                )
        return AmplifierMeasurementRequest(
            configuration=_amplifier_config(driver_enabled=driver_enabled),
            context=_Context(run_id),
            run_directory=layout.run_directory,
            measurement_port=instrument,
            inputs=inputs or amplifier_inputs(driver_enabled=driver_enabled),
            safety_cleanup=safety_cleanup_for(instrument),
            result_repository=repository or self.result_repository,
            input_reader=reader or ResultInputReader(self.result_repository),
            stage_result_repository=self.stage_repository,
            stage_recorder=recorder
            or RunStageRecorder(
                self.repository, run_id, stage_results=self.stage_repository
            ),
            cancellation_token=token,
            calibration_inputs=calibration_inputs,
            cable_loss_path=cable_loss_path,
            cable_loss_digest=cable_loss_digest,
            driver_mapping_path=driver_mapping_path,
            driver_mapping_digest=driver_mapping_digest,
            safety_options={"owns_measurement_port": True},
        )

    def _run_directory(self, run_id=RUN_ID):
        return self.repository.layout(run_id).run_directory

    def _contract_prepared(self, layout, *, configuration=None, run_id=RUN_ID):
        """运行契约替身：冻结快照解析为运行目录内的固定路径。

        组合入口测试只验证“在连接仪器前失败”，因此替身直接给出运行目录内的硬件
        快照路径，不触发 manifest 校验（那部分由 test_run_service 与门禁覆盖）。
        """
        return SimpleNamespace(
            configuration=configuration if configuration is not None else object(),
            context=SimpleNamespace(run_id=run_id),
            run_id=run_id,
            run_directory=layout.run_directory,
            run_repository=self.repository,
            hardware_config_path=layout.run_directory / HARDWARE_CONFIG_INPUT_PATH,
            hardware_connection_path=(
                lambda self=None: layout.run_directory / HARDWARE_CONFIG_INPUT_PATH
            ),
        )

    # -- 结果归属当前运行 --------------------------------------------------

    def test_completed_result_belongs_to_current_run(self):
        layout = self._create_run()
        self._complete_cable_loss()
        use_case = AmplifierMeasurementUseCase(self._request(), sleep_fn=lambda _: None)

        result = use_case.measure_all_frequencies()

        # 步骤 20：权威结果写入阶段目录，运行目录只保存引用文档。
        stage_path = Path(result.result_reference["archive_path"])
        self.assertTrue(stage_path.is_file())
        self.assertEqual(stage_path.parent, self.paths.amplifier_results_dir)
        payload = json.loads(stage_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["run_id"], RUN_ID)
        self.assertIn("results", payload)

        pointer_path = layout.run_directory / AMPLIFIER_RESULT_PATH
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        self.assertEqual(pointer["path"], str(stage_path))
        self.assertEqual(pointer["measurement_id"], result.measurement_id)

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.status, RunStatus.COMPLETED)
        stage = manifest.stage(STAGE_AMPLIFIER)
        self.assertEqual(stage.status, StageStatus.COMPLETED)
        self.assertEqual(stage.result, AMPLIFIER_RESULT_PATH)

        outputs = {item.path: item for item in manifest.outputs}
        self.assertIn(AMPLIFIER_RESULT_PATH, outputs)
        self.assertIsNotNone(outputs[AMPLIFIER_RESULT_PATH].sha256)
        self.assertEqual(
            outputs[AMPLIFIER_RESULT_PATH].size_bytes,
            pointer_path.stat().st_size,
        )
        self.assertEqual(manifest.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)

    def test_split_files_are_written_and_registered(self):
        layout = self._create_run()
        self._complete_cable_loss()
        AmplifierMeasurementUseCase(self._request(), sleep_fn=lambda _: None).measure_all_frequencies()

        split_path = layout.run_directory / "results" / "amplifier_measurement_1.0.json"
        self.assertTrue(split_path.is_file())
        split = json.loads(split_path.read_text(encoding="utf-8"))
        self.assertEqual(split["schema_version"], AMPLIFIER_SPLIT_SCHEMA_VERSION)
        self.assertEqual(split["stage"], STAGE_AMPLIFIER)
        self.assertEqual(split["run_id"], RUN_ID)
        self.assertEqual(split["measurement_type"], "amplifier")
        self.assertEqual(split["frequency"], "1.0")
        self.assertIn("result", split)

        outputs = {item.path for item in self.repository.load_manifest(RUN_ID).outputs}
        self.assertIn(AMPLIFIER_RESULT_PATH, outputs)
        self.assertIn("results/amplifier_measurement_1.0.json", outputs)

    def test_result_is_loadable_from_run_directory(self):
        layout = self._create_run()
        self._complete_cable_loss()
        AmplifierMeasurementUseCase(self._request(), sleep_fn=lambda _: None).measure_all_frequencies()

        pointer = json.loads(
            (layout.run_directory / AMPLIFIER_RESULT_PATH).read_text(encoding="utf-8")
        )
        saved = json.loads(Path(pointer["path"]).read_text(encoding="utf-8"))
        self.assertIn("1.0", saved["results"])
        self.assertIn("sweep_data", saved["results"]["1.0"])

    def test_driver_mode_completes_with_mapping_from_current_run(self):
        self._create_run()
        self._complete_cable_loss()
        self._complete_driver_mapping()
        instrument = _Instrument()

        use_case = AmplifierMeasurementUseCase(
            self._request(instrument=instrument, driver_enabled=True),
            sleep_fn=lambda _: None,
        )
        # 驱动映射输入来自当前运行；正式对象携带目标网格，原始点只作审计。
        self.assertEqual(_raw_mapping_view(use_case.driver_mapping), POWER_MAPPING)
        self.assertEqual(
            use_case.driver_mapping.target_mapping(), {"1.0": {-20.0: (-20.0, -20.0)}}
        )

        result = use_case.measure_all_frequencies()

        self.assertEqual(instrument.measured, 1)
        # 扫描直接使用目标网格：信号源设为反查源功率，DUT 输入取插值驱放输出。
        self.assertEqual(instrument.powers, [-40, -20.0])
        frequency = result.frequencies[0]
        self.assertEqual(frequency.sweep_data["sg_power"], (-20.0,))
        self.assertEqual(frequency.sweep_data["input_power_dut"], (-20.0,))
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage(STAGE_DRIVER_MAPPING).status, StageStatus.COMPLETED)
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)

    def test_imported_stage_results_complete_run_after_amplifier(self):
        """两个外部上游结果先登记引用；主功放完成后整个运行应收敛为 completed。"""
        config_path = self.base / "config.json"
        config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)), encoding="utf-8"
        )
        prepared = prepare_configuration(
            str(config_path), run_id=RUN_ID, run_repository=self.repository
        )
        cable_reference = self._save_stage_cable_loss()
        mapping_reference = self._save_stage_driver_mapping()

        adoption = build_external_stage_result_adoption(self.paths)
        self.assertTrue(
            adoption.adopt(
                prepared,
                MeasurementStage.CABLE_LOSS,
                cable_reference.path,
                digest=StageResultDigest(
                    sha256=cable_reference.sha256,
                    size_bytes=cable_reference.size_bytes,
                ),
                consumer="amplifier",
            )
        )
        self.assertTrue(
            adoption.adopt(
                prepared,
                MeasurementStage.DRIVER_MAPPING,
                mapping_reference.path,
                digest=StageResultDigest(
                    sha256=mapping_reference.sha256,
                    size_bytes=mapping_reference.size_bytes,
                ),
                consumer="amplifier",
            )
        )
        imported_manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(
            imported_manifest.stage(STAGE_CABLE_LOSS).status,
            StageStatus.COMPLETED,
        )
        self.assertEqual(
            imported_manifest.stage(STAGE_DRIVER_MAPPING).status,
            StageStatus.COMPLETED,
        )
        self.assertEqual(imported_manifest.status, RunStatus.RUNNING)

        amplifier_case = create_amplifier_measurement(
            prepared_run=prepared,
            result_repository=self.result_repository,
            paths=self.paths,
            cable_loss_path=cable_reference.path,
            driver_mapping_path=mapping_reference.path,
            cable_loss_digest=StageResultDigest(
                sha256=cable_reference.sha256, size_bytes=cable_reference.size_bytes
            ),
            driver_mapping_digest=StageResultDigest(
                sha256=mapping_reference.sha256, size_bytes=mapping_reference.size_bytes
            ),
            measurement_port=_Instrument(),
            sleep_fn=lambda _: None,
        )
        amplifier_case.measure_all_frequencies()

        completed = self.repository.load_manifest(RUN_ID)
        self.assertEqual(completed.status, RunStatus.COMPLETED)
        self.assertEqual(completed.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
        self.assertEqual(completed.stage(STAGE_DRIVER_MAPPING).status, StageStatus.COMPLETED)
        self.assertEqual(completed.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)

    def test_driver_mode_initial_source_setting_respects_max_input_power(self):
        self._create_run()
        self._complete_cable_loss()
        self._complete_driver_mapping(mapping={"1.0": {"-49.0": -20.0}})
        instrument = _Instrument()
        inputs = amplifier_inputs(
            driver_enabled=True,
            driver_max_input_power_dbm=-45.0,
        )

        use_case = AmplifierMeasurementUseCase(
            self._request(
                instrument=instrument,
                driver_enabled=True,
                inputs=inputs,
            ),
            sleep_fn=lambda _: None,
        )

        # 初始化设定与正式映射点都不能超过新上限。
        use_case.measure_all_frequencies()
        self.assertEqual(instrument.powers[0], -45.0)
        self.assertLessEqual(max(instrument.powers), -45.0)

    def test_driver_mode_rejects_mapping_with_wrong_target_power_before_hardware(self):
        """目标表功率与配置生成的 DUT 目标点不同时不得开始扫描。"""

        self._create_run()
        self._complete_cable_loss()
        self._complete_driver_mapping(mapping={"1.0": {"-20.0": -10.0}})
        instrument = _Instrument()

        with self.assertRaisesRegex(AmplifierInputError, "目标点|不一致"):
            AmplifierMeasurementUseCase(
                self._request(instrument=instrument, driver_enabled=True),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(instrument.measured, 0)
        self.assertFalse((self._run_directory() / AMPLIFIER_RESULT_PATH).exists())

    def test_driver_mode_rejects_mapping_with_missing_target_points(self):
        """目标表缺点时不能把部分映射当作完整网格。"""

        self._create_run()
        self._complete_cable_loss()
        self._complete_driver_mapping(mapping={"1.0": {"-20.0": -20.0}})
        instrument = _Instrument()
        inputs = amplifier_inputs(
            driver_enabled=True,
            start_power_dbm=-21.0,
            stop_power_dbm=-20.0,
            step_db=1.0,
        )

        with self.assertRaisesRegex(AmplifierInputError, "数量|缺少|完整覆盖"):
            AmplifierMeasurementUseCase(
                self._request(instrument=instrument, driver_enabled=True, inputs=inputs),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(instrument.measured, 0)

    def test_driver_mode_rejects_mapping_with_out_of_order_targets(self):
        """顺序不同的目标表不静默排序，必须拒绝。"""

        self._create_run()
        self._complete_cable_loss()
        # 目标表按 -20 → -21 写入，而配置生成的目标点顺序是 -21 → -20。
        self._complete_driver_mapping(
            mapping={"1.0": {"-20.0": -20.0, "-21.0": -21.0}}
        )
        instrument = _Instrument()
        inputs = amplifier_inputs(
            driver_enabled=True,
            start_power_dbm=-21.0,
            stop_power_dbm=-20.0,
            step_db=1.0,
        )

        with self.assertRaisesRegex(AmplifierInputError, "第 1 个目标点|不一致"):
            AmplifierMeasurementUseCase(
                self._request(instrument=instrument, driver_enabled=True, inputs=inputs),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(instrument.measured, 0)

    def test_disabled_driver_mode_marks_mapping_stage_skipped(self):
        self._create_run()
        self._complete_cable_loss()
        instrument = _Instrument()

        AmplifierMeasurementUseCase(
            self._request(instrument=instrument, driver_enabled=False),
            sleep_fn=lambda _: None,
        ).measure_all_frequencies()

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage(STAGE_DRIVER_MAPPING).status, StageStatus.SKIPPED)
        self.assertFalse(
            (self._run_directory() / DRIVER_MAPPING_INPUT_PATH).exists()
        )
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)

    # -- 多段功率扫描：无驱动反算与驱动目标网格 ------------------------------

    def test_no_driver_multi_plan_uses_shared_targets_and_per_frequency_cable_loss(self):
        """步骤 5.3：多段计划合并后的目标点逐频点进入无驱动扫描。"""

        inputs = replace(
            amplifier_inputs(
                power_scan_plans=((-10.0, 2.0, -6.0), (-6.0, 1.0, -3.0)),
                attenuator_db=0.0,
                max_input_power_dbm=100.0,
                compression_db=5.0,
            ),
            frequencies=(Frequency.from_ghz(1.0), Frequency.from_ghz(2.4)),
        )
        self._create_run()
        self._complete_cable_loss(
            cable_losses={
                "1.0": {"cable1": 1.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
                "2.4": {"cable1": 2.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
            }
        )
        instrument = _Instrument()

        result = AmplifierMeasurementUseCase(
            self._request(instrument=instrument, driver_enabled=False, inputs=inputs),
            sleep_fn=lambda _: None,
        ).measure_all_frequencies()

        expected_targets = [-10.0, -8.0, -6.0, -5.0, -4.0, -3.0]
        sweeps = {item.frequency_ghz: item.sweep_data for item in result.frequencies}
        self.assertEqual(sweeps["1.0"]["input_power_dut"], tuple(expected_targets))
        self.assertEqual(sweeps["2.4"]["input_power_dut"], tuple(expected_targets))
        # 线①按频点各自反算：1.0 GHz 加 1 dB，2.4 GHz 加 2 dB。
        self.assertEqual(
            sweeps["1.0"]["sg_power"],
            tuple(value + 1.0 for value in expected_targets),
        )
        self.assertEqual(
            sweeps["2.4"]["sg_power"],
            tuple(value + 2.0 for value in expected_targets),
        )
        self.assertEqual(instrument.measured, len(expected_targets) * 2)
        self.assertEqual(
            instrument.powers,
            [-40]
            + [value + 1.0 for value in expected_targets]
            + [-40]
            + [value + 2.0 for value in expected_targets],
        )

    def test_no_driver_multi_plan_source_limit_fails_before_rf_or_scan(self):
        """步骤 5.3：前段合法、后段越界时，整组点在任何 RF/扫描动作之前失败。"""

        # 1 GHz 上线①为 2 dB：第一段 16/18 dBm 反算 18/20 dBm 都合法；第二段
        # 的 19 dBm 反算到 21 dBm 才越界。单段用例无法发现“只预检第一段”的回归。
        inputs = amplifier_inputs(
            power_scan_plans=((16.0, 2.0, 18.0), (18.0, 1.0, 19.0)),
            attenuator_db=0.0,
            max_input_power_dbm=100.0,
        )
        self._create_run()
        self._complete_cable_loss(
            cable_losses={
                "1.0": {"cable1": 2.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
            }
        )
        instrument = _Instrument()

        with self.assertRaisesRegex(AmplifierInputError, r"19 dBm.*21 dBm"):
            AmplifierMeasurementUseCase(
                self._request(instrument=instrument, driver_enabled=False, inputs=inputs),
                sleep_fn=lambda _: None,
            ).measure_all_frequencies()

        self.assertEqual(instrument.rf_on_calls, 0)
        self.assertEqual(instrument.measured, 0)
        self.assertEqual(instrument.powers, [])
        self.assertEqual(
            self.repository.load_manifest(RUN_ID).stage(STAGE_AMPLIFIER).status,
            StageStatus.FAILED,
        )
        self.assertFalse((self._run_directory() / AMPLIFIER_RESULT_PATH).exists())

    def test_no_driver_second_frequency_range_failure_precedes_all_device_actions(self):
        """多频点运行必须一次预检全部频点，不能先上电扫完第一个频点。"""

        class _RecordingInstrument(_Instrument):
            def __init__(self):
                super().__init__()
                self.operations = []

            def setup_dut_power(self):
                self.operations.append("setup_dut_power")

            def power_on_sequence(self):
                self.operations.append("power_on_sequence")

            def set_power(self, power):
                self.operations.append(("set_power", power))
                super().set_power(power)

            def set_frequency(self, frequency):
                self.operations.append(("set_frequency", frequency))

            def set_center_frequency(self, frequency):
                self.operations.append(("set_center_frequency", frequency))

            def set_span(self, span):
                self.operations.append(("set_span", span))

        inputs = replace(
            amplifier_inputs(
                power_scan_plans=((16.0, 2.0, 18.0), (18.0, 1.0, 19.0)),
                attenuator_db=0.0,
                max_input_power_dbm=100.0,
            ),
            frequencies=(Frequency.from_ghz(1.0), Frequency.from_ghz(2.0)),
        )
        self._create_run()
        self._complete_cable_loss(
            cable_losses={
                "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
                "2.0": {"cable1": 2.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
            }
        )
        instrument = _RecordingInstrument()

        with self.assertRaisesRegex(AmplifierInputError, r"19 dBm.*21 dBm"):
            AmplifierMeasurementUseCase(
                self._request(instrument=instrument, driver_enabled=False, inputs=inputs),
                sleep_fn=lambda _: None,
            ).measure_all_frequencies()

        self.assertEqual(instrument.operations, [])
        self.assertEqual(instrument.rf_on_calls, 0)
        self.assertEqual(instrument.measured, 0)
        self.assertEqual(instrument.powers, [])
        self.assertEqual(
            self.repository.load_manifest(RUN_ID).stage(STAGE_AMPLIFIER).status,
            StageStatus.FAILED,
        )
        self.assertFalse((self._run_directory() / AMPLIFIER_RESULT_PATH).exists())

    def test_no_driver_multi_plan_stops_at_the_compression_target(self):
        """步骤 5.3：达到压缩目标后停止，不会把后面的计划点扫完。"""

        inputs = amplifier_inputs(
            power_scan_plans=((-20.0, 2.0, -14.0), (-14.0, 1.0, -11.0)),
            attenuator_db=0.0,
            max_input_power_dbm=100.0,
            compression_db=1.0,
        )
        self._create_run()
        self._complete_cable_loss(
            cable_losses={
                "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
            }
        )
        instrument = _CompressingInstrument()

        result = AmplifierMeasurementUseCase(
            self._request(instrument=instrument, driver_enabled=False, inputs=inputs),
            sleep_fn=lambda _: None,
        ).measure_all_frequencies()

        sweep = result.frequencies[0].sweep_data
        self.assertEqual(sweep["input_power_dut"], (-20.0, -18.0, -16.0, -14.0))
        self.assertEqual(sweep["sg_power"], (-20.0, -18.0, -16.0, -14.0))
        self.assertEqual(instrument.measured, 4)
        self.assertTrue(result.frequencies[0].compression_achieved)

    def test_no_driver_multi_plan_compression_is_measured_from_the_global_small_signal_gain(self):
        """步骤 5.3：第二段才达到压缩目标时，判据仍用全局小信号增益且保留触发点。"""

        # 目标点：-20,-18,-16,-14 | -13,-12,-11,-10。第二段从 -14 起增益缓慢下降：
        # -13: -0.4 dB、-12: -0.8 dB、-11: -1.2 dB（达到 1 dB 压缩目标）。
        # 若实现每段重置基线，-11 相对第二段自身基线只降 0.8 dB，不会停止；
        # 只有沿用第一段小信号增益才会在 -11 停止，并留下尚未扫描的 -10。
        inputs = amplifier_inputs(
            power_scan_plans=((-20.0, 2.0, -14.0), (-14.0, 1.0, -10.0)),
            attenuator_db=0.0,
            max_input_power_dbm=100.0,
            compression_db=1.0,
        )
        self._create_run()
        self._complete_cable_loss(
            cable_losses={
                "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
            }
        )
        instrument = _CompressingInstrument(
            gain_for=lambda source: (
                20.0 if source <= -14.0 else 20.0 - (source + 14.0) * 0.4
            )
        )

        result = AmplifierMeasurementUseCase(
            self._request(instrument=instrument, driver_enabled=False, inputs=inputs),
            sleep_fn=lambda _: None,
        ).measure_all_frequencies()

        sweep = result.frequencies[0].sweep_data
        self.assertEqual(
            sweep["input_power_dut"], (-20.0, -18.0, -16.0, -14.0, -13.0, -12.0, -11.0)
        )
        self.assertEqual(
            sweep["sg_power"], (-20.0, -18.0, -16.0, -14.0, -13.0, -12.0, -11.0)
        )
        self.assertEqual(instrument.measured, 7)
        self.assertTrue(result.frequencies[0].compression_achieved)

    def test_driver_mode_multi_plan_consumes_every_target_in_order(self):
        """步骤 5.3：驱动模式使用映射目标表的完整多段点列。"""

        inputs = amplifier_inputs(
            power_scan_plans=((-10.0, 2.0, -6.0), (-6.0, 1.0, -3.0)),
            driver_enabled=True,
            attenuator_db=0.0,
            max_input_power_dbm=100.0,
            compression_db=5.0,
        )
        self._create_run()
        self._complete_cable_loss()
        targets = (-10.0, -8.0, -6.0, -5.0, -4.0, -3.0)
        mapping = {
            "1.0": {str(target - 1.0): target for target in targets},
        }
        self._complete_driver_mapping(mapping=mapping)
        instrument = _Instrument()

        result = AmplifierMeasurementUseCase(
            self._request(instrument=instrument, driver_enabled=True, inputs=inputs),
            sleep_fn=lambda _: None,
        ).measure_all_frequencies()

        sweep = result.frequencies[0].sweep_data
        self.assertEqual(sweep["input_power_dut"], targets)
        self.assertEqual(
            sweep["sg_power"], tuple(target - 1.0 for target in targets)
        )
        self.assertEqual(
            instrument.powers, [-40] + [target - 1.0 for target in targets]
        )

    # -- 输入隔离与前置失败 ------------------------------------------------


    def test_driver_mode_without_mapping_fails_before_hardware(self):
        self._create_run()
        self._complete_cable_loss()
        instrument = _Instrument()

        with self.assertRaisesRegex(StageInputUnavailable, "驱动映射"):
            AmplifierMeasurementUseCase(
                self._request(instrument=instrument, driver_enabled=True),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(instrument.measured, 0)
        self.assertEqual(
            self.repository.load_manifest(RUN_ID).stage(STAGE_DRIVER_MAPPING).status,
            StageStatus.PENDING,
        )

    def test_structurally_invalid_selected_cable_loss_is_rejected(self):
        layout = self._create_run()
        instrument = _Instrument()
        reference = self._save_stage_cable_loss()
        # 阶段文件本身是正式结果，但读取出的线损结构缺少 cable1/cable4，
        # 无法支撑计算：结构校验仍在任何硬件动作前失败。
        reader = MappingInputReader(
            cable_loss={"cable_losses": {"1.0": {"cable2": 0.0}}}
        )

        with self.assertRaises(AmplifierCalibrationError):
            AmplifierMeasurementUseCase(
                self._request(
                    instrument=instrument,
                    reader=reader,
                    loss_data=None,
                    cable_loss_path=reference.path,
                ),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(instrument.measured, 0)
        self.assertFalse((layout.run_directory / AMPLIFIER_RESULT_PATH).exists())

    def test_formal_measurement_requires_an_explicit_input(self):
        self._create_run()
        instrument = _Instrument()

        with self.assertRaises(StageInputUnavailable):
            AmplifierMeasurementUseCase(
                self._request(instrument=instrument, loss_data=None),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(instrument.measured, 0)


    def test_global_compatibility_calibration_is_not_used_as_input(self):
        compat = self.base / "test_results" / "cable_loss_results.json"
        compat.parent.mkdir(parents=True, exist_ok=True)
        compat.write_text(
            json.dumps({"run_id": RUN_ID, "cable_losses": CABLE_LOSSES}), encoding="utf-8"
        )
        self._create_run()

        with self.assertRaises(StageInputUnavailable):
            AmplifierMeasurementUseCase(self._request(), sleep_fn=lambda _: None)


    def test_selected_cross_run_input_is_recorded_with_its_source_run(self):
        """显式选择其它运行的阶段结果时，本次运行记录消费来源而不伪装成自身产出。"""
        self._create_run()
        self._create_run(OTHER_RUN_ID)
        # 本运行的线损阶段照常完成（只是不作为本次测量输入），否则运行无法收敛。
        self._complete_cable_loss()
        source = self._save_stage_cable_loss(run_id=OTHER_RUN_ID)

        result = AmplifierMeasurementUseCase(
            self._request(loss_data=None, cable_loss_path=source.path),
            sleep_fn=lambda _: None,
        ).measure_all_frequencies()

        self.assertTrue(result.frequencies)
        document = self.repository.read_run_json(
            RUN_ID, CALIBRATION_INPUTS_INPUT_PATH
        )
        [entry] = document["inputs"]
        self.assertEqual(entry["measurement_type"], "amplifier")
        self.assertEqual(entry["stage"], MeasurementStage.CABLE_LOSS.value)
        self.assertEqual(entry["measurement_id"], source.measurement_id)
        self.assertEqual(Path(entry["path"]), source.path)
        self.assertEqual(entry["sha256"], source.sha256)
        self.assertEqual(entry["size_bytes"], source.size_bytes)
        # 来源运行是产生这份阶段的运行，而不是消费它的当前运行。
        self.assertEqual(entry["source_run_id"], OTHER_RUN_ID)
        # 本运行自己的输出引用仍按原契约登记到 manifest。
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)

    def test_source_registration_failure_stops_before_any_measurement(self):
        """来源登记失败必须中止启动，不能带着无法追溯的输入开始硬件动作。"""
        layout = self._create_run()
        instrument = _Instrument()

        class _FailingSourceRecorder(RunStageRecorder):
            def record_calibration_inputs(self, sources, *, now=None):
                raise OSError("source registration failed")

        with self.assertRaisesRegex(OSError, "source registration failed"):
            AmplifierMeasurementUseCase(
                self._request(
                    instrument=instrument,
                    loss_data=None,
                    recorder=_FailingSourceRecorder(
                        self.repository, RUN_ID, stage_results=self.stage_repository
                    ),
                    cable_loss_path=self._save_stage_cable_loss().path,
                ),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(instrument.measured, 0)
        self.assertFalse((layout.run_directory / AMPLIFIER_RESULT_PATH).exists())

    # -- 失败与取消 --------------------------------------------------------

    def test_measurement_failure_marks_stage_failed_without_result_files(self):
        layout = self._create_run()
        self._complete_cable_loss()
        use_case = AmplifierMeasurementUseCase(
            self._request(instrument=_Instrument(fail=True)), sleep_fn=lambda _: None
        )

        with self.assertRaisesRegex(RuntimeError, "measurement failed"):
            use_case.measure_all_frequencies()

        manifest = self.repository.load_manifest(RUN_ID)
        stage = manifest.stage(STAGE_AMPLIFIER)
        self.assertEqual(stage.status, StageStatus.FAILED)
        self.assertIn("measurement failed", stage.error)
        self.assertFalse((layout.run_directory / AMPLIFIER_RESULT_PATH).exists())
        self.assertTrue(manifest.outputs == ())
        # 运行随阶段失败同步收敛为 failed，不会长期停留在 running。
        self.assertEqual(manifest.status, RunStatus.FAILED)

    def test_stage_failure_does_not_append_suppressed_unrelated_context_notes(self):
        self._create_run()
        self._complete_cable_loss()
        unrelated = ValueError("unrelated staged context")
        unrelated.add_note("unrelated suppressed context note")
        failure = RuntimeError("measurement failed")

        class _ContextFailureInstrument(_Instrument):
            def measure_power_with_average(self):
                failure.__context__ = unrelated
                failure.__suppress_context__ = True
                raise failure

        use_case = AmplifierMeasurementUseCase(
            self._request(instrument=_ContextFailureInstrument()),
            sleep_fn=lambda _: None,
        )

        with self.assertRaises(RuntimeError) as raised:
            use_case.measure_all_frequencies()

        self.assertIs(raised.exception, failure)
        stage = self.repository.load_manifest(RUN_ID).stage(STAGE_AMPLIFIER)
        self.assertEqual(stage.status, StageStatus.FAILED)
        self.assertIn("measurement failed", stage.error)
        self.assertNotIn("unrelated suppressed context note", stage.error)
        self.assertNotIn("unrelated staged context", stage.error)

    def test_real_entry_recorder_failure_during_recovery_does_not_retry_or_resend_write(self):
        class _Resource:
            def __init__(self, address, *, identity=None):
                self.address = address
                self.timeout = None
                self.closed = False
                self.commands = []
                self.identity = identity
                self.bandwidth = BandwidthState()
                self.continuous = True
                self.rf_on = False
                self.center_hz = 1.9e9
                self.primary_visa_fault = None
                self.outputs = {}
                self.voltage_settings = {}
                self.current_settings = {}

            def write(self, command):
                self.commands.append(("write", command))
                if self.address == "SA":
                    if command == "INIT:CONT OFF":
                        self.continuous = False
                    elif command == "INIT:CONT ON":
                        self.continuous = True
                    elif command.startswith("FREQ:CENT "):
                        self.center_hz = float(command.split(" ", 1)[1])
                    self.bandwidth.write(command)
                elif self.address == "SG":
                    if command == "OUTP:STAT ON":
                        self.rf_on = True
                    elif command == "OUTP:STAT OFF":
                        self.rf_on = False
                elif self.address == "PS" and command.startswith(":OUTPut "):
                    channel, state = command.removeprefix(":OUTPut ").split(",", 1)
                    self.outputs[channel] = state == "ON"
                elif self.address == "PS" and command.startswith(":SOURce") and (
                    ":VOLTage " in command or ":CURRent " in command
                ):
                    prefix, value = command.split(" ", 1)
                    target = self.voltage_settings if ":VOLTage " in command else self.current_settings
                    target[prefix.removeprefix(":SOURce").split(":", 1)[0]] = float(value)

            def query(self, command):
                self.commands.append(("query", command))
                if self.address == "SA":
                    if command == "*IDN?":
                        return self.identity
                    if command == "INIT:CONT?":
                        return "1" if self.continuous else "0"
                    if command == "CALC:MARK1:Y?":
                        if not self.continuous and self.primary_visa_fault is not None:
                            raise self.primary_visa_fault
                        return "-30.0"
                    bandwidth = self.bandwidth.query(command)
                    if bandwidth is not None:
                        return bandwidth
                    return {
                        "*OPC?": "1",
                        "CALC:MARK1:TRAC?": "1",
                        "TRAC1:TYPE?": "WRIT",
                        "TRAC1:UPD?": "1",
                        "SWE:POIN?": "1001",
                        "SYST:ERR?": '+0,"No Error"',
                        "CALC:MARK1:X?": repr(self.center_hz),
                    }.get(command, "-30.0")
                if self.address == "SG":
                    if command == "*IDN?":
                        return "TEST,SG,1,1"
                    if command == "OUTP:STAT?":
                        return "ON" if self.rf_on else "OFF"
                    return "OK"
                if self.address == "PS":
                    if command == "*IDN?":
                        return "RIGOL TECHNOLOGIES,DP832A,TEST,1.0"
                    if command.startswith("OUTP?"):
                        channel = command.split(" ", 1)[1]
                        return "ON" if self.outputs.get(channel, False) else "OFF"
                    if command.startswith(":SOURce") and command.endswith("?"):
                        channel = command.removeprefix(":SOURce").split(":", 1)[0]
                        target = self.voltage_settings if ":VOLTage?" in command else self.current_settings
                        return str(target.get(channel, 0.0))
                    if command.startswith((":OUTP:OVP:QUES? ", ":OUTP:OCP:QUES? ")):
                        return "NO"
                    if command.startswith((":OUTP:OVP? ", ":OUTP:OCP? ")):
                        return "OFF"
                    if command == ":MEASure:VOLTage? CH2":
                        return "28.0"
                    if command == ":MEASure:CURRent? CH2":
                        return "1.0"
                    if command == ":MEASure:VOLTage? CH1":
                        return "2.8"
                    if command == ":MEASure:CURRent? CH1":
                        return "0.1"
                    return "0"
                return "OK"

            def close(self):
                self.closed = True

        class _Manager:
            def __init__(self):
                self.opened_addresses = []
                self.resources = []
                self.closed = False
                self.sa_opens = 0
                self.on_sa_reopen = None

            def open_resource(self, address, *, open_timeout=None):
                self.opened_addresses.append(address)
                if address == "SA":
                    self.sa_opens += 1
                    if self.sa_opens > 1 and self.on_sa_reopen is not None:
                        self.on_sa_reopen()
                resource = _Resource(
                    address, identity=SPECTRUM_IDENTITY if address == "SA" else None
                )
                self.resources.append(resource)
                return resource

            def close(self):
                self.closed = True

        def _unused_scanner():
            raise AssertionError("恢复不应进入地址扫描")

        hardware_config = {
            "instruments": {
                "signal_generator": {"address": "SG", "enabled": True},
                "spectrum_analyzer": {"address": "SA", "enabled": True},
                "power_supplies": {
                    "PS1": {
                        "address": "PS",
                        "enabled": True,
                        "full_code": "TEST",
                        "channels": {
                            "CH1": {
                                "role": "gate",
                                "voltage": {"value": 2.8, "protection": 0.0, "protection_enabled": False},
                                "current": {"value": 0.1, "protection": 0.0, "protection_enabled": False},
                            },
                            "CH2": {
                                "role": "drain",
                                "voltage": {"value": 28.0, "protection": 0.0, "protection_enabled": False},
                                "current": {"value": 2.0, "protection": 0.0, "protection_enabled": False},
                            },
                        },
                    }
                },
            },
            "power_supply_assignment": {
                "dut_amplifier": {
                    "power_plan": {
                        "power_sequence": [
                            {"supply_id": "PS1", "channel": "CH1"},
                            {"supply_id": "PS1", "channel": "CH2"},
                        ],
                        "inter_channel_delay_s": 0.0,
                    }
                },
                "driver_amplifier": {
                    "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0}
                },
            },
        }
        recorder_error = RuntimeError("recorder failed after successful bandwidth write")
        state = {"fail": True, "armed": False, "failures": 0, "calls": [], "armed_calls": []}

        def recorder(operation, command, *rest):
            call = (operation, command, *rest)
            state["calls"].append(call)
            if state["armed"]:
                state["armed_calls"].append(call)
            if (
                state["fail"]
                and state["armed"]
                and operation == "write"
                and command.startswith("BAND:")
            ):
                state["fail"] = False
                state["failures"] += 1
                raise recorder_error

        manager = _Manager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                hardware_config,
                mode="hardware",
                recovery_scanner_factory=_unused_scanner,
                recorder=recorder,
            )
        self.addCleanup(port.close_all, close_rf=True)
        manager.on_sa_reopen = lambda: state.__setitem__("armed", True)
        signal, spectrum = manager.resources[0], manager.resources[1]
        spectrum.primary_visa_fault = errors.VisaIOError(constants.StatusCode.error_timeout)

        layout = self._create_run()
        self._complete_cable_loss()
        use_case = AmplifierMeasurementUseCase(
            self._request(instrument=port), sleep_fn=lambda _: None
        )

        with self.assertRaises(RuntimeError) as raised:
            use_case.measure_all_frequencies()

        self.assertIs(raised.exception, recorder_error)
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS", "SA"])
        self.assertEqual(manager.sa_opens, 2)
        self.assertEqual(state["failures"], 1)
        candidate = manager.resources[-1]
        self.assertTrue(candidate.closed)
        self.assertIs(port.session.spectrum_analyzer.transport.resource, spectrum)
        self.assertEqual(
            candidate.commands.count(("write", "BAND:RES:AUTO OFF")), 1
        )
        self.assertEqual(
            len([
                call for call in state["armed_calls"]
                if call[:2] == ("write", "BAND:RES:AUTO OFF")
            ]),
            1,
        )
        self.assertFalse(signal.rf_on)
        self.assertEqual(spectrum.commands.count(("write", "INIT:CONT OFF")), 1)
        self.assertEqual(spectrum.commands.count(("query", "CALC:MARK1:Y?")), 1)
        self.assertEqual(spectrum.commands.count(("write", "INIT:IMM")), 1)
        stage = self.repository.load_manifest(RUN_ID).stage(STAGE_AMPLIFIER)
        self.assertEqual(stage.status, StageStatus.FAILED)
        self.assertIn("recorder failed after successful bandwidth write", stage.error)
        self.assertFalse((layout.run_directory / AMPLIFIER_RESULT_PATH).exists())

    def test_real_entry_persists_primary_visa_fault_and_secondary_sweep_restore_failure(self):
        class _HardwareResource:
            def __init__(self, address, *, identity=None):
                self.address = address
                self.timeout = None
                self.closed = False
                self.commands = []
                self.identity = identity
                self.bandwidth = BandwidthState()
                self.continuous = True
                self.rf_on = False
                self.center_hz = 1.9e9
                self.primary_visa_fault = None
                self.restore_failure = None
                self.outputs = {}
                self.voltage_settings = {}
                self.current_settings = {}

            def write(self, command):
                self.commands.append(("write", command))
                if self.address == "SA":
                    if command == "INIT:CONT OFF":
                        self.continuous = False
                    elif command == "INIT:CONT ON":
                        if self.restore_failure is not None:
                            raise self.restore_failure
                        self.continuous = True
                    elif command.startswith("FREQ:CENT "):
                        self.center_hz = float(command.split(" ", 1)[1])
                    self.bandwidth.write(command)
                elif self.address == "SG":
                    if command == "OUTP:STAT ON":
                        self.rf_on = True
                    elif command == "OUTP:STAT OFF":
                        self.rf_on = False
                elif self.address == "PS" and command.startswith(":OUTPut "):
                    channel, state = command.removeprefix(":OUTPut ").split(",", 1)
                    self.outputs[channel] = state == "ON"
                elif self.address == "PS" and command.startswith(":SOURce") and (
                    ":VOLTage " in command or ":CURRent " in command
                ):
                    prefix, value = command.split(" ", 1)
                    target = self.voltage_settings if ":VOLTage " in command else self.current_settings
                    target[prefix.removeprefix(":SOURce").split(":", 1)[0]] = float(value)

            def query(self, command):
                self.commands.append(("query", command))
                if self.address == "SA":
                    if command == "*IDN?":
                        return self.identity
                    if command == "INIT:CONT?":
                        return "1" if self.continuous else "0"
                    if command == "CALC:MARK1:Y?":
                        if not self.continuous and self.primary_visa_fault is not None:
                            raise self.primary_visa_fault
                        return "-30.0"
                    bandwidth = self.bandwidth.query(command)
                    if bandwidth is not None:
                        return bandwidth
                    return {
                        "*OPC?": "1",
                        "CALC:MARK1:TRAC?": "1",
                        "TRAC1:TYPE?": "WRIT",
                        "TRAC1:UPD?": "1",
                        "SWE:POIN?": "1001",
                        "SYST:ERR?": '+0,"No Error"',
                        "CALC:MARK1:X?": repr(self.center_hz),
                    }.get(command, "-30.0")
                if self.address == "SG":
                    if command == "*IDN?":
                        return "TEST,SG,1,1"
                    if command == "OUTP:STAT?":
                        return "ON" if self.rf_on else "OFF"
                    return "OK"
                if self.address == "PS":
                    if command == "*IDN?":
                        return "RIGOL TECHNOLOGIES,DP832A,TEST,1.0"
                    if command.startswith("OUTP?"):
                        channel = command.split(" ", 1)[1]
                        return "ON" if self.outputs.get(channel, False) else "OFF"
                    if command.startswith(":SOURce") and command.endswith("?"):
                        channel = command.removeprefix(":SOURce").split(":", 1)[0]
                        target = self.voltage_settings if ":VOLTage?" in command else self.current_settings
                        return str(target.get(channel, 0.0))
                    if command.startswith((":OUTP:OVP:QUES? ", ":OUTP:OCP:QUES? ")):
                        return "NO"
                    if command.startswith((":OUTP:OVP? ", ":OUTP:OCP? ")):
                        return "OFF"
                    if command == ":MEASure:VOLTage? CH2":
                        return "28.0"
                    if command == ":MEASure:CURRent? CH2":
                        return "1.0"
                    if command == ":MEASure:VOLTage? CH1":
                        return "2.8"
                    if command == ":MEASure:CURRent? CH1":
                        return "0.1"
                    return "0"
                return "OK"

            def close(self):
                self.closed = True

        class _RecoveryCandidate:
            def __init__(self, identity):
                self.timeout = None
                self.closed = False
                self.commands = []
                self.identity = identity

            def query(self, command):
                self.commands.append(("query", command))
                if command == "*IDN?":
                    return self.identity
                raise AssertionError(f"身份不匹配前不得执行查询: {command}")

            def write(self, command):
                self.commands.append(("write", command))
                raise AssertionError(f"身份不匹配前不得执行写入: {command}")

            def close(self):
                self.closed = True

        class _Manager:
            def __init__(self):
                self.opened_addresses = []
                self.resources = {}
                self.candidate = None
                self.recovery_opens = 0
                self.closed = False

            def open_resource(self, address, *, open_timeout=None):
                self.opened_addresses.append(address)
                if address == "SA" and "SA" in self.resources:
                    self.recovery_opens += 1
                    self.candidate = _RecoveryCandidate(
                        SPECTRUM_IDENTITY.replace(",TEST,", ",OTHER,")
                    )
                    return self.candidate
                resource = _HardwareResource(
                    address, identity=SPECTRUM_IDENTITY if address == "SA" else None
                )
                self.resources[address] = resource
                return resource

            def close(self):
                self.closed = True

        def _unused_scanner():
            raise AssertionError("身份确定性失败不应进入地址扫描")

        hardware_config = {
            "instruments": {
                "signal_generator": {"address": "SG", "enabled": True},
                "spectrum_analyzer": {"address": "SA", "enabled": True},
                "power_supplies": {
                    "PS1": {
                        "address": "PS",
                        "enabled": True,
                        "full_code": "TEST",
                        "channels": {
                            "CH1": {
                                "role": "gate",
                                "voltage": {"value": 2.8, "protection": 0.0, "protection_enabled": False},
                                "current": {"value": 0.1, "protection": 0.0, "protection_enabled": False},
                            },
                            "CH2": {
                                "role": "drain",
                                "voltage": {"value": 28.0, "protection": 0.0, "protection_enabled": False},
                                "current": {"value": 2.0, "protection": 0.0, "protection_enabled": False},
                            },
                        },
                    }
                },
            },
            "power_supply_assignment": {
                "dut_amplifier": {
                    "power_plan": {
                        "power_sequence": [
                            {"supply_id": "PS1", "channel": "CH1"},
                            {"supply_id": "PS1", "channel": "CH2"},
                        ],
                        "inter_channel_delay_s": 0.0,
                    }
                },
                "driver_amplifier": {
                    "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0}
                },
            },
        }
        manager = _Manager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                hardware_config, mode="hardware", recovery_scanner_factory=_unused_scanner,
            )
        self.addCleanup(port.close_all, close_rf=True)
        spectrum = manager.resources["SA"]
        signal = manager.resources["SG"]
        spectrum.primary_visa_fault = errors.VisaIOError(constants.StatusCode.error_timeout)
        spectrum.restore_failure = RuntimeError("模拟扫描模式恢复失败")

        layout = self._create_run()
        self._complete_cable_loss()
        use_case = AmplifierMeasurementUseCase(
            self._request(instrument=port), sleep_fn=lambda _: None
        )

        with self.assertRaises(MeasurementError) as raised:
            use_case.measure_all_frequencies()

        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS", "SA"])
        self.assertEqual(manager.recovery_opens, 1)
        self.assertTrue(manager.candidate.closed)
        self.assertEqual(manager.candidate.commands, [("query", "*IDN?")])
        self.assertIn(("query", "OUTP:STAT?"), signal.commands)
        self.assertEqual(spectrum.commands.count(("write", "INIT:CONT OFF")), 1)
        self.assertEqual(spectrum.commands.count(("write", "INIT:CONT ON")), 1)
        self.assertEqual(spectrum.commands.count(("query", "CALC:MARK1:Y?")), 1)
        self.assertEqual(spectrum.commands.count(("write", "INIT:IMM")), 1)

        manifest = self.repository.load_manifest(RUN_ID)
        stage = manifest.stage(STAGE_AMPLIFIER)
        self.assertEqual(stage.status, StageStatus.FAILED)
        self.assertIn("CALC:MARK1:Y?", stage.error)
        self.assertIn("扫描模式恢复失败", stage.error)
        self.assertIn("模拟扫描模式恢复失败", stage.error)
        self.assertIn("不同设备身份", stage.error)
        self.assertIn("CALC:MARK1:Y?", str(raised.exception))
        self.assertIn("扫描模式恢复失败", str(raised.exception))
        self.assertIn("模拟扫描模式恢复失败", str(raised.exception))
        self.assertFalse((layout.run_directory / AMPLIFIER_RESULT_PATH).exists())

    def test_run_completion_failure_is_surfaced_not_swallowed(self):
        layout = self._create_run()
        self._complete_cable_loss()
        request = replace(
            self._request(),
            stage_recorder=RunStageRecorder(
                _FailingRunCompleteRepository(self.repository),
                RUN_ID,
                stage_results=self.stage_repository,
            ),
        )
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        # 阶段文件已提交：必须报告“结果已保存、运行级更新失败”，而不是当成没有结果。
        with self.assertRaisesRegex(StageResultNotRecorded, "run complete failed"):
            use_case.measure_all_frequencies()

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)
        # 阶段已完成但运行级更新失败：状态不一致必须可见，而不是伪装成完整成功。
        self.assertEqual(manifest.status, RunStatus.RUNNING)
        pointer = json.loads(
            (layout.run_directory / AMPLIFIER_RESULT_PATH).read_text(encoding="utf-8")
        )
        self.assertTrue(Path(pointer["path"]).is_file())

    def test_cancelled_token_marks_stage_cancelled_without_result_files(self):
        layout = self._create_run()
        self._complete_cable_loss()
        token = CancellationToken()
        token.request_stop(reason="test")
        use_case = AmplifierMeasurementUseCase(
            self._request(token=token), sleep_fn=lambda _: None
        )

        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.CANCELLED)
        self.assertEqual(manifest.status, RunStatus.CANCELLED)
        self.assertFalse((layout.run_directory / AMPLIFIER_RESULT_PATH).exists())

    # -- 兼容副本与提交失败 ------------------------------------------------


    def test_commit_failure_rolls_back_results_and_keeps_stage_unfinished(self):
        layout = self._create_run()
        self._complete_cable_loss()
        recorder = RunStageRecorder(_FailingCommitRepository(self.repository), RUN_ID)
        recorder.start(STAGE_AMPLIFIER, now=CREATED_AT)

        with self.assertRaisesRegex(OSError, "manifest commit failed"):
            recorder.complete(
                STAGE_AMPLIFIER,
                {"run_id": RUN_ID, "results": {}},
                result_path=AMPLIFIER_RESULT_PATH,
                extra_files={"results/amplifier_measurement_1.0.json": {"frequency": 1.0}},
                now=CREATED_AT,
            )

        self.assertFalse((layout.run_directory / AMPLIFIER_RESULT_PATH).exists())
        self.assertFalse(
            (layout.run_directory / "results" / "amplifier_measurement_1.0.json").exists()
        )
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.RUNNING)
        self.assertEqual(manifest.outputs, ())

    # -- 组合入口端到端 ----------------------------------------------------

    def test_composition_entry_runs_cable_loss_then_amplifier(self):
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
        prepared = prepare_configuration(
            str(config_path),
            run_id=RUN_ID,
            run_repository=self.repository,
        )

        cable_case = create_cable_loss_measurement(
            prepared_run=prepared,
            measurement_port=_Instrument(),
            result_repository=self.result_repository,
            paths=self.paths,
            sleep_fn=lambda _: None,
        )
        cable_case.measure_all_frequencies()
        cable_case.continue_to_step2()

        pointer = json.loads(
            (Path(prepared.run_directory) / CABLE_LOSS_INPUT_PATH).read_text(
                encoding="utf-8"
            )
        )
        amplifier_case = create_amplifier_measurement(
            prepared_run=prepared,
            measurement_port=_Instrument(),
            result_repository=self.result_repository,
            paths=self.paths,
            cable_loss_path=Path(pointer["path"]),
            sleep_fn=lambda _: None,
        )
        amplifier_case.measure_all_frequencies()

        run_directory = prepared.run_directory
        self.assertTrue((run_directory / CABLE_LOSS_INPUT_PATH).is_file())
        self.assertTrue((run_directory / AMPLIFIER_RESULT_PATH).is_file())

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.status, RunStatus.COMPLETED)
        self.assertEqual(manifest.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
        self.assertEqual(manifest.stage(STAGE_DRIVER_MAPPING).status, StageStatus.SKIPPED)
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)


    def test_composition_rejects_invalid_calibration_before_connecting(self):
        layout = self._create_run()
        result = CableLossMeasurementResult(
            run_id=RUN_ID,
            measurement_id=generate_measurement_id(),
            points=(
                CableLossRow(frequency_ghz="1.0", cable_losses=CABLE_LOSSES["1.0"]),
            ),
        )
        reference = self.stage_repository.save(
            MeasurementStage.CABLE_LOSS, result
        )
        prepared = self._contract_prepared(
            layout,
            configuration=SimpleNamespace(
                test_plan=SimpleNamespace(driver_enabled=False, frequencies=[1.0])
            ),
        )
        # 文件本身是合法阶段结果，但读取出的线损结构无法支撑计算。
        reader = MappingInputReader(
            cable_loss={"cable_losses": {"1.0": {"cable2": 0.0}}}
        )

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaises(AmplifierCalibrationError):
                create_amplifier_measurement(
                    prepared_run=prepared,
                    paths=self.paths,
                    cable_loss_path=reference.path,
                    input_reader=reader,
                )

        connect.assert_not_called()

    def test_composition_ignores_global_config_modified_after_run_creation(self):
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
        prepared = prepare_configuration(
            str(config_path),
            run_id=RUN_ID,
            run_repository=self.repository,
        )
        cable_case = create_cable_loss_measurement(
            prepared_run=prepared,
            measurement_port=_Instrument(),
            result_repository=self.result_repository,
            paths=self.paths,
            sleep_fn=lambda _: None,
        )
        cable_case.measure_all_frequencies()
        cable_case.continue_to_step2()

        # 修改全局兼容配置：运行契约必须完全忽略它，改用自己的冻结硬件配置。
        modified = _fully_valid_gui_config()
        modified["test_frequencies"] = [2.0]
        config_path.write_text(json.dumps(modified), encoding="utf-8")

        pointer = json.loads(
            (Path(prepared.run_directory) / CABLE_LOSS_INPUT_PATH).read_text(
                encoding="utf-8"
            )
        )
        with patch("app.gui_runtime.connect_instruments", return_value=_Instrument()) as connect, patch(
            "app.gui_runtime.AmplifierMeasurementUseCase", return_value=object()
        ):
            create_amplifier_measurement(
                prepared_run=prepared,
                paths=self.paths,
                cable_loss_path=Path(pointer["path"]),
            )

        connect.assert_called_once()
        # 连接绑定的是本次运行对象本身；全局配置的修改不会改变它解析出的硬件快照。
        self.assertIs(connect.call_args.args[0], prepared)
        self.assertEqual(
            Path(prepared.hardware_connection_path()),
            Path(prepared.hardware_config_path),
        )

    def test_composition_requires_mapping_before_hardware_when_driver_enabled(self):
        layout = self._create_run()
        cable_reference = self._save_stage_cable_loss()
        prepared = self._contract_prepared(
            layout,
            configuration=SimpleNamespace(
                test_plan=SimpleNamespace(driver_enabled=True)
            ),
        )

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaisesRegex(StageInputUnavailable, "驱动映射"):
                create_amplifier_measurement(
                    prepared_run=prepared,
                    paths=self.paths,
                    cable_loss_path=cable_reference.path,
                )

        connect.assert_not_called()

    def test_composition_hands_preflighted_calibration_inputs_to_the_use_case(self):
        """入口预检与正式测量消费同一份线损/驱动映射对象。"""

        config_path = self.base / "config.json"
        config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)), encoding="utf-8"
        )
        prepared = prepare_configuration(
            str(config_path),
            run_id=RUN_ID,
            run_repository=self.repository,
        )
        cable_reference = self._save_stage_cable_loss()
        mapping_reference = self._save_stage_driver_mapping()

        with patch("app.gui_runtime.connect_instruments", return_value=_Instrument()):
            use_case = create_amplifier_measurement(
                prepared_run=prepared,
                result_repository=self.result_repository,
                paths=self.paths,
                cable_loss_path=cable_reference.path,
                driver_mapping_path=mapping_reference.path,
                sleep_fn=lambda _: None,
            )

        calibration_inputs = use_case.request.calibration_inputs
        self.assertIsNotNone(calibration_inputs)
        self.assertIs(use_case.driver_mapping, calibration_inputs.driver_mapping)
        self.assertIs(use_case.loss_data, calibration_inputs.loss_data)
        self.assertEqual(_raw_mapping_view(use_case.driver_mapping), POWER_MAPPING)

    def test_composition_rejects_inconsistent_driver_target_grid_before_connecting(self):
        """目标表与配置网格不一致时，组合入口在连接仪器前失败。"""

        config_path = self.base / "config.json"
        config_path.write_text(
            json.dumps(_fully_valid_gui_config(driver_enabled=True)), encoding="utf-8"
        )
        prepared = prepare_configuration(
            str(config_path),
            run_id=RUN_ID,
            run_repository=self.repository,
        )
        cable_reference = self._save_stage_cable_loss()
        # 目标 -10 dBm 与配置的 -20 dBm 单点扫描不一致：旧目标表不得进入硬件。
        mapping_reference = self._save_stage_driver_mapping(
            mapping={"1.0": {"-20.0": -10.0}}
        )

        with patch("app.gui_runtime.connect_instruments") as connect:
            with self.assertRaises(AmplifierInputError):
                create_amplifier_measurement(
                    prepared_run=prepared,
                    result_repository=self.result_repository,
                    paths=self.paths,
                    cable_loss_path=cable_reference.path,
                    driver_mapping_path=mapping_reference.path,
                )

        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
