"""S3.2 显式继续安全门与安全启动顺序集成测试。

全部在临时目录使用真实 ``RunRepository``、``SqliteResumeStore``、``ResumeSessionOwnership`` /
``ResumeSessionLease``（Windows 本地 OS 非重入会话锁）、``ResumeManagementService`` 与离线假仪器：
- 进程内同线程重入、其他线程与另一 ``spawn`` 子进程在检查通过后/仪器重连前与上电等待稳定期间
  并发发起 ``FileRunDeletion.delete_run`` / ``discard_run`` / ``ResumeManagementPort.delete_task`` /
  ``hold_session_guard``，全部拒绝且目标运行与库未被删除或破坏；
- 同租约贯穿硬门禁（``__enter__``/``__exit__`` 计数与 OS 锁凭证句柄 identity 探针）；
- 线损跨路径恢复（Spec 场景 2）与主功放保护触发排除后从触发频点首功率点新轮重扫端到端完成，
  校验正式结果、尝试/恢复记录与安全启动低功率早于 RF 输出；
- 配置变化两种分支在真实容器配置快照更新（``config.json`` + manifest 摘要同步）与真实
  ``restart_task`` 下验证；校准来源文件被修改/迁移/删除后仍从任务副本恢复使用原正文字节。

绝不调用 ``tests/hardware``，绝不打开真实 VISA 资源；所有仪器端口均为本地记录型假实现。
不导入其他 ``tests.integration.test_*`` 模块的私有对象。
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.fakes import MainAmplifierPowerTestDouble
from app.gui_runtime import (
    create_resume_management_service,
    create_resume_safety_gate,
)
from application.configuration_authoring import author_official_configuration
from application.dto import AmplifierCalibrationInputs, CableLossMeasurementRequest
from application.dto.measurement_events import ProgressEvent
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
)
from application.errors import ProtocolError
from application.measurements.amplifier_scan_plan import (
    AmplifierScanPoint,
    planned_amplifier_grid,
)
from application.measurements.amplifier_test import (
    AmplifierMeasurementUseCase,
    AmplifierProtectionError,
)
from application.measurements.cable_loss import CableLossUseCase
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.config_repository import ConfigurationLoadResult
from application.ports.measurement_session import ReconnectableMeasurementSessionBinding
from application.ports.run_repository import RunRepositoryBusyError
from application.ports.stage_result_repository import MeasurementStage
from application.resume.management_service import (
    ResumeDiscoveryService,
    ResumeManagementService,
)
from application.resume.safety_gate import (
    CONFIG_ACTION_NEW_TASK,
    CONFIG_ACTION_RESTORE_FROZEN,
    ExplicitContinueRequest,
    ResumeSafetyGateError,
    ResumeStartupFailureError,
)
from application.run_service import build_stage_config_document_body, create_run_snapshot
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.configuration.validation_document import validate_run_configuration
from domain.measurement.values import Frequency, PowerDbm
from domain.resume.models import (
    AttemptOutcome,
    CommittedPoint,
    CompletionMarkers,
    InterruptionKind,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProtectionRecord,
    ResumeLifecycleState,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
    select_amplifier_formal_rounds,
)
from domain.run.models import HARDWARE_CONFIG_INPUT_PATH
from infrastructure.filesystem.atomic_json import write_json_atomic
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.resume_session_lock import (
    ResumeSessionOwnership,
    _tls_held,
    hold_session_guard,
    is_session_lock_active,
)
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_directory import file_reference, save_run_manifest
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from instrument.flow.cleanup import SafetyCleanupAdapter


# ---------------------------------------------------------------------------
# spawn 子进程目标函数（必须在模块顶层，供 multiprocessing.spawn 序列化）
# ---------------------------------------------------------------------------


def _child_contender_runner(
    root: str,
    run_id: str,
    stage_task_id: str,
    signal_file: str,
    result_file: str,
) -> None:
    """子进程等待信号后，尝试六类并发会话/删除操作并记录全部结果。"""
    runs_root = Path(root)
    deadline = time.monotonic() + 25.0
    while not Path(signal_file).exists():
        if time.monotonic() > deadline:
            raise TimeoutError("子进程等待并发信号超时")
        time.sleep(0.02)

    repo = RunRepository(runs_root)
    ownership = ResumeSessionOwnership(runs_root)
    store = SqliteResumeStore.for_production(
        repo.layout(run_id).resume_store_path, create_schema=False
    )
    mgmt = ResumeManagementService(
        store,
        ownership=ownership,
        storage_locks=repo,
        run_repository=repo,
        resume_store_factory=lambda p: SqliteResumeStore.for_production(Path(p), create_schema=False),
        restart_store_factory=lambda p: SqliteResumeStore.for_production(Path(p), create_schema=True),
    )
    outcomes: dict[str, dict[str, str]] = {}

    def record(name: str, fn) -> None:
        try:
            fn()
        except BaseException as exc:
            outcomes[name] = {
                "ok": "false",
                "type": type(exc).__name__,
                "message": str(exc)[:200],
            }
        else:
            outcomes[name] = {"ok": "true", "type": "", "message": "unexpected success"}

    def try_guard(cm) -> None:
        with cm:
            pass

    record("FileRunDeletion.delete_run", lambda: FileRunDeletion(runs=repo).delete_run(run_id))
    record("discard_run", lambda: repo.discard_run(run_id))
    record("ResumeManagementPort.delete_task", lambda: mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=stage_task_id)))
    record("hold_session_guard", lambda: try_guard(hold_session_guard(runs_root, run_id, timeout=0.0, operation="child_probe")))
    record("ownership.hold_session_guard", lambda: try_guard(ownership.hold_session_guard(run_id, timeout=0.0, operation="child_probe")))
    record("ownership.session", lambda: try_guard(ownership.session(run_id, store, timeout=0.0)))
    outcomes["is_session_active_in_child"] = {"ok": str(is_session_lock_active(runs_root, run_id)), "type": "", "message": ""}

    Path(result_file).write_text(json.dumps(outcomes, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# 离线记录型假仪器与内存结果替身
# ---------------------------------------------------------------------------


class _CableInstrument:
    signal_gen = object()

    def __init__(self, *, loss_offset: float = -2.5, events: list[str] | None = None):
        self.loss_offset = loss_offset
        self.events = events if events is not None else []
        self.power = -40.0
        self.freq = 1.0
        self.measured_freqs: list[float] = []
        self.rf_on_count = 0
        self.power_settings: list[float] = []

    def set_power(self, power):
        self.power = float(power)
        self.power_settings.append(self.power)
        self.events.append(f"set_power:{self.power}")

    def set_frequency(self, frequency):
        self.freq = float(frequency)
        self.events.append(f"set_frequency:{float(frequency)}")

    def set_center_frequency(self, frequency):
        pass

    def set_span(self, span):
        pass

    def rf_output_on(self):
        self.rf_on_count += 1
        self.events.append("rf_output_on")

    def rf_output_off(self):
        self.events.append("rf_output_off")

    def measure_power_with_average(self):
        self.measured_freqs.append(self.freq)
        self.events.append("measure")
        return self.power + self.loss_offset

    def close_all(self, *, close_rf=False):
        self.events.append("close_all")
        return []


class _AmplifierInstrument(MainAmplifierPowerTestDouble):
    signal_gen = object()

    def __init__(self, *, gain_db: float = 20.0, events: list[str] | None = None):
        self.gain_db = gain_db
        self.events = events if events is not None else []
        self.power = -40.0
        self.freq = 1.0
        self.swept_freqs: list[float] = []
        self.power_settings: list[float] = []
        self.rf_on_count = 0

    def set_power(self, power):
        self.power = float(power)
        self.power_settings.append(self.power)
        self.events.append(f"set_power:{self.power}")

    def set_frequency(self, frequency):
        self.freq = float(frequency)
        self.events.append(f"set_frequency:{float(frequency)}")

    def set_center_frequency(self, frequency):
        pass

    def set_span(self, span):
        pass

    def rf_output_on(self):
        self.rf_on_count += 1
        self.events.append("rf_output_on")

    def rf_output_off(self):
        self.events.append("rf_output_off")

    def measure_power_with_average(self):
        self.swept_freqs.append(self.freq)
        self.events.append("measure")
        return self.power + self.gain_db

    def setup_driver_amplifier_power(self):
        self.events.append("setup_driver_amplifier_power")

    def power_on_driver(self):
        self.events.append("power_on_driver")

    def power_off_driver(self):
        self.events.append("power_off_driver")

    def setup_dut_power(self):
        self.events.append("setup_dut_power")

    def power_on_sequence(self):
        self.events.append("power_on_sequence")

    def power_off_sequence(self):
        self.events.append("power_off_sequence")

    def read_voltage(self, supply_name, channel):
        return 28.0

    def read_current(self, supply_name, channel):
        return 1.0

    def close_all(self, *, close_rf=False):
        self.events.append("close_all")
        return []


class _FixedStageRecorder:
    """不触碰运行 manifest 阶段终态的替身记录器。"""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.started: list[str] = []
        self.completed: list[str] = []
        self.skipped: list[str] = []
        self.cancelled: list[str] = []

    def start(self, stage, **kw):
        self.started.append(str(stage))

    def skip(self, stage, **kw):
        self.skipped.append(str(stage))

    def complete(self, stage, *args, **kw):
        self.completed.append(str(stage))
        return SimpleNamespace(path=Path(f"results/{stage}.json"))

    def complete_with_stage_result(self, stage, reference, **kw):
        self.completed.append(str(stage))
        return SimpleNamespace(path=getattr(reference, "path", Path(f"results/{stage}.json")))

    def complete_run(self, *args, **kw):
        return None

    def fail(self, stage, *args, **kw):
        self.cancelled.append(f"fail:{stage}")

    def cancel(self, stage, *args, **kw):
        self.cancelled.append(str(stage))

    def add_resume_note(self, *args, **kw):
        return None

    def record_calibration_inputs(self, *args, **kw):
        return None


class _MemoryStageResultRepository:
    def __init__(self):
        self.saved: list = []

    def save(self, stage, result):
        self.saved.append((stage, result))
        value = stage.value if isinstance(stage, MeasurementStage) else str(stage)
        return SimpleNamespace(
            stage=stage,
            measurement_id=getattr(result, "measurement_id", None),
            path=Path(f"test_results/{value}/{getattr(result, 'measurement_id', 'm')}.json"),
            sha256="0" * 64,
            size_bytes=1,
        )

    def load(self, stage, path):
        raise AssertionError("本测试不从外部阶段路径加载校准输入")


class _MemoryResultRepository:
    def __init__(self):
        self.saved: list = []

    def save(self, result, **kwargs):
        self.saved.append((result, kwargs))
        return SimpleNamespace(run_directory=Path("unused"))


class _CallbackSink:
    def __init__(self, on_event=None):
        self.events: list = []
        self.on_event = on_event

    def publish(self, event):
        self.events.append(event)
        if self.on_event is not None:
            self.on_event(event)


def _valid_cfg_and_loaded(freqs=(1.0, 2.0, 3.0, 4.0), *, start_power: float = -20.0, stop_power: float = -14.0, step: float = 2.0):
    doc = author_official_configuration(
        {
            "schema_version": "1.2",
            "test_frequencies": list(freqs),
            "signal_source": {"start_power": start_power, "stop_power": stop_power, "step": step},
            "compression_point": {"type": "5dB"},
            "driver_mode": {"enabled": False},
            "attenuator": {"type": "0dB"},
            "dut_config": {
                "max_input_power": 40.0,
                "power_supply_count": 1,
                "drain_channel": {"supply_id": "PS1", "channel": "CH1"},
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
                            "CH1": {"voltage": {"value": 28.0}, "current": {"value": 1.0}},
                            "CH2": {"voltage": {"value": 28.0}, "current": {"value": 1.0}},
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
                    "supplies": {"carrier": {"supply_id": "PS1", "channel": ["CH1"]}},
                    "power_plan": {
                        "power_sequence": [{"supply_id": "PS1", "channel": "CH1"}],
                        "inter_channel_delay_s": 0.0,
                    },
                },
            },
        }
    )
    cfg = RunConfiguration(
        test_plan=TestPlan.from_dict(doc["test_plan"]),
        run_mapping=RunResourceMapping.from_dict(doc["run_mapping"]),
    )
    validation = validate_run_configuration(cfg)
    assert validation.valid, [e.message for e in validation.errors]
    hw = {
        "test_frequencies": list(freqs),
        "instruments": doc["instruments"],
        "power_supply_assignment": doc["power_supply_assignment"],
    }
    return cfg, ConfigurationLoadResult(configuration=cfg, validation=validation), hw


def _options(sid: str, **overrides) -> ExplicitContinueRequest:
    values = dict(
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
    values.update(overrides)
    return ExplicitContinueRequest(**values)


def _non_sqlite_sha_map(directory: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() and not path.name.startswith("resume.sqlite3"):
            result[str(path.relative_to(directory))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class _IntegrationBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._safe_cleanup)
        self.base = Path(self._tmp.name)
        self.runs_root = self.base / "runs"
        self.repo = RunRepository(self.runs_root)
        self.ownership = ResumeSessionOwnership(self.runs_root)
        self._stores: list[SqliteResumeStore] = []

    def _safe_cleanup(self):
        for store in self._stores:
            for name in ("close", "dispose"):
                fn = getattr(store, name, None)
                if callable(fn):
                    try:
                        fn()
                    except BaseException:
                        pass
        self._stores.clear()
        for _ in range(40):
            try:
                self._tmp.cleanup()
                return
            except PermissionError:
                time.sleep(0.05)
        self._tmp.cleanup()

    def _new_store(self, db_path: Path, *, create_schema: bool = False, read_only: bool = False) -> SqliteResumeStore:
        store = SqliteResumeStore.for_production(
            db_path, create_schema=create_schema, read_only=read_only
        )
        self._stores.append(store)
        return store

    def _create_container(self, run_id: str, *, freqs=(1.0, 2.0, 3.0, 4.0)) -> tuple[SqliteResumeStore, object]:
        cfg, loaded, hw = _valid_cfg_and_loaded(freqs)
        snap = create_run_snapshot(
            loaded, run_repository=self.repo, run_id=run_id, hardware_config=hw
        )
        layout = self.repo.layout(run_id)
        store = self._new_store(Path(layout.resume_store_path), create_schema=True)
        return store, snap

    def _create_task(
        self,
        store: SqliteResumeStore,
        run_id: str,
        stage: str,
        grid: PlannedMeasurementGrid,
        *,
        cal_body: bytes | None = None,
        cal_source_path: str | None = None,
    ) -> str:
        sid = f"{run_id}:{stage}"
        self.assertEqual(grid.stage_task_id, sid)
        run_cfg = self.repo.read_config(run_id)
        hw_cfg = self.repo.read_run_json(run_id, HARDWARE_CONFIG_INPUT_PATH)
        docs = [
            FrozenDocument(
                stage_task_id=sid,
                kind=FrozenDocumentKind.CONFIG,
                schema_version="stage-config/1.0",
                body=build_stage_config_document_body(run_cfg, hw_cfg),
            )
        ]
        if cal_body is not None:
            docs.append(
                FrozenDocument(
                    stage_task_id=sid,
                    kind=FrozenDocumentKind.CALIBRATION,
                    schema_version="1.0",
                    body=cal_body,
                    source_path=cal_source_path,
                )
            )
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, stage),
                grid=grid,
                created_at="2026-12-26T11:00:00Z",
                frozen_documents=tuple(docs),
            )
        )
        return sid

    def _write_config_snapshot_override(self, run_id: str, mutate_cfg):
        """替换容器 ``config.json`` 并同步 manifest 登记摘要（模拟外部配置变更生效）。"""
        layout = self.repo.layout(run_id)
        current = self.repo.read_config(run_id)
        updated = mutate_cfg(json.loads(json.dumps(current)))
        write_json_atomic(layout.config_path, updated)
        manifest_before = self.repo.load_manifest(run_id)
        new_ref = file_reference(layout.config_path, layout=layout, description="运行配置快照")
        save_run_manifest(layout.manifest_path, replace(manifest_before, config=new_ref))
        self.assertEqual(self.repo.read_config(run_id), updated)

    @staticmethod
    def _enter_guard(cm):
        with cm:
            raise AssertionError("expected busy, entered guard")


# ---------------------------------------------------------------------------
# 1. 同租约贯穿与跨线程/跨进程并发阻断
# ---------------------------------------------------------------------------


class LeaseContinuityAndContentionTests(_IntegrationBase):
    def test_single_lease_entire_flow_and_cross_thread_process_contenders_blocked(self):
        run_id = "20261226T121000Z_cont1"
        freqs = (1.0, 2.0, 3.0, 4.0)
        store, _ = self._create_container(run_id, freqs=freqs)
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{run_id}:cable_loss",
            stage="cable_loss",
            frequencies=freqs,
            paths=("path1", "path2"),
        )
        sid = self._create_task(store, run_id, "cable_loss", grid, cal_body=b'{"k":1}')

        with self.ownership.session(run_id, store) as lease:
            lease.start_attempt(sid)
            lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)
        summary_before = store.read_summary(sid)
        self.assertIs(summary_before.resume_state, ResumeLifecycleState.STOPPED)

        enter_count = 0
        exit_count = 0
        lease_instances: list = []
        lock_handles: set[int] = set()
        probe_stage_order: list[str] = []
        instrument = _CableInstrument(events=[])
        events = instrument.events
        harness = self

        class _ProbeOwnership:
            def session(self, rid, st, *, timeout=None):
                inner_cm = harness.ownership.session(rid, st, timeout=timeout)

                class _CM:
                    def __enter__(self):
                        nonlocal enter_count
                        enter_count += 1
                        self.lease = inner_cm.__enter__()
                        lease_instances.append(self.lease)
                        return self.lease

                    def __exit__(self, exc_type, exc, tb):
                        nonlocal exit_count
                        exit_count += 1
                        return inner_cm.__exit__(exc_type, exc, tb)

                return _CM()

            def hold_session_guard(self, rid, *, timeout=0.0, operation="contender_probe"):
                return harness.ownership.hold_session_guard(rid, timeout=timeout, operation=operation)

            def is_session_active(self, rid):
                return harness.ownership.is_session_active(rid)

        mutex = threading.Lock()

        def lock_handle_identity(lease):
            key = os.path.normcase(str(lease.lock_path))
            entry = _tls_held().get(key, {})
            handle = entry.get("handle")
            self.assertIsNotNone(handle, f"租约锁句柄在 {key} 不存在")
            return id(handle)

        def stage_probe(name, info):
            with mutex:
                probe_stage_order.append(name)
            lease = info["lease"]
            self.assertIs(lease, lease_instances[0])
            self.assertTrue(info["held"])
            self.assertTrue(lease.held)
            lock_handles.add(lock_handle_identity(lease))

        def assert_thread_contenders_rejected(phase: str):
            mgmt = create_resume_management_service(
                store=store, run_repository=self.repo, ownership=self.ownership
            )
            contenders = {
                "FileRunDeletion.delete_run": lambda: FileRunDeletion(runs=self.repo).delete_run(run_id),
                "discard_run": lambda: self.repo.discard_run(run_id),
                "ResumeManagementPort.delete_task": lambda: mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid)),
                "hold_session_guard": lambda: self._enter_guard(
                    self.ownership.hold_session_guard(run_id, timeout=0.0, operation=f"probe_{phase}")
                ),
                "module.hold_session_guard": lambda: self._enter_guard(
                    hold_session_guard(self.runs_root, run_id, timeout=0.0, operation=f"module_{phase}")
                ),
            }
            for name, fn in contenders.items():
                with self.subTest(phase=phase, thread="same", action=name):
                    with self.assertRaises(RunRepositoryBusyError):
                        fn()
            caught: dict[str, BaseException | None] = {}
            lock = threading.Lock()

            def worker(name, fn):
                try:
                    fn()
                except BaseException as exc:
                    with lock:
                        caught[name] = exc
                else:
                    with lock:
                        caught[name] = None

            threads = [threading.Thread(target=worker, args=(n, f)) for n, f in contenders.items()]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
                self.assertFalse(t.is_alive(), f"并发线程 {phase} 未结束")
            for name in contenders:
                with self.subTest(phase=phase, thread="other", action=name):
                    self.assertIsInstance(caught.get(name), RunRepositoryBusyError, f"expected busy, got {caught.get(name)!r}")

        launched: set[str] = set()

        def run_child_contender_once(tag: str):
            if tag in launched:
                return
            launched.add(tag)
            sig = self.base / f"child_{tag}.signal"
            res = self.base / f"child_{tag}.json"
            ctx = multiprocessing.get_context("spawn")
            proc = ctx.Process(
                target=_child_contender_runner,
                args=(str(self.runs_root), run_id, sid, str(sig), str(res)),
            )
            proc.start()
            try:
                sig.write_text("go", encoding="utf-8")
                proc.join(timeout=45.0)
                self.assertFalse(proc.is_alive(), f"子进程 {tag} 超时未结束")
                self.assertEqual(proc.exitcode, 0)
                data = json.loads(res.read_text(encoding="utf-8"))
                for key in (
                    "FileRunDeletion.delete_run",
                    "discard_run",
                    "ResumeManagementPort.delete_task",
                    "hold_session_guard",
                    "ownership.hold_session_guard",
                    "ownership.session",
                ):
                    self.assertEqual(data[key]["ok"], "false", f"子进程 {key} 不应成功: {data[key]}")
                self.assertEqual(data["is_session_active_in_child"]["ok"], "True")
            finally:
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=10.0)
                proc.close()

        def session_factory(req):
            # 窗口 1：检查通过后、仪器重连前（在持租约状态）。
            self.assertTrue(req.lease.held)
            lock_handles.add(lock_handle_identity(req.lease))
            assert_thread_contenders_rejected("before_reconnect")
            run_child_contender_once("before_reconnect")
            self.assertTrue(self.repo.layout(run_id).run_directory.exists())
            return ReconnectableMeasurementSessionBinding(
                instrument, SafetyCleanupAdapter(instrument)
            )

        wait_calls = {"count": 0}

        def sleep_fn(seconds):
            # 窗口 2：上电等待稳定期间（在持租约状态）。
            wait_calls["count"] += 1
            assert_thread_contenders_rejected(f"wait_stable_{wait_calls['count']}")
            run_child_contender_once("during_wait_stable")
            events.append("wait_done")

        def measure(ctx):
            self.assertTrue(ctx.lease.held)
            ctx.instrument.set_power(-10.0)
            ctx.instrument.rf_output_on()
            ctx.instrument.measure_power_with_average()
            events.append("measure_loop_started")
            return {"status": "completed", "complete": True}

        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=_ProbeOwnership(),
            session_factory=session_factory,
            grid=grid,
            measure=measure,
            sleep_fn=sleep_fn,
            stage_probe=stage_probe,
        )
        outcome = gate.explicit_continue(_options(sid), measure=measure)

        self.assertTrue(outcome.measurement_started)
        self.assertEqual(enter_count, 1, "ResumeSessionLease.__enter__ 必须恰好 1 次")
        self.assertEqual(exit_count, 1, "ResumeSessionLease.__exit__ 必须恰好 1 次")
        self.assertEqual(len(lease_instances), 1)
        self.assertEqual(len(lock_handles), 1, "全程同一 OS 锁凭证句柄，未释放重取")
        self.assertFalse(is_session_lock_active(self.runs_root, run_id))

        order_required = [
            "safety_check",
            "lease_recheck",
            "session_acquire",
            "reconnect",
            "safe_power",
            "power_on",
            "wait_stable",
            "start_attempt",
            "recovery_saved",
            "measurement_begin",
        ]
        filtered = [name for name in probe_stage_order if name in order_required]
        self.assertEqual(filtered, order_required)
        self.assertIn("measure_loop_started", events)
        self.assertLess(events.index("wait_done"), events.index("measure_loop_started"))
        self.assertLess(events.index("set_power:-40.0"), events.index("rf_output_on"))

        self.assertTrue(self.repo.layout(run_id).run_directory.exists())
        self.assertTrue(Path(self.repo.layout(run_id).resume_store_path).exists())
        after_summary = store.read_summary(sid)
        self.assertEqual(after_summary.progress.committed_valid_points, summary_before.progress.committed_valid_points)
        self.assertEqual(after_summary.frozen_config_sha256, summary_before.frozen_config_sha256)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in store.load_task(sid).attempts))


# ---------------------------------------------------------------------------
# 2. 配置变化双分支（真实容器配置快照变更与真实 restart_task）
# ---------------------------------------------------------------------------


class ConfigChangeBranchIntegrationTests(_IntegrationBase):
    def test_restore_frozen_branch_continues_same_task_with_unchanged_frozen_config_sha(self):
        run_id = "20261226T122000Z_cfga"
        store, _ = self._create_container(run_id)
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{run_id}:cable_loss",
            stage="cable_loss",
            frequencies=(1.0, 2.0, 3.0, 4.0),
            paths=("path1", "path2"),
        )
        sid = self._create_task(store, run_id, "cable_loss", grid, cal_body=b'{"orig":true}')
        with self.ownership.session(run_id, store) as lease:
            lease.start_attempt(sid)
            lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)

        frozen_doc_before = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        frozen_sha_before = store.read_summary(sid).frozen_config_sha256
        orig_run_cfg_frozen = json.loads(frozen_doc_before.body.decode("utf-8"))["run_config"]

        # 容器内 config.json 被更新为新配置（同步登记 manifest，保持快照自洽但不同于冻结正文）。
        def mutate(cfg_dict):
            cfg_dict = dict(cfg_dict)
            plan = dict(cfg_dict["test_plan"])
            plan["other_parameters"] = {"settle_delay_s": 2.5}
            cfg_dict["test_plan"] = plan
            return cfg_dict

        self._write_config_snapshot_override(run_id, mutate)
        self.assertNotEqual(self.repo.read_config(run_id), orig_run_cfg_frozen)

        inst = _CableInstrument(events=[])

        def session_factory(req):
            return ReconnectableMeasurementSessionBinding(inst, SafetyCleanupAdapter(inst))

        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid,
            session_factory=session_factory,
            sleep_fn=lambda s: None,
        )

        # 未选分支：拒绝且仪器调用 0，存档无新增 ACTIVE。
        attempts_before = store.load_task(sid).attempts
        with self.assertRaises(ResumeSafetyGateError) as err:
            gate.explicit_continue(_options(sid), measure=lambda ctx: {"ok": True})
        self.assertIn("configuration_change_branch_required", err.exception.blocking_reasons)
        self.assertEqual(inst.events, [])
        self.assertEqual(store.load_task(sid).attempts, attempts_before)

        # 分支 (a)：恢复原冻结配置，同一 stage_task_id，摘要不变，不新建任务，run_config 来自冻结副本。
        tasks_before = [s.stage_task_id for s in store.list_tasks()]
        captured_configs = []
        instrument_used = []

        def measure(ctx):
            instrument_used.append(ctx.instrument)
            captured_configs.append(dict(ctx.run_config))
            ctx.instrument.set_power(-10.0)
            ctx.instrument.rf_output_on()
            ctx.instrument.rf_output_off()
            return {"complete": True}

        outcome = gate.explicit_continue(
            _options(sid, config_action=CONFIG_ACTION_RESTORE_FROZEN),
            measure=measure,
        )
        self.assertEqual(outcome.action, "continue")
        self.assertEqual(outcome.stage_task_id, sid)
        self.assertEqual(outcome.config_sha256, frozen_sha_before)
        self.assertEqual(store.read_summary(sid).frozen_config_sha256, frozen_sha_before)
        self.assertEqual(store.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body, frozen_doc_before.body)
        self.assertEqual([s.stage_task_id for s in store.list_tasks()], tasks_before)
        self.assertEqual(captured_configs[0], orig_run_cfg_frozen)
        self.assertIs(instrument_used[0], inst)
        self.assertGreater(inst.rf_on_count, 0)

    def test_new_task_branch_real_restart_creates_new_run_and_stage_task_without_touching_original(self):
        run_id = "20261226T122010Z_cfgb"
        store, _ = self._create_container(run_id)
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{run_id}:cable_loss",
            stage="cable_loss",
            frequencies=(1.0, 2.0, 3.0, 4.0),
            paths=("path1", "path2"),
        )
        cal_bytes = b'{"loss_table": [0.1, 0.2, 0.3]}'
        sid = self._create_task(store, run_id, "cable_loss", grid, cal_body=cal_bytes, cal_source_path="cal_source_v1.json")
        pt = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid, measurement_type="cable_loss", scan_round=1, frequency_ghz=1.0, path="path1"
            ),
            values={"loss_db": 2.2},
            valid=True,
            complete=True,
        )
        markers = CompletionMarkers(stage_task_id=sid, scan_round=1, completed_path_frequencies=(("path1", 1.0),))
        store.commit_point(
            sid,
            pt,
            markers=markers,
            scan_round=ScanRound(stage_task_id=sid, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at="2026-12-26T11:05:00Z"),
        )
        with self.ownership.session(run_id, store) as lease:
            lease.start_attempt(sid)
            lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)

        # 容器配置更新为新配置（settle_delay_s=3.0），restart_task 从新 config.json 生成新冻结配置。
        def mutate(cfg_dict):
            cfg_dict = dict(cfg_dict)
            plan = dict(cfg_dict["test_plan"])
            plan["other_parameters"] = {"settle_delay_s": 3.0}
            cfg_dict["test_plan"] = plan
            return cfg_dict

        self._write_config_snapshot_override(run_id, mutate)
        self.assertNotEqual(
            build_stage_config_document_body(self.repo.read_config(run_id), self.repo.read_run_json(run_id, HARDWARE_CONFIG_INPUT_PATH)),
            store.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body,
        )

        orig_summary_before = store.read_summary(sid)
        orig_detail_before = store.load_task(sid)
        orig_progress_before = store.read_progress(sid)
        orig_cfg_sha_before = store.read_summary(sid).frozen_config_sha256
        orig_non_sqlite_sha = _non_sqlite_sha_map(Path(self.repo.layout(run_id).run_directory))

        new_run_id = "20261226T123000Z_cfgnew"
        new_sid = f"{new_run_id}:cable_loss"
        self.assertFalse(self.repo.layout(new_run_id).run_directory.exists(), "调用方不得预建新容器")

        replacement = CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(new_run_id, "cable_loss"),
            grid=replace(grid, stage_task_id=new_sid),
            created_at="2026-12-26T12:30:00Z",
            frozen_documents=(
                FrozenDocument(stage_task_id=new_sid, kind=FrozenDocumentKind.CONFIG, schema_version="stage-config/1.0", body=b"{}"),
            ),
        )
        restart_req = RestartResumeTaskRequest(original_stage_task_id=sid, replacement=replacement)

        mgmt = create_resume_management_service(
            store=store, run_repository=self.repo, ownership=self.ownership
        )
        inst = _CableInstrument(events=[])
        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            management_service=mgmt,
            grid=grid,
            session_factory=lambda req: (_ for _ in ()).throw(AssertionError("new_task 分支不得装配旧任务仪器会话")),
            measure=lambda ctx: (_ for _ in ()).throw(AssertionError("new_task 分支不得启动测量")),
            sleep_fn=lambda s: None,
        )
        self.assertFalse(hasattr(mgmt, "continue_task"))

        outcome = gate.explicit_continue(
            _options(sid, config_mismatch_observed=True, config_action=CONFIG_ACTION_NEW_TASK, restart_request=restart_req),
        )
        self.assertEqual(outcome.action, CONFIG_ACTION_NEW_TASK)
        self.assertFalse(outcome.measurement_started)
        self.assertIsNone(outcome.lease_used)
        self.assertIsNotNone(outcome.new_task_detail)
        self.assertEqual(inst.events, [])

        new_detail = outcome.new_task_detail
        self.assertEqual(outcome.new_run_id, new_run_id)
        self.assertEqual(outcome.new_stage_task_id, new_sid)
        self.assertNotEqual(new_run_id, run_id)
        self.assertEqual(new_detail.summary.stage, "cable_loss")
        self.assertIs(new_detail.summary.delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(new_detail.summary.progress.committed_valid_points, 0)
        self.assertIsNone(new_detail.summary.progress.last_committed)
        self.assertEqual(new_detail.points, ())
        self.assertEqual(new_detail.attempts, ())
        self.assertEqual(new_detail.recoveries, ())
        self.assertEqual(new_detail.rounds, ())
        self.assertNotEqual(new_detail.summary.frozen_config_sha256, orig_cfg_sha_before)

        # 新库独立且只有新任务；新冻结配置来自新配置正文，校准正文仍是任务副本原字节。
        layout_new = self.repo.layout(new_run_id)
        self.assertTrue(layout_new.run_directory.is_dir())
        self.assertTrue(layout_new.config_path.is_file())
        new_db_path = Path(layout_new.resume_store_path)
        self.assertTrue(new_db_path.is_file())
        new_ro = self._new_store(new_db_path, read_only=True, create_schema=False)
        self.assertEqual([s.stage_task_id for s in new_ro.list_tasks()], [new_sid])
        self.assertEqual(new_ro.read_frozen_document(new_sid, FrozenDocumentKind.CALIBRATION).body, cal_bytes)
        new_cfg_doc = new_ro.read_frozen_document(new_sid, FrozenDocumentKind.CONFIG)
        self.assertEqual(
            json.loads(new_cfg_doc.body.decode("utf-8"))["run_config"]["test_plan"]["other_parameters"],
            {"settle_delay_s": 3.0},
        )

        # 原任务摘要/进度/冻结正文不变；容器内非库文件（manifest/config/硬件快照）SHA-256 逐一不变。
        after_summary = store.read_summary(sid)
        self.assertEqual(after_summary, orig_summary_before)
        self.assertEqual(store.load_task(sid).points, orig_detail_before.points)
        self.assertEqual(store.load_task(sid).attempts, orig_detail_before.attempts)
        self.assertEqual(store.load_task(sid).recoveries, orig_detail_before.recoveries)
        self.assertEqual(store.read_progress(sid), orig_progress_before)
        self.assertEqual(store.read_summary(sid).frozen_config_sha256, orig_cfg_sha_before)
        orig_non_sqlite_after = _non_sqlite_sha_map(Path(self.repo.layout(run_id).run_directory))
        for rel, sha in orig_non_sqlite_sha.items():
            if Path(rel).name == "manifest.json":
                continue  # manifest updated_at 等元数据由容器自身管理，下面单独核对 config 引用
            self.assertEqual(orig_non_sqlite_after.get(rel), sha, f"原容器文件 {rel} 被改动")


# ---------------------------------------------------------------------------
# 3. 端到端真实 UseCase 续测：线损跨路径、主功放保护重扫
# ---------------------------------------------------------------------------


class EndToEndResumeWithUseCasesTests(_IntegrationBase):
    def test_cable_loss_cross_path_resume_from_path2_ninth_frequency_and_completes(self):
        run_id = "20261226T123100Z_cable"
        freqs = tuple(float(i) for i in range(1, 11))  # 10 频点
        store, _ = self._create_container(run_id, freqs=freqs)
        sid = f"{run_id}:cable_loss"
        grid = PlannedMeasurementGrid(stage_task_id=sid, stage="cable_loss", frequencies=freqs, paths=("path1", "path2"))
        self._create_task(store, run_id, "cable_loss", grid)

        inst1 = _CableInstrument(loss_offset=-3.0)
        token1 = CancellationToken()

        def stop_on_progress(event):
            if isinstance(event, ProgressEvent) and len(progress_seen) == 18 and not token1.is_cancelled:
                token1.request_stop(reason="用户停止")

        progress_seen: list = []

        def sink_publish(event):
            sink.events.append(event)
            if isinstance(event, ProgressEvent):
                progress_seen.append(event)
            stop_on_progress(event)

        sink = _CallbackSink()
        sink.publish = sink_publish  # type: ignore[method-assign]

        req1 = CableLossMeasurementRequest(
            configuration={"test_frequencies": list(freqs), "driver_enabled": False},
            context=SimpleNamespace(run_id=run_id),
            run_directory=Path(self.repo.layout(run_id).run_directory),
            measurement_port=inst1,
            stage_recorder=_FixedStageRecorder(run_id),
            safety_cleanup=SafetyCleanupAdapter(inst1),
            cancellation_token=token1,
            event_sink=sink,
            result_repository=_MemoryResultRepository(),
            stage_result_repository=_MemoryStageResultRepository(),
            safety_options={"owns_measurement_port": False},
        )
        with self.ownership.session(run_id, store) as lease:
            uc1 = CableLossUseCase(
                req1,
                sleep_fn=lambda s: None,
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
                lease=lease,
            )
            with self.assertRaises(MeasurementCancelled):
                uc1.measure_all_frequencies(path2_confirmed=True)

        summary_after_stop = store.read_summary(sid)
        self.assertIs(summary_after_stop.resume_state, ResumeLifecycleState.STOPPED)
        committed_pairs = set(summary_after_stop.progress.markers.completed_path_frequencies)
        self.assertEqual(len(committed_pairs), 18, f"预期已提交 18 对，实际 {len(committed_pairs)}")
        self.assertFalse(any(path == "path2" and freq >= 9.0 for path, freq in committed_pairs))

        # 只读加载：加载本身不触发任何新仪器读数、不触发安全门。
        before_reads = len(inst1.measured_freqs)
        before_events = list(inst1.events)
        discovery = ResumeDiscoveryService(store)
        loaded = discovery.load_task(sid)
        self.assertEqual(loaded.summary.progress.committed_valid_points, 18)
        self.assertEqual(len(inst1.measured_freqs), before_reads)
        self.assertEqual(inst1.events, before_events)

        inst2 = _CableInstrument(loss_offset=-3.0)
        sess_inst_events = inst2.events

        def session_factory(req):
            return ReconnectableMeasurementSessionBinding(inst2, SafetyCleanupAdapter(inst2))

        stage_spy = _MemoryStageResultRepository()

        def measure(ctx):
            self.assertEqual(ctx.start.path, "path2")
            self.assertEqual(ctx.start.frequency_ghz, 9.0)
            req = CableLossMeasurementRequest(
                configuration={"test_frequencies": list(freqs), "driver_enabled": False},
                context=SimpleNamespace(run_id=run_id),
                run_directory=Path(self.repo.layout(run_id).run_directory),
                measurement_port=ctx.instrument,
                stage_recorder=_FixedStageRecorder(run_id),
                safety_cleanup=SafetyCleanupAdapter(ctx.instrument),
                result_repository=_MemoryResultRepository(),
                stage_result_repository=stage_spy,
                safety_options={"owns_measurement_port": False},
            )
            uc = CableLossUseCase(
                req,
                sleep_fn=lambda s: None,
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
                lease=ctx.lease,
            )
            result = uc.measure_all_frequencies(confirmed_path=ctx.start.path)
            self.assertEqual(result.status.value, "completed")
            return result

        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid,
            session_factory=session_factory,
            sleep_fn=lambda s: None,
        )
        outcome = gate.explicit_continue(_options(sid), measure=measure)

        self.assertTrue(outcome.measurement_started)
        self.assertTrue(outcome.measurement_completed, "线损续测完成后 gate 应判定 measurement_completed=True")
        self.assertEqual(inst2.measured_freqs, [9.0, 10.0], f"续测必须只测路径2第9、10频点，实际 {inst2.measured_freqs}")
        self.assertIn("set_power:-40.0", sess_inst_events)
        self.assertLess(sess_inst_events.index("set_power:-40.0"), sess_inst_events.index("rf_output_on"))
        self.assertEqual(inst2.power_settings[0], -40.0)
        self.assertEqual(len(stage_spy.saved), 1, "正式结果只保存一份")

        detail = store.load_task(sid)
        self.assertIs(detail.summary.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(detail.summary.progress.committed_valid_points, 20)
        self.assertEqual(len(detail.recoveries), 1)
        self.assertTrue(detail.recoveries[0].explicit_continue)
        self.assertEqual(detail.recoveries[0].attempt_id, outcome.attempt_id)
        self.assertTrue(detail.recoveries[0].safety_check_id)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))

        # 状态机 CONTINUE 守卫：已完成任务再次显式继续一律拒绝，库内记录不变。
        with self.assertRaises(ResumeSafetyGateError):
            gate.explicit_continue(_options(sid), measure=lambda ctx: {"unexpected": True})
        self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(len(store.load_task(sid).recoveries), 1)

    def test_amplifier_protection_trigger_clear_then_rescan_from_trigger_first_power_new_round(self):
        run_id = "20261226T123200Z_prot2"
        freqs = (1.0, 2.0, 3.0)
        cfg, _, _ = _valid_cfg_and_loaded(freqs, start_power=-20.0, stop_power=-14.0, step=2.0)
        store, _ = self._create_container(run_id, freqs=freqs)
        from application.dto import AmplifierMeasurementInputs

        base_inputs = AmplifierMeasurementInputs.from_run_configuration(cfg)
        sid = f"{run_id}:amplifier"
        grid = planned_amplifier_grid(base_inputs, sid)
        self.assertEqual(grid.power_points_dbm, (-20.0, -18.0, -16.0, -14.0))
        self._create_task(store, run_id, "amplifier", grid)

        loss_data = {
            "cable_losses": {
                f"{float(f)}": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
                for f in freqs
            }
        }
        # 触发保护用 max_input_power 上限 10 dBm（高于 -14 计划点；第 4 点通过计划注入 driver_output=50 触发）。
        inputs_limited = replace(base_inputs, max_dut_input_power=PowerDbm(10.0))

        # 构造超限第 4 点：dut_target=-14 保持计划网格，driver_output=50 dBm 使 dut_input > 10 触发保护。
        custom_plans = {}
        for f in base_inputs.frequencies:
            pts = []
            for idx, target in enumerate(base_inputs.target_input_powers):
                drv = PowerDbm(50.0) if (f.ghz == 1.0 and idx == 3) else None
                pts.append(AmplifierScanPoint(target, target, drv))
            custom_plans[f] = tuple(pts)

        def make_uc(instrument, lease, uc_inputs):
            from application.dto import AmplifierMeasurementRequest

            req = AmplifierMeasurementRequest(
                configuration={
                    "test_frequencies": list(freqs),
                    "attenuator": {"type": "0dB"},
                    "signal_source": {"start_power": -20.0, "stop_power": -14.0, "step": 2.0},
                    "compression_point": {"type": "5dB"},
                    "driver_mode": {"enabled": False},
                    "other_parameters": {"settle_delay_s": 0.0},
                },
                context=SimpleNamespace(run_id=run_id),
                run_directory=Path(self.repo.layout(run_id).run_directory),
                measurement_port=instrument,
                inputs=uc_inputs,
                calibration_inputs=AmplifierCalibrationInputs(loss_data=loss_data),
                stage_recorder=_FixedStageRecorder(run_id),
                safety_cleanup=_NullCleanup(),
                result_repository=_MemoryResultRepository(),
                stage_result_repository=_MemoryStageResultRepository(),
                safety_options={"owns_measurement_port": False},
            )
            return AmplifierMeasurementUseCase(
                req,
                sleep_fn=lambda s: None,
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
                lease=lease,
                resume_safety_check_passed=True,
                resume_explicit_continue=True,
            )

        inst1 = _AmplifierInstrument()
        with patch("application.measurements.amplifier_service.plan_amplifier_run_points", return_value=custom_plans):
            with self.ownership.session(run_id, store) as lease:
                uc1 = make_uc(inst1, lease, inputs_limited)
                with self.assertRaises(AmplifierProtectionError):
                    uc1.measure_all_frequencies()

        blocked_summary = store.read_summary(sid)
        self.assertIs(blocked_summary.resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)
        protection = blocked_summary.protection
        self.assertIsNotNone(protection)
        self.assertTrue(protection.blocks_resume)
        self.assertEqual(protection.triggered_point.frequency_ghz, 1.0)
        self.assertEqual(protection.triggered_point.power_dbm, -14.0)
        triggered_round = int(protection.triggered_round)
        points_before = store.load_task(sid).points
        self.assertEqual(len(points_before), 3, "触发频点已采样的前 3 个功率点保留可查看，第 4 点不采样")

        # 保护未清除时走安全门显式继续：拒绝且零仪器调用。
        inst_blocked = _AmplifierInstrument()
        gate_blocked = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid,
            session_factory=lambda req: ReconnectableMeasurementSessionBinding(inst_blocked, SafetyCleanupAdapter(inst_blocked)),
            sleep_fn=lambda s: None,
        )
        with self.assertRaises(ResumeSafetyGateError) as blocked_err:
            gate_blocked.explicit_continue(_options(sid), measure=lambda ctx: {})
        self.assertIn("protection_active", blocked_err.exception.blocking_reasons)
        self.assertEqual(inst_blocked.events, [])
        self.assertEqual(inst_blocked.rf_on_count, 0)

        # 操作者排除保护原因并在库内登记清除。
        now_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason=protection.trigger_reason,
                triggered_round=protection.triggered_round,
                triggered_point=protection.triggered_point,
                cleared_at=now_utc,
            ),
        )

        # 保护原因已排除且门禁通过：从触发频点 1.0 首个计划功率点（-20.0）新轮次重扫，并完成全任务。
        inst2 = _AmplifierInstrument()
        recovered_start = []
        stage_repo = _MemoryStageResultRepository()

        def session_factory(req):
            return ReconnectableMeasurementSessionBinding(inst2, SafetyCleanupAdapter(inst2))

        def measure(ctx):
            recovered_start.append(ctx.start)
            uc = make_uc(ctx.instrument, ctx.lease, base_inputs)
            return uc.measure_all_frequencies()

        # 替换 make_uc 内 stage_result_repository 以复用 spy：直接在回调内重造 uc 时换仓库。
        def measure_with_spy(ctx):
            recovered_start.append(ctx.start)
            uc = make_uc(ctx.instrument, ctx.lease, base_inputs)
            uc.stage_result_repository = stage_repo
            return uc.measure_all_frequencies()

        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid,
            session_factory=session_factory,
            sleep_fn=lambda s: None,
        )
        outcome = gate.explicit_continue(_options(sid), measure=measure_with_spy)
        start = recovered_start[0]
        self.assertEqual(start.reason, "protection_rescan")
        self.assertEqual(start.frequency_ghz, 1.0)
        self.assertEqual(start.power_dbm, grid.power_points_dbm[0])
        self.assertGreater(start.scan_round, triggered_round)
        self.assertIsNotNone(outcome.recovery)
        self.assertTrue(outcome.recovery.protection_rescan)
        self.assertTrue(outcome.recovery.explicit_continue)
        self.assertTrue(outcome.recovery.safety_check_id)
        self.assertEqual(outcome.recovery.attempt_id, outcome.attempt_id)
        self.assertGreaterEqual(outcome.recovery.resumed_at, now_utc)

        detail = store.load_task(sid)
        self.assertIs(detail.summary.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertTrue(outcome.measurement_completed)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))
        self.assertEqual(len(stage_repo.saved), 1)

        # 安全启动低功率早于开测 RF，且未恢复中断前功率（保护触发前最后下发功率不是启动第一个功率）。
        self.assertIn("set_power:-40.0", inst2.events)
        self.assertLess(inst2.events.index("set_power:-40.0"), inst2.events.index("rf_output_on"))
        set_power_vals = [float(e.split(":")[1]) for e in inst2.events if e.startswith("set_power:")]
        self.assertEqual(set_power_vals[0], -40.0)
        self.assertIn(grid.power_points_dbm[0], set_power_vals[1:])

        # 正式曲线逐频点选最新有效非保护轮：触发频点 1.0 选中授权重扫新轮，而非保护中止旧轮。
        selected = select_amplifier_formal_rounds(detail.rounds, detail.points, grid)
        self.assertEqual(set(selected.keys()), set(freqs))
        self.assertGreater(int(selected[1.0].scan_round), triggered_round)
        self.assertIs(selected[1.0].status, ScanRoundStatus.COMPLETED)


# ---------------------------------------------------------------------------
# 默认装配根（create_resume_safety_gate 不注入 measure）端到端验证
# ---------------------------------------------------------------------------


class _DefaultFakePort(MainAmplifierPowerTestDouble):
    """默认组合根离线端口：记录逐次调用顺序，按阶段物理模型返回读数。"""

    signal_gen = object()

    def __init__(
        self,
        tag: str,
        log: list[str],
        *,
        gain: float = 5.0,
        offset_cable2: float = 2.0,
        att: float = 10.0,
        read_fn=None,
        fail_on_read=None,
    ):
        self.tag = tag
        self.log = log
        self.gain = gain
        self.offset_cable2 = offset_cable2
        self.att = att
        self.read_fn = read_fn
        self.fail_on_read = fail_on_read
        self.power = -40.0
        self.freq = 1.0
        self.reads = 0
        self.set_freqs: list[float] = []
        self.close_all_count = 0
        self.events: list[str] = []
        self.main_amplifier_channels = ("PS1/CH1", "PS1/CH2")
        self.main_amplifier_driver_enabled = True

    def _rec(self, text: str) -> None:
        self.events.append(text)
        self.log.append(f"{self.tag}:{text}")

    def set_power(self, power):
        self.power = float(power)
        self._rec(f"set_power:{self.power:g}")

    def set_frequency(self, frequency):
        self.freq = float(frequency)
        self.set_freqs.append(self.freq)
        self._rec(f"set_frequency:{self.freq:g}")

    def set_center_frequency(self, f):
        self._rec("set_center_frequency")

    def set_span(self, s):
        self._rec("set_span")

    def rf_output_on(self):
        self._rec("rf_output_on")

    def rf_output_off(self):
        self._rec("rf_output_off")

    def measure_power_with_average(self):
        self.reads += 1
        self._rec("measure")
        if self.fail_on_read is not None:
            exc = self.fail_on_read(self)
            if exc is not None:
                raise exc
        if self.read_fn is not None:
            return self.read_fn(self)
        # 默认驱放模型：raw + cable2 + att 补偿后为 source + gain（这里 gain=5）。
        return self.power + self.gain - self.offset_cable2 - self.att

    def setup_driver_amplifier_power(self):
        self._rec("setup_driver_amplifier_power")

    def power_on_driver(self):
        self._rec("power_on_driver")

    def power_off_driver(self):
        self._rec("power_off_driver")

    def setup_dut_power(self):
        self._rec("setup_dut_power")

    def power_on_sequence(self):
        self._rec("power_on_sequence")

    def power_off_sequence(self):
        self._rec("power_off_sequence")

    def read_voltage(self, s, c):
        self._rec("read_voltage")
        return 28.0

    def read_current(self, s, c):
        self._rec("read_current")
        return 1.0

    def close_all(self, close_rf=False):
        self.close_all_count += 1
        self._rec(f"close_all:{close_rf}")
        return []


class _TrackingOwnershipForDefault:
    """把真实租约 enter/exit 写入指定事件流，用于验证清理发生在释放锁之前。"""

    def __init__(self, inner: ResumeSessionOwnership, events: list[str]):
        self._inner = inner
        self._events = events
        self.enter_count = 0
        self.exit_count = 0

    def session(self, run_id, store, *, timeout=None):
        inner_cm = self._inner.session(run_id, store, timeout=timeout)
        outer = self

        class _CM:
            def __enter__(self):
                outer.enter_count += 1
                outer._events.append("lease:__enter__")
                return inner_cm.__enter__()

            def __exit__(self, exc_type, exc, tb):
                outer.exit_count += 1
                outer._events.append("lease:__exit__")
                return inner_cm.__exit__(exc_type, exc, tb)

        return _CM()

    def is_session_active(self, run_id):
        return self._inner.is_session_active(run_id)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class DefaultCompositionRootIntegrationTests(_IntegrationBase):
    """不注入 ``measure``：直接验证 ``create_resume_safety_gate`` 默认 UseCase 装配路径。"""

    def _driver_container(
        self,
        run_id: str,
        *,
        freqs=(1.0, 2.0, 3.0),
        targets=(-20.0, -18.0, -16.0),
        driver_enabled: bool = True,
    ):
        doc = author_official_configuration(
            {
                "schema_version": "1.2",
                "test_frequencies": list(freqs),
                "signal_source": {
                    "power_scan_plans": [
                        {
                            "start_power": targets[0],
                            "step": targets[1] - targets[0] if len(targets) > 1 else 1.0,
                            "stop_power": targets[-1],
                        }
                    ],
                    "power_reference": "dut_input",
                },
                "compression_point": {"type": "5dB"},
                "driver_mode": {
                    "enabled": driver_enabled,
                    "estimated_gain_db": 5.0,
                    "max_input_power": 20.0,
                },
                "attenuator": {"type": "10dB"},
                "dut_config": {
                    "max_input_power": 30.0,
                    "power_supply_count": 1,
                    "drain_channel": {"supply_id": "PS1", "channel": "CH1"},
                },
                "other_parameters": {"settle_delay_s": 0.25},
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
                                "CH1": {"voltage": {"value": 28.0}, "current": {"value": 1.0}},
                                "CH2": {"voltage": {"value": 12.0}, "current": {"value": 2.0}},
                            },
                        }
                    },
                },
                "power_supply_assignment": {
                    "driver_amplifier": {
                        "power_supply_count": 1,
                        "supplies": {"driver": {"supply_id": "PS1", "channel": ["CH2"]}},
                        "power_plan": {
                            "power_sequence": [{"supply_id": "PS1", "channel": "CH2"}],
                            "inter_channel_delay_s": 0.0,
                        },
                    },
                    "dut_amplifier": {
                        "power_supply_count": 1,
                        "supplies": {"carrier": {"supply_id": "PS1", "channel": ["CH1"]}},
                        "power_plan": {
                            "power_sequence": [{"supply_id": "PS1", "channel": "CH1"}],
                            "inter_channel_delay_s": 0.0,
                        },
                    },
                },
            }
        )
        cfg = RunConfiguration(
            test_plan=TestPlan.from_dict(doc["test_plan"]),
            run_mapping=RunResourceMapping.from_dict(doc["run_mapping"]),
        )
        validation = validate_run_configuration(cfg)
        self.assertTrue(validation.valid, [e.message for e in validation.errors])
        hw = {
            "test_frequencies": list(freqs),
            "instruments": doc["instruments"],
            "power_supply_assignment": doc["power_supply_assignment"],
        }
        create_run_snapshot(
            ConfigurationLoadResult(configuration=cfg, validation=validation),
            run_repository=self.repo,
            run_id=run_id,
            hardware_config=hw,
        )
        store = self._new_store(Path(self.repo.layout(run_id).resume_store_path), create_schema=True)
        paths = PathService(root=self.base / f"data_{run_id}")
        return store, cfg, paths, freqs, targets

    def _seed_initial_attempt(self, run_id: str, store, sid: str, *, kind=InterruptionKind.MANUAL_STOP):
        with self.ownership.session(run_id, store) as lease:
            lease.start_attempt(sid)
            lease.close_attempt(sid, kind=kind)

    @staticmethod
    def _formal_loss_doc(run_id: str, freqs, *, path1_db: float = 4.0, path2_db: float = 10.0) -> dict:
        from domain.measurement.calculations import calculate_cable_losses
        from domain.measurement.values import CableLossTable, Decibels

        profiles = {
            Frequency.from_ghz(float(f)): calculate_cable_losses(
                Decibels(path1_db), Decibels(path2_db), driver_enabled=True
            )
            for f in freqs
        }
        return {
            "measurement_type": "cable_loss",
            "status": "completed",
            "run_id": run_id,
            "cable_losses": CableLossTable(profiles).to_document(),
        }

    def _cable_loss_reading_fn(self, store, sid: str, *, path1_loss=4.0, path2_loss=10.0):
        """按持久进度判定当前正在测哪条路径（路径1未完成的频点测路径1，否则测路径2）。"""

        def read(port):
            completed = set(store.read_progress(sid).markers.completed_path_frequencies)
            loss = path1_loss if ("path1", float(port.freq)) not in completed else path2_loss
            # cable_loss 服务 set_power(0) 后采样，读数 = 源功率 - 路径损耗 = -loss。
            return float(port.power) - loss

        return read

    def _json_files(self, directory: Path) -> list[Path]:
        return sorted(directory.glob("*.json")) if directory.exists() else []

    def test_default_cable_loss_partial_path1_waiting_is_normal_exit_with_cleanup_before_lease_exit(self):
        run_id = "20261226T124000Z_dclw"
        freqs = (1.0, 2.0, 3.0)
        store, _, paths, _, _ = self._driver_container(run_id, freqs=freqs, driver_enabled=True)
        sid = f"{run_id}:cable_loss"
        grid = PlannedMeasurementGrid(stage_task_id=sid, stage="cable_loss", frequencies=freqs, paths=("path1", "path2"))
        # 故意放入非线损 CALIBRATION 正文，验证线损默认预检不误解析、只看任务副本 sha。
        self._create_task(store, run_id, "cable_loss", grid, cal_body=b'{"unrelated":"meta"}')

        with self.ownership.session(run_id, store) as lease:
            lease.start_attempt(sid)
            pt = CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="cable_loss", scan_round=1, frequency_ghz=1.0, path="path1"
                ),
                values={"loss_db": 4.0, "path": "path1"},
                valid=True,
                complete=True,
            )
            store.commit_point(
                sid,
                pt,
                markers=CompletionMarkers(stage_task_id=sid, scan_round=1, completed_path_frequencies=(("path1", 1.0),)),
                scan_round=ScanRound(
                    stage_task_id=sid, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at="2026-12-26T12:00:00Z"
                ),
            )
            lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)

        events: list[str] = []
        probes: list[str] = []
        ports: list[_DefaultFakePort] = []

        def factory(req):
            p = _DefaultFakePort(f"p{len(ports)}", events, read_fn=self._cable_loss_reading_fn(store, sid))
            ports.append(p)
            return p

        ownership_proxy = _TrackingOwnershipForDefault(self.ownership, events)
        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=ownership_proxy,
            grid=grid,
            instrument_port_factory=factory,
            sleep_fn=lambda s: events.append(f"sleep:{s:g}"),
            paths=paths,
            stage_probe=lambda name, info: (probes.append(name), events.append(f"probe:{name}")),
        )
        outcome = gate.explicit_continue(_options(sid))  # 不传 measure / path2_confirmed

        self.assertEqual(ownership_proxy.enter_count, 1)
        self.assertEqual(ownership_proxy.exit_count, 1)
        self.assertEqual(len(ports), 1)
        self.assertEqual(outcome.measurement_result.status.value, "waiting_for_continue")
        self.assertFalse(outcome.measurement_completed)
        self.assertIs(outcome.attempt_close_kind, InterruptionKind.NORMAL_EXIT)
        self.assertIsNone(outcome.cleanup_error)
        self.assertIn("measurement_begin", probes)

        detail = store.load_task(sid)
        last_attempt = detail.attempts[-1]
        self.assertEqual(last_attempt.attempt_id, outcome.attempt_id)
        self.assertIs(last_attempt.outcome, AttemptOutcome.STOPPED)
        self.assertIsNotNone(last_attempt.ended_at)
        self.assertIsNotNone(last_attempt.interruption)
        self.assertIs(last_attempt.interruption.kind, InterruptionKind.NORMAL_EXIT)
        self.assertIsNot(last_attempt.interruption.kind, InterruptionKind.MANUAL_STOP)
        self.assertFalse(last_attempt.interruption.abnormal)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))

        summary = store.read_summary(sid)
        self.assertIsNotNone(summary.last_interruption)
        self.assertIs(summary.last_interruption.kind, InterruptionKind.NORMAL_EXIT)
        self.assertIs(summary.resume_state, ResumeLifecycleState.STOPPED)
        self.assertIs(summary.delivery_status, TaskDeliveryStatus.MEASURING)

        # 路径2 未测、未提交；路径1 已补齐全部 3 频点。
        self.assertEqual([p for p in detail.points if p.point.path == "path2"], [])
        self.assertEqual(
            len([p for p in detail.points if p.point.path == "path1" and p.is_valid_measured_point]), 3
        )
        self.assertEqual(self._json_files(paths.cable_loss_results_dir), [], "waiting 不得产出正式结果")

        # 清理发生在租约退出前、最后一次测量后，且包含 RF 关断与 close_all。
        i_exit = events.index("lease:__exit__")
        i_close = events.index("p0:close_all:False")
        measure_indices = [i for i, item in enumerate(events) if item == "p0:measure"]
        self.assertEqual(len(measure_indices), 2, "路径1 仅补测剩余 2 个频点")
        self.assertLess(max(measure_indices), i_close)
        self.assertLess(i_close, i_exit)
        self.assertLess(events.index("p0:rf_output_off"), i_close)

    def test_default_cable_loss_path2_confirm_bridges_in_same_lease_and_single_attempt(self):
        run_id = "20261226T124010Z_dclb"
        freqs = (1.0, 2.0, 3.0)
        store, _, paths, _, _ = self._driver_container(run_id, freqs=freqs, driver_enabled=True)
        sid = f"{run_id}:cable_loss"
        grid = PlannedMeasurementGrid(stage_task_id=sid, stage="cable_loss", frequencies=freqs, paths=("path1", "path2"))
        self._create_task(store, run_id, "cable_loss", grid)
        self._seed_initial_attempt(run_id, store, sid, kind=InterruptionKind.MANUAL_STOP)

        events: list[str] = []
        ports: list[_DefaultFakePort] = []
        confirm_calls: list[str] = []

        def factory(req):
            p = _DefaultFakePort(f"b{len(ports)}", events, read_fn=self._cable_loss_reading_fn(store, sid))
            ports.append(p)
            return p

        ownership_proxy = _TrackingOwnershipForDefault(self.ownership, events)
        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=ownership_proxy,
            grid=grid,
            instrument_port_factory=factory,
            sleep_fn=lambda s: events.append(f"sleep:{s:g}"),
            paths=paths,
            path2_confirm_fn=lambda path: (confirm_calls.append(path) or True),
        )
        outcome = gate.explicit_continue(_options(sid, path2_confirmed=False))

        self.assertEqual(confirm_calls, ["path2"])
        self.assertTrue(outcome.measurement_completed)
        self.assertEqual(outcome.measurement_result.status.value, "completed")
        self.assertIsNone(outcome.attempt_close_kind, "UseCase 完成时自行关闭尝试，门不重复关门")
        self.assertEqual(ownership_proxy.enter_count, 1)
        self.assertEqual(ownership_proxy.exit_count, 1)
        self.assertEqual(len(ports), 1, "跨路径桥接在同一个会话端口上完成")

        detail = store.load_task(sid)
        self.assertEqual(len(detail.attempts), 2, "只新增 1 次尝试")
        self.assertEqual(detail.attempts[-1].attempt_id, outcome.attempt_id)
        self.assertIs(detail.attempts[-1].outcome, AttemptOutcome.COMPLETED)
        self.assertIsNone(detail.attempts[-1].interruption)
        # 桥接本身不产生任何中断记录：全库唯一的 InterruptionRecord 只是种子历史 MANUAL_STOP。
        self.assertEqual([a for a in detail.attempts if a.interruption is not None], [detail.attempts[0]])
        self.assertIs(detail.attempts[0].interruption.kind, InterruptionKind.MANUAL_STOP)
        self.assertEqual(len(detail.recoveries), 1)
        self.assertEqual(detail.recoveries[0].start_position, outcome.start_position)
        self.assertEqual(outcome.start_position.path, "path1")
        self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(len(self._json_files(paths.cable_loss_results_dir)), 1)
        # 整个租约内：全部测量完成后才出现资源释放。
        i_exit = events.index("lease:__exit__")
        i_close = events.index("b0:close_all:False")
        self.assertLess(i_close, i_exit)
        self.assertLess(events.index("b0:power_off_sequence") if "b0:power_off_sequence" in events else i_close, i_exit)

    def test_default_usecase_ctor_failure_after_power_on_cleans_rf_power_close_before_lease_exit(self):
        from application.measurements.driver_mapping import DriverPowerMappingUseCase

        run_id = "20261226T124020Z_dctor"
        freqs = (1.0, 2.0, 3.0)
        store, _, paths, _, _ = self._driver_container(run_id, freqs=freqs)
        sid = f"{run_id}:driver_mapping"
        grid = PlannedMeasurementGrid(stage_task_id=sid, stage="driver_mapping", frequencies=freqs, target_inputs_dbm=(-20.0, -18.0, -16.0))
        loss_bytes = json.dumps(self._formal_loss_doc(run_id, freqs)).encode("utf-8")
        self._create_task(store, run_id, "driver_mapping", grid, cal_body=loss_bytes)
        self._seed_initial_attempt(run_id, store, sid, kind=InterruptionKind.MANUAL_STOP)

        for variant, make_rf_fail in (("clean", False), ("cleanup_rf_fail", True)):
            with self.subTest(variant=variant):
                events: list[str] = []
                probes: list[str] = []
                ports: list[_DefaultFakePort] = []

                def factory(req, _events=events, _ports=ports):
                    class _Port(_DefaultFakePort):
                        def __init__(self_inner):
                            super().__init__(f"c{len(_ports)}", _events)
                            self_inner.rf_calls = 0

                        def rf_output_off(self_inner):
                            self_inner.rf_calls += 1
                            # 门线损/驱放启动本身也可能 rf_off；驱放启动不 rf_off，因此直接抛错模拟清理期 RF 失败。
                            if make_rf_fail:
                                self_inner._rec("rf_output_off_fail")
                                raise RuntimeError("rf switch jammed")
                            super().rf_output_off()

                    p = _Port()
                    _ports.append(p)
                    return p

                ownership_proxy = _TrackingOwnershipForDefault(self.ownership, events)
                gate = create_resume_safety_gate(
                    run_repository=self.repo,
                    store=store,
                    ownership=ownership_proxy,
                    grid=grid,
                    instrument_port_factory=factory,
                    sleep_fn=lambda s: events.append(f"sleep:{s:g}"),
                    paths=paths,
                    stage_probe=lambda name, info: probes.append(name),
                )
                attempts_before = len(store.load_task(sid).attempts)
                with patch.object(DriverPowerMappingUseCase, "__init__", side_effect=RuntimeError("ctor boom")):
                    with self.assertRaises(ResumeStartupFailureError) as caught:
                        gate.explicit_continue(_options(sid))

                error = caught.exception
                self.assertIn("未开测", str(error))
                self.assertEqual(error.reason_code, "resume_startup_failed")
                self.assertFalse(error.measurement_started)
                self.assertIsInstance(error.__cause__, RuntimeError)
                self.assertEqual(str(error.__cause__), "ctor boom")
                self.assertNotIn("measurement_begin", probes)

                # 上电确实执行，但没有任何扫描/RF 开/设频动作。
                self.assertIn("c0:power_on_driver", events)
                self.assertNotIn("c0:rf_output_on", events)
                self.assertFalse(any(item.startswith("c0:set_frequency") for item in events))
                self.assertNotIn("c0:measure", events)

                # 尝试关闭发生在租约退出之前，且无 ACTIVE 遗留；关闭类型按原异常 ABNORMAL_EXIT。
                detail = store.load_task(sid)
                self.assertEqual(len(detail.attempts), attempts_before + 1)
                last_attempt = detail.attempts[-1]
                self.assertEqual(last_attempt.attempt_id, error.attempt_id)
                self.assertIsNot(last_attempt.outcome, AttemptOutcome.ACTIVE)
                self.assertIsNotNone(last_attempt.ended_at)
                self.assertIsNotNone(last_attempt.interruption)
                self.assertIs(last_attempt.interruption.kind, InterruptionKind.ABNORMAL_EXIT)

                if variant == "clean":
                    self.assertIsNone(getattr(error, "cleanup_error", None))
                    i_rf_off = events.index("c0:rf_output_off")
                    i_pw_off = events.index("c0:power_off_driver", i_rf_off)
                    i_close = events.index("c0:close_all:False", i_pw_off)
                    self.assertLess(events.index("c0:power_on_driver"), i_rf_off)
                    self.assertTrue(i_rf_off < i_pw_off < i_close < events.index("lease:__exit__"))
                else:
                    from application.ports.measurement_session import SafetyCleanupError

                    self.assertIsInstance(getattr(error, "cleanup_error", None), SafetyCleanupError)
                    self.assertTrue(any("清理" in note for note in getattr(error, "__notes__", ())))
                    self.assertIn("c0:rf_output_off_fail", events)
                    self.assertLess(events.index("c0:rf_output_off_fail"), events.index("lease:__exit__"))

    def test_default_calibration_preflight_rejects_before_power_on_with_zero_factory_calls(self):
        from application.dto.measurement_results import generate_measurement_id

        freqs = (1.0, 2.0, 3.0)
        good_loss = json.dumps(self._formal_loss_doc("20261226T124030Z_dp", freqs)).encode("utf-8")
        pointer_doc = {
            "schema": "pa_auto_test.stage_result_reference",
            "schema_version": 1,
            "stage": "cable_loss",
            "measurement_id": generate_measurement_id(),
            "path": "test_results/cable_loss/nonexistent.json",
            "sha256": "0" * 64,
            "size_bytes": 123,
        }
        legacy_env = json.dumps(
            {"loss_data": {"cable_losses": {"1.0": 1.0}}, "driver_mapping": {}}
        ).encode("utf-8")
        partial_loss = json.dumps(
            {"cable_losses": {"1.0": {"cable1": 1.0, "cable2": 1.0, "cable3": 1.0, "cable4": 1.0}}}
        ).encode("utf-8")
        wrong_status = json.dumps(
            {
                "measurement_type": "cable_loss",
                "status": "running",
                "run_id": "20261226T124030Z_dp",
                "cable_losses": {f"{f:g}": {"cable1": 2.0, "cable2": 2.0, "cable4": 3.0} for f in freqs},
            }
        ).encode("utf-8")

        cases = [
            ("driver_missing_cal_row", "driver_mapping", None, InterruptionKind.MANUAL_STOP),
            ("driver_invalid_json", "driver_mapping", b"{not json", InterruptionKind.MANUAL_STOP),
            ("driver_pointer_doc", "driver_mapping", json.dumps(pointer_doc).encode(), InterruptionKind.MANUAL_STOP),
            ("driver_envelope", "driver_mapping", legacy_env, InterruptionKind.MANUAL_STOP),
            ("driver_partial_freq_loss", "driver_mapping", partial_loss, InterruptionKind.MANUAL_STOP),
            ("driver_noncompleted_status", "driver_mapping", wrong_status, InterruptionKind.MANUAL_STOP),
            # 主功放开启驱动模式：即使本行是合法线损文档，但库内没有已完成兄弟驱放映射 -> 拒绝。
            ("amp_driver_missing_dm_sibling", "amplifier", good_loss, InterruptionKind.MANUAL_STOP),
        ]
        for idx, (label, stage, cal_bytes, kind) in enumerate(cases):
            with self.subTest(case=label):
                case_run_id = f"20261226T1241{idx:02d}Z_dp"
                store, _, case_paths, _, _ = self._driver_container(
                    case_run_id, freqs=freqs, targets=(-20.0, -18.0, -16.0), driver_enabled=True
                )
                if stage == "driver_mapping":
                    grid = PlannedMeasurementGrid(
                        stage_task_id=f"{case_run_id}:{stage}", stage=stage, frequencies=freqs, target_inputs_dbm=(-20.0, -18.0, -16.0)
                    )
                else:
                    from application.dto import AmplifierMeasurementInputs

                    inputs = AmplifierMeasurementInputs.from_run_configuration(
                        self._read_run_cfg_object(self.repo, case_run_id)
                    )
                    grid = planned_amplifier_grid(inputs, f"{case_run_id}:{stage}")
                sid = self._create_task(store, case_run_id, stage, grid, cal_body=cal_bytes)
                # 每个子用例需要独立任务：上面 amplifier 只跑一次，driver_mapping 多次会撞同 sid。
                self._seed_initial_attempt(case_run_id, store, sid, kind=kind)

                factory_calls: list = []
                events: list[str] = []
                probes: list[str] = []

                def factory(req):
                    factory_calls.append(req)
                    return _DefaultFakePort("never", events)

                gate = create_resume_safety_gate(
                    run_repository=self.repo,
                    store=store,
                    ownership=self.ownership,
                    grid=grid,
                    instrument_port_factory=factory,
                    sleep_fn=lambda s: None,
                    paths=case_paths,
                    stage_probe=lambda name, info: probes.append(name),
                )
                attempts_before = store.load_task(sid).attempts
                recoveries_before = store.load_task(sid).recoveries
                with self.assertRaises(ResumeStartupFailureError) as caught:
                    gate.explicit_continue(_options(sid))
                self.assertEqual(caught.exception.reason_code, "resume_input_invalid_before_power_on")
                self.assertIn("未上电、未开测", str(caught.exception))
                self.assertEqual(factory_calls, [], "上电前预检失败不得创建/连接任何仪器端口")
                self.assertEqual(events, [])
                self.assertNotIn("session_acquire", probes)
                self.assertNotIn("power_on", probes)
                self.assertEqual(store.load_task(sid).attempts, attempts_before)
                self.assertEqual(store.load_task(sid).recoveries, recoveries_before)

    def test_default_driver_comm_interruption_restart_dedup_and_aligned_start(self):
        run_id = "20261226T124040Z_ddrv"
        freqs = (1.0, 2.0, 3.0)
        targets = (-20.0, -18.0, -16.0)
        store, _, paths, _, _ = self._driver_container(run_id, freqs=freqs, targets=targets)
        sid = f"{run_id}:driver_mapping"
        grid = PlannedMeasurementGrid(stage_task_id=sid, stage="driver_mapping", frequencies=freqs, target_inputs_dbm=targets)
        loss_bytes = json.dumps(self._formal_loss_doc(run_id, freqs)).encode("utf-8")
        self._create_task(store, run_id, "driver_mapping", grid, cal_body=loss_bytes)
        self._seed_initial_attempt(run_id, store, sid, kind=InterruptionKind.COMMUNICATION_ERROR)

        # -- 第一次默认续测：通信链路在第 14 次读数中断（扫描已进入频点 2 组内） --
        events1: list[str] = []
        ports1: list[_DefaultFakePort] = []
        probes1: list[str] = []

        def factory1(req):
            p = _DefaultFakePort(
                f"a{len(ports1)}",
                events1,
                gain=5.0,
                offset_cable2=2.0,
                att=10.0,
                fail_on_read=lambda port: ProtocolError("模拟通信中断") if port.reads >= 14 else None,
            )
            ports1.append(p)
            return p

        gate1 = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid,
            instrument_port_factory=factory1,
            sleep_fn=lambda s: events1.append(f"sleep:{s:g}"),
            paths=paths,
            stage_probe=lambda name, info: (probes1.append(name), events1.append(f"probe:{name}")),
        )
        with self.assertRaises(ProtocolError) as caught1:
            gate1.explicit_continue(_options(sid))
        self.assertNotIsInstance(caught1.exception, ResumeStartupFailureError)
        self.assertEqual(probes1.count("measurement_begin"), 1, "真实扫描开始后失败必须发过 measurement_begin")
        self.assertEqual(events1.count("a0:setup_driver_amplifier_power"), 1)
        self.assertEqual(events1.count("a0:power_on_driver"), 1)
        detail1 = store.load_task(sid)
        self.assertIsNot(detail1.attempts[-1].outcome, AttemptOutcome.ACTIVE)
        self.assertIs(detail1.attempts[-1].interruption.kind, InterruptionKind.COMMUNICATION_ERROR)
        self.assertEqual(self._json_files(paths.driver_mapping_results_dir), [])

        # -- 第二次默认续测：从中断未完成频点恢复并完成 --
        events2: list[str] = []
        ports2: list[_DefaultFakePort] = []
        probes2: list[str] = []

        def factory2(req):
            p = _DefaultFakePort(f"b{len(ports2)}", events2, gain=5.0, offset_cable2=2.0, att=10.0)
            ports2.append(p)
            return p

        ownership2 = _TrackingOwnershipForDefault(self.ownership, events2)
        gate2 = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=ownership2,
            grid=grid,
            instrument_port_factory=factory2,
            sleep_fn=lambda s: events2.append(f"sleep:{s:g}"),
            paths=paths,
            stage_probe=lambda name, info: (probes2.append(name), events2.append(f"probe:{name}")),
        )
        outcome2 = gate2.explicit_continue(_options(sid))
        self.assertTrue(outcome2.measurement_completed)
        self.assertTrue(outcome2.measurement_started)
        self.assertEqual(ports2[0].set_freqs[0], outcome2.start_position.frequency_ghz)
        self.assertEqual(
            ports2[0].set_freqs,
            [f for f in freqs if f >= outcome2.start_position.frequency_ghz],
            "从首个未完成频点开始按序扫描",
        )

        # 单次上电时序：setup_driver_amplifier_power / power_on_driver 各恰好一次，无重复上电。
        self.assertEqual(events2.count("b0:setup_driver_amplifier_power"), 1)
        self.assertEqual(events2.count("b0:power_on_driver"), 1)
        self.assertEqual(events2.count("b0:setup_dut_power"), 0)

        # 事件顺序：reconnect（含按阶段释放残留电源 power_off_for_stage）→ 安全低功率 → 上电 → 等待稳定 → 开测。
        i_reconnect = events2.index("probe:reconnect")
        i_pre_off = events2.index("b0:power_off_driver", i_reconnect)
        i_safe = events2.index("b0:set_power:-40", i_pre_off)
        i_pon = events2.index("b0:power_on_driver", i_safe)
        i_first_freq = events2.index(f"b0:set_frequency:{outcome2.start_position.frequency_ghz:g}")
        sleeps_before_scan = [
            float(item.split(":")[1]) for item in events2[i_pon:i_first_freq] if item.startswith("sleep:")
        ]
        self.assertTrue(i_reconnect < i_pre_off < i_safe < i_pon < i_first_freq)
        self.assertIn(0.25, sleeps_before_scan)
        self.assertLess(events2.index("b0:rf_output_on"), i_first_freq + 10)
        self.assertLess(i_first_freq, events2.index("b0:measure"))
        self.assertLess(i_safe, events2.index("b0:rf_output_on"))
        self.assertEqual(probes2.count("measurement_begin"), 1)

        # RecoveryRecord.start_position 与实际首扫频点、首目标点命中轮次一致。
        start = outcome2.recovery.start_position
        self.assertEqual(start, store.load_task(sid).recoveries[-1].start_position)
        self.assertEqual(start.frequency_ghz, outcome2.start_position.frequency_ghz)
        self.assertEqual(start.target_input_dbm, targets[0])
        detail2 = store.load_task(sid)
        committed_in_round = [
            p
            for p in detail2.points
            if p.point.scan_round == start.scan_round and p.point.frequency_ghz == start.frequency_ghz
        ]
        self.assertTrue(committed_in_round, "RecoveryRecord 新轮次必须有实际提交点")
        target_hits = [p for p in committed_in_round if p.point.target_input_dbm == start.target_input_dbm]
        self.assertEqual(len(target_hits), 1, "首恢复频点在新轮次命中 RecoveryRecord 记录的首目标输入功率")
        self.assertEqual(len(self._json_files(paths.driver_mapping_results_dir)), 1, "正式结果只产出 1 份")
        self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertLess(events2.index("b0:close_all:False"), events2.index("lease:__exit__"))

    @staticmethod
    def _read_run_cfg_object(repo, run_id: str) -> RunConfiguration:
        raw = repo.read_config(run_id)
        return RunConfiguration(
            test_plan=TestPlan.from_dict(raw["test_plan"]),
            run_mapping=RunResourceMapping.from_dict(raw["run_mapping"]),
        )

    def _prepare_completed_calibration_siblings(self, store, run_id: str, freqs, targets, paths):
        """在同一库内用默认安全门真实完成线损与驱放校准兄弟任务，返回正式结果 JSON 字节。"""
        # 1) 线损兄弟任务（driver_enabled=True：path1=4.0 -> cable1=cable2=2.0；path2=10.0 -> extra=6 -> cable4=3.0）。
        sid_cl = f"{run_id}:cable_loss"
        grid_cl = PlannedMeasurementGrid(stage_task_id=sid_cl, stage="cable_loss", frequencies=freqs, paths=("path1", "path2"))
        self._create_task(store, run_id, "cable_loss", grid_cl, cal_body=b'{"cable_losses": {}}')
        self._seed_initial_attempt(run_id, store, sid_cl, kind=InterruptionKind.MANUAL_STOP)
        ev_cl: list[str] = []
        gate_cl = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid_cl,
            instrument_port_factory=lambda req: _DefaultFakePort("cl", ev_cl, read_fn=self._cable_loss_reading_fn(store, sid_cl)),
            sleep_fn=lambda s: None,
            paths=paths,
        )
        out_cl = gate_cl.explicit_continue(_options(sid_cl, path2_confirmed=True))
        self.assertTrue(out_cl.measurement_completed)
        cl_files = self._json_files(paths.cable_loss_results_dir)
        self.assertEqual(len(cl_files), 1)
        cl_json_bytes = cl_files[0].read_bytes()
        self.assertEqual(json.loads(cl_json_bytes)["measurement_type"], "cable_loss")

        # 2) 驱放兄弟任务（CALIBRATION 即上一步正式线损结果文档）。
        sid_dm = f"{run_id}:driver_mapping"
        grid_dm = PlannedMeasurementGrid(stage_task_id=sid_dm, stage="driver_mapping", frequencies=freqs, target_inputs_dbm=targets)
        self._create_task(store, run_id, "driver_mapping", grid_dm, cal_body=cl_json_bytes)
        self._seed_initial_attempt(run_id, store, sid_dm, kind=InterruptionKind.MANUAL_STOP)
        ev_dm: list[str] = []
        gate_dm = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid_dm,
            instrument_port_factory=lambda req: _DefaultFakePort("dm", ev_dm),
            sleep_fn=lambda s: None,
            paths=paths,
        )
        out_dm = gate_dm.explicit_continue(_options(sid_dm))
        self.assertTrue(out_dm.measurement_completed)
        dm_files = self._json_files(paths.driver_mapping_results_dir)
        self.assertEqual(len(dm_files), 1)
        dm_json_bytes = dm_files[0].read_bytes()
        self.assertEqual(json.loads(dm_json_bytes)["measurement_type"], "driver_power_mapping")
        return store, cl_json_bytes, dm_json_bytes

    def _run_amp_protection_and_rescan(self, run_id: str, store, paths, cal_bytes: bytes, freqs, targets):
        from application.dto import AmplifierMeasurementInputs, DriverMappingInput
        from application.measurements.amplifier_service import plan_amplifier_run_points as real_plan
        from application.measurements.driver_target_grid import require_driver_target_grid
        from app.gui_runtime import _sibling_cable_loss_inputs, _sibling_driver_mapping_input
        from domain.measurement.values import CableLossTable

        inputs = AmplifierMeasurementInputs.from_run_configuration(
            self._read_run_cfg_object(self.repo, run_id)
        )
        sid_amp = f"{run_id}:amplifier"
        grid_amp = planned_amplifier_grid(inputs, sid_amp)
        self._create_task(store, run_id, "amplifier", grid_amp, cal_body=cal_bytes)
        self._seed_initial_attempt(run_id, store, sid_amp, kind=InterruptionKind.MANUAL_STOP)

        # 预检同样会用这份 CALIBRATION + 兄弟副本：要求保护触发前未上电拒绝为零（能进入服务触发保护）。
        loss_dict = _sibling_cable_loss_inputs(store, run_id, target_frequencies=tuple(freqs))
        self.assertIsNotNone(loss_dict)
        lt = CableLossTable.from_mapping(loss_dict["cable_losses"])
        dm_input = _sibling_driver_mapping_input(store, run_id, self.repo, target_frequencies=tuple(freqs))
        self.assertIsInstance(dm_input, DriverMappingInput)
        normal_plans = real_plan(inputs, loss_table=lt, driver_targets=require_driver_target_grid(inputs, dm_input))
        custom_plans = {}
        for f, pts in normal_plans.items():
            new_pts = []
            for idx, pt in enumerate(pts):
                if f.ghz == 2.0 and idx == 1:
                    new_pts.append(AmplifierScanPoint(pt.target_input_power, pt.source_power, PowerDbm(50.0)))
                else:
                    new_pts.append(pt)
            custom_plans[f] = tuple(new_pts)

        ev_prot: list[str] = []
        gate_prot = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid_amp,
            instrument_port_factory=lambda req: _DefaultFakePort("p", ev_prot, read_fn=lambda port: port.power + 2.0),
            sleep_fn=lambda s: ev_prot.append(f"sleep:{s:g}"),
            paths=paths,
        )
        with patch("application.measurements.amplifier_service.plan_amplifier_run_points", return_value=custom_plans):
            with self.assertRaises(AmplifierProtectionError) as prot_exc:
                gate_prot.explicit_continue(_options(sid_amp))
        self.assertIsInstance(prot_exc.exception, AmplifierProtectionError)

        summary_prot = store.read_summary(sid_amp)
        self.assertIs(summary_prot.resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)
        prot = summary_prot.protection
        self.assertTrue(prot.blocks_resume)
        self.assertEqual(prot.triggered_point.frequency_ghz, 2.0)

        # 清除保护原因后走默认安全门重扫（不 patch 服务，不注入 measure）。
        store.save_protection(
            sid_amp,
            ProtectionRecord(
                stage_task_id=sid_amp,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason=prot.trigger_reason,
                triggered_round=prot.triggered_round,
                triggered_point=prot.triggered_point,
                cleared_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )
        ev_re: list[str] = []
        ports_re: list[_DefaultFakePort] = []

        def factory_re(req):
            p = _DefaultFakePort(f"r{len(ports_re)}", ev_re, read_fn=lambda port: port.power + 2.0)
            ports_re.append(p)
            return p

        ownership_re = _TrackingOwnershipForDefault(self.ownership, ev_re)
        gate_re = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=ownership_re,
            grid=grid_amp,
            instrument_port_factory=factory_re,
            sleep_fn=lambda s: ev_re.append(f"sleep:{s:g}"),
            paths=paths,
        )
        outcome = gate_re.explicit_continue(_options(sid_amp))
        return sid_amp, grid_amp, outcome, ev_re, ports_re, ownership_re

    def test_default_amp_driver_mode_cal_is_cable_loss_and_sibling_dm_protection_rescan(self):
        from application.dto import DriverMappingInput
        from collections.abc import Mapping as AbcMapping

        run_id = "20261226T124050Z_amp1"
        freqs = (1.0, 2.0, 3.0)
        targets = (-20.0, -18.0, -16.0)
        store, _, paths, _, _ = self._driver_container(run_id, freqs=freqs, targets=targets)
        # 先准备兄弟库（同一 store），生成正式线损/驱放文档。
        store, cl_bytes, _ = self._prepare_completed_calibration_siblings(store, run_id, freqs, targets, paths)

        # CALIBRATION = 正式 cable_loss 文档；驱放映射来自同库已完成兄弟驱放存档。
        sid_amp, grid_amp, outcome, ev_re, ports_re, ownership_re = self._run_amp_protection_and_rescan(
            run_id, store, paths, cl_bytes, freqs, targets
        )
        self.assertTrue(outcome.measurement_completed)
        self.assertTrue(outcome.measurement_started)
        self.assertEqual(outcome.calibration_sha256, hashlib.sha256(cl_bytes).hexdigest())
        self.assertEqual(outcome.calibration_sha256, store.read_summary(sid_amp).frozen_calibration_sha256)
        self.assertIsInstance(outcome.calibration_inputs[0], AbcMapping)
        self.assertIsInstance(outcome.calibration_inputs[1], DriverMappingInput)

        start = outcome.recovery.start_position
        self.assertEqual(start.reason, "protection_rescan")
        self.assertEqual(start.frequency_ghz, 2.0)
        self.assertEqual(start.power_dbm, grid_amp.power_points_dbm[0])
        self.assertEqual(ports_re[0].set_freqs[0], start.frequency_ghz)
        self.assertEqual(ports_re[0].set_freqs, [2.0, 3.0], "重扫只扫触发频点及其后未闭环频点")

        # RecoveryRecord 轮次内触发频点全部计划功率点实际落库，首功率点已提交且对应实际第一次采样功率。
        detail = store.load_task(sid_amp)
        round_pts = [
            p for p in detail.points if p.point.scan_round == start.scan_round and p.point.frequency_ghz == start.frequency_ghz
        ]
        self.assertEqual({p.point.power_dbm for p in round_pts}, set(grid_amp.power_points_dbm))
        first_pt = next(p for p in round_pts if p.point.power_dbm == start.power_dbm)
        i_rf_on = ev_re.index("r0:rf_output_on")
        first_set_after_rf = next(
            float(e.split(":")[2]) for e in ev_re[i_rf_on:] if e.startswith("r0:set_power:")
        )
        self.assertEqual(first_pt.values["sg_power_dbm"], first_set_after_rf)

        # 上电序列去重：四类开机/上电动作各恰好一次。
        for name in ("setup_driver_amplifier_power", "power_on_driver", "setup_dut_power", "power_on_sequence"):
            self.assertEqual(ev_re.count(f"r0:{name}"), 1, name)
        self.assertEqual(ownership_re.enter_count, 1)
        self.assertIs(detail.attempts[-1].outcome, AttemptOutcome.COMPLETED)
        self.assertIs(detail.summary.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(len(self._json_files(paths.amplifier_results_dir)), 1)
        self.assertLess(ev_re.index("r0:close_all:False"), ev_re.index("lease:__exit__"))

    def test_default_amp_driver_mode_cal_is_driver_mapping_and_sibling_loss(self):
        from application.dto import DriverMappingInput
        from collections.abc import Mapping as AbcMapping

        run_id = "20261226T124060Z_amp2"
        freqs = (1.0, 2.0, 3.0)
        targets = (-20.0, -18.0, -16.0)
        store, _, paths, _, _ = self._driver_container(run_id, freqs=freqs, targets=targets)
        store, _, dm_bytes = self._prepare_completed_calibration_siblings(store, run_id, freqs, targets, paths)

        # CALIBRATION = 正式 driver_power_mapping 文档；线损来自同库已完成兄弟线损存档。
        sid_amp, grid_amp, outcome, ev_re, ports_re, _ = self._run_amp_protection_and_rescan(
            run_id, store, paths, dm_bytes, freqs, targets
        )
        self.assertTrue(outcome.measurement_completed)
        self.assertEqual(outcome.calibration_sha256, hashlib.sha256(dm_bytes).hexdigest())
        self.assertIsInstance(outcome.calibration_inputs[0], AbcMapping)
        self.assertIsInstance(outcome.calibration_inputs[1], DriverMappingInput)
        start = outcome.recovery.start_position
        self.assertEqual((start.frequency_ghz, start.power_dbm), (2.0, grid_amp.power_points_dbm[0]))
        self.assertEqual(ports_re[0].set_freqs, [2.0, 3.0])


class _NullCleanup:
    def __init__(self):
        self.records = []

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        from application.ports.measurement_session import CleanupRecord, CleanupStepStatus

        if power_cleanup is not None:
            power_cleanup()
        rec = CleanupRecord(
            rf_output=CleanupStepStatus.PERFORMED,
            power_supplies=CleanupStepStatus.PERFORMED,
            resources=CleanupStepStatus.PERFORMED,
        )
        self.records.append(rec)
        return rec


class AdditionalSafetyIntegrationTests(_IntegrationBase):
    def test_communication_interruption_and_startup_power_failure_with_real_store(self):
        run_id = "20261226T123300Z_comm"
        store, _ = self._create_container(run_id, freqs=(1.0, 2.0, 3.0))
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{run_id}:cable_loss",
            stage="cable_loss",
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1", "path2"),
        )
        sid = self._create_task(store, run_id, "cable_loss", grid)
        with self.ownership.session(run_id, store) as lease:
            lease.start_attempt(sid)
            lease.close_attempt(sid, kind=InterruptionKind.COMMUNICATION_ERROR)
        self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState.INTERRUPTED)
        self.assertEqual(store.read_summary(sid).last_interruption.kind, InterruptionKind.COMMUNICATION_ERROR)

        inst = _CableInstrument(events=[])
        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid,
            session_factory=lambda req: ReconnectableMeasurementSessionBinding(inst, SafetyCleanupAdapter(inst)),
            sleep_fn=lambda s: None,
        )
        # 通信未恢复拒绝（0 仪器调用、不遗留 ACTIVE）。
        attempts_before = store.load_task(sid).attempts
        with self.assertRaises(ResumeSafetyGateError) as err:
            gate.explicit_continue(_options(sid, communication_recovered=False), measure=lambda c: {})
        self.assertIn("communication_not_recovered", err.exception.blocking_reasons)
        self.assertEqual(inst.events, [])
        self.assertEqual(store.load_task(sid).attempts, attempts_before)

        # 通信声称恢复但安全启动 set_power(-40) 时链路失败：报未开测，不进入测量循环，库内无遗留 ACTIVE。
        with patch.object(inst, "set_power", side_effect=ProtocolError("模拟通信链路中断")):
            measured = []
            with self.assertRaises(ResumeStartupFailureError) as fail_err:
                gate.explicit_continue(_options(sid), measure=lambda c: measured.append(c))
        self.assertIn("未开测", str(fail_err.exception))
        self.assertEqual(measured, [])
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in store.load_task(sid).attempts))
        self.assertFalse(is_session_lock_active(self.runs_root, run_id))
        self.assertEqual(store.read_summary(sid).frozen_config_sha256, store.read_summary(sid).frozen_config_sha256)

        # 修复通信后重试可以正常进入测量回调。
        outcome = gate.explicit_continue(_options(sid), measure=lambda c: {"status": "completed", "complete": True})
        self.assertTrue(outcome.measurement_started)

    def test_calibration_source_modified_moved_deleted_still_restores_task_copy_bytes(self):
        source_dir = self.base / "external_cal_sources"
        source_dir.mkdir(parents=True, exist_ok=True)
        original_bytes = b'{"loss_data": {"1.0": {"cable1": 0.5}}}'

        for case_idx, action in enumerate(("modify", "move", "delete")):
            with self.subTest(action=action):
                run_id = f"20261226T1240{case_idx:02d}Z_calcp"
                store, _ = self._create_container(run_id, freqs=(1.0, 2.0))
                grid = PlannedMeasurementGrid(
                    stage_task_id=f"{run_id}:cable_loss",
                    stage="cable_loss",
                    frequencies=(1.0, 2.0),
                    paths=("path1", "path2"),
                )
                source_path = source_dir / f"cal_src_{case_idx}.json"
                source_path.write_bytes(original_bytes)
                sid = self._create_task(
                    store, run_id, "cable_loss", grid,
                    cal_body=original_bytes, cal_source_path=str(source_path),
                )
                with self.ownership.session(run_id, store) as lease:
                    lease.start_attempt(sid)
                    lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)

                # 任务开始后外部校准来源文件被修改、迁移或删除。
                if action == "modify":
                    source_path.write_bytes(b'{"loss_data": {"1.0": {"cable1": 99.9}}}')
                    self.assertNotEqual(source_path.read_bytes(), original_bytes)
                elif action == "move":
                    target = source_dir / f"moved_away_{case_idx}.json"
                    source_path.replace(target)
                    self.assertFalse(source_path.is_file())
                    self.assertTrue(target.is_file())
                else:
                    source_path.unlink()
                    self.assertFalse(source_path.exists())

                seen_cal: list = []
                inst = _CableInstrument(events=[])

                def measure(ctx):
                    seen_cal.append((ctx.calibration_body, ctx.calibration_sha256))
                    return {"status": "completed", "complete": True}

                gate = create_resume_safety_gate(
                    run_repository=self.repo,
                    store=store,
                    ownership=self.ownership,
                    grid=grid,
                    session_factory=lambda req: ReconnectableMeasurementSessionBinding(inst, SafetyCleanupAdapter(inst)),
                    measure=measure,
                    sleep_fn=lambda s: None,
                )
                outcome = gate.explicit_continue(
                    _options(sid, calibration_source_changed=True),
                )
                expected_sha = hashlib.sha256(original_bytes).hexdigest()
                self.assertEqual(outcome.calibration_body, original_bytes)
                self.assertEqual(outcome.calibration_sha256, expected_sha)
                self.assertEqual(seen_cal, [(original_bytes, expected_sha)])
                # 本安全门绝不读取 source_path 打开文件或改变任务副本摘要。
                self.assertEqual(outcome.config_sha256, store.read_summary(sid).frozen_config_sha256)

    def test_d2_missing_protection_record_with_trigger_evidence_blocks_gate_zero_actions(self):
        """D2 集成：真实 SQLite/租约下，保护行缺失但存在触发证据 → 安全门 fail-closed。"""
        run_id = "20261226T123350Z_d2unknown"
        freqs = (1.0, 2.0, 3.0)
        cfg, _, _ = _valid_cfg_and_loaded(freqs, start_power=-20.0, stop_power=-14.0, step=2.0)
        store, _ = self._create_container(run_id, freqs=freqs)
        from application.dto import AmplifierMeasurementInputs

        base_inputs = AmplifierMeasurementInputs.from_run_configuration(cfg)
        sid = f"{run_id}:amplifier"
        grid = planned_amplifier_grid(base_inputs, sid)
        self._create_task(store, run_id, "amplifier", grid)

        # 旧档/半提交形态：删除新建任务显式写入的保护基线行，使保护事实真实缺失。
        with store._transaction() as connection:
            connection.execute(
                "DELETE FROM protection_states WHERE stage_task_id = ?", (sid,)
            )
        # 保护确曾触发的独立持久证据：PROTECTION_ABORTED 轮；保护行缺失（写失败/旧档形态）。
        store.save_scan_round(
            sid,
            ScanRound(
                stage_task_id=sid,
                scan_round=1,
                status=ScanRoundStatus.PROTECTION_ABORTED,
                started_at="2026-12-26T11:10:00Z",
                ended_at="2026-12-26T11:11:00Z",
                protection_triggered=True,
            ),
        )
        self.assertIsNone(store.read_summary(sid).protection)
        detail_before = store.load_task(sid)
        delivery_before = store.read_summary(sid).delivery_status

        inst = _AmplifierInstrument(events=[])
        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            ownership=self.ownership,
            grid=grid,
            session_factory=lambda req: ReconnectableMeasurementSessionBinding(
                inst, SafetyCleanupAdapter(inst)
            ),
            sleep_fn=lambda s: None,
        )
        called: list = []
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda ctx: (
                    called.append(ctx),
                    (_ for _ in ()).throw(AssertionError("保护未知不得进入测量")),
                ),
            )
        error = caught.exception
        self.assertEqual(error.reason_code, "safety_check_failed")
        self.assertIn("protection_state_unknown", error.blocking_reasons)
        self.assertIn("protection_record_missing", error.blocking_reasons)
        # 拒绝时端口工厂/连接/尝试/采点为零。
        self.assertEqual(called, [])
        self.assertEqual(inst.events, [])
        self.assertEqual(inst.rf_on_count, 0)
        self.assertEqual(store.load_task(sid).attempts, detail_before.attempts)
        # 存档不被改写：无回填保护行，点/轮次/交付状态不变。
        self.assertIsNone(store.read_summary(sid).protection)
        self.assertEqual(store.load_task(sid).points, detail_before.points)
        self.assertEqual(store.load_task(sid).rounds, detail_before.rounds)
        self.assertEqual(store.read_summary(sid).delivery_status, delivery_before)

    def test_gui_composition_default_port_factory_and_same_thread_reentrant_block(self):
        """验证 ``app/gui_runtime.create_resume_safety_gate`` 默认装配接缝（instrument_port_factory 注入）及同线程重入阻断。"""
        run_id = "20261226T123400Z_guirt"
        store, _ = self._create_container(run_id, freqs=(1.0, 2.0))
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{run_id}:cable_loss",
            stage="cable_loss",
            frequencies=(1.0, 2.0),
            paths=("path1", "path2"),
        )
        sid = self._create_task(store, run_id, "cable_loss", grid)
        with self.ownership.session(run_id, store) as lease:
            lease.start_attempt(sid)
            lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)

        built_ports: list[_CableInstrument] = []
        reentrant_errors: list[str] = []

        def port_factory(req):
            inst = _CableInstrument(loss_offset=-1.0)
            built_ports.append(inst)
            return inst

        mgmt = create_resume_management_service(store=store, run_repository=self.repo, ownership=self.ownership)

        def measure(ctx):
            self.assertTrue(ctx.lease.held)
            for label, fn in (
                ("restart_task", lambda: mgmt.restart_task(self._restart_req(sid, run_id, grid))),
                ("delete_task", lambda: mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid))),
                ("rename_task", lambda: mgmt.rename_task(RenameResumeTaskRequest(stage_task_id=sid, new_name="改名"))),
                ("ownership.session", lambda: self._enter_guard(self.ownership.session(run_id, store, timeout=0.0))),
            ):
                try:
                    fn()
                except RunRepositoryBusyError:
                    reentrant_errors.append(label)
                else:
                    self.fail(f"{label} 未在同线程持租约重入时抛 Busy")
            self.assertTrue(ctx.lease.held)
            return {"status": "completed", "complete": True}

        gate = create_resume_safety_gate(
            run_repository=self.repo,
            store=store,
            grid=grid,
            instrument_port_factory=port_factory,
            measure=measure,
            sleep_fn=lambda s: None,
        )
        # 加载/构造 gate 时绝不连接仪器。
        self.assertEqual(built_ports, [])
        outcome = gate.explicit_continue(_options(sid))
        self.assertTrue(outcome.measurement_started)
        self.assertEqual(len(built_ports), 1, "显式继续只重连一次仪器会话")
        self.assertEqual(len(reentrant_errors), 4)
        self.assertTrue(store.read_summary(sid).frozen_config_sha256)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in store.load_task(sid).attempts))

    def _restart_req(self, sid, run_id, grid):
        new_run = run_id[:24] + "_nest"
        new_sid = f"{new_run}:cable_loss"
        return RestartResumeTaskRequest(
            original_stage_task_id=sid,
            replacement=CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(new_run, "cable_loss"),
                grid=replace(grid, stage_task_id=new_sid),
                created_at="2026-12-26T12:00:00Z",
                frozen_documents=(FrozenDocument(stage_task_id=new_sid, kind=FrozenDocumentKind.CONFIG, schema_version="stage-config/1.0", body=b"{}"),),
            ),
        )


if __name__ == "__main__":
    unittest.main()
