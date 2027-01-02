"""S2.3 驱放映射逐点探测、目标命中、整频点完成与续测边界测试。

离线仿真仪器 + 真实 ``SqliteResumeStore``（WAL/FULL 生产策略），全部临时库位于
``tempfile.TemporaryDirectory`` 下；不访问真实硬件，不触发断电测试，也不替代
正式验收命令。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto import DriverPowerMappingRequest
from application.dto.measurement_events import (
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
)
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.errors import MeasurementError
from application.measurements.driver_mapping import DriverPowerMappingUseCase
from application.measurements.driver_mapping_service import (
    DriverMappingError,
    DriverPowerMappingService,
)
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.measurement_session import CleanupRecord, CleanupStepStatus
from application.ports.resume_store import ResumeStoreError
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultReference,
)
from application.resume.checkpoint import PointCommitAdapter
from application.resume.safety_gate import ResumeSafetyGate, ResumeSafetyGateError
from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    CommittedPoint,
    CompletionMarkers,
    DeliveryFacts,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProtectionRecord,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
    build_stage_task_id,
    evaluate_measurement_completion,
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from tests.contract_doubles import RecordingStageRecorder
from tests.fakes import RecordingSafetyCleanup


RUN_ID = "20261225T020304Z_driver01"
OTHER_RUN_ID = "20261225T030405Z_other02"
CREATED_AT = "2026-12-25T02:03:04Z"
ROUND_ENDED = "2026-12-25T02:03:05Z"

C1_EVIDENCE_ENV = "AUTO_TEST_C1_EVIDENCE_DIR"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_C1_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_C1_FORBIDDEN_COMPONENTS = frozenset(
    {"runs", "test_results", "simulation_resume", "presentation"}
)


def _resolve_c1_evidence_directory() -> Path | None:
    """默认返回 None；仅在显式配置安全隔离目录时启用证据导出。"""
    raw = os.environ.get(C1_EVIDENCE_ENV)
    if raw is None:
        return None
    if not raw.strip():
        raise ValueError(f"{C1_EVIDENCE_ENV} 不能为空")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ValueError(
            f"{C1_EVIDENCE_ENV} 必须是绝对路径，拒绝相对路径: {raw!r}"
        )
    root = _REPO_ROOT.resolve()
    artifacts_lexical = root / "artifacts"
    artifacts_root = artifacts_lexical.resolve()
    if artifacts_lexical.is_symlink() or artifacts_root.is_symlink():
        raise ValueError("artifacts 证据根目录不得是符号链接")
    resolved = candidate.resolve(strict=False)
    try:
        relative_to_root = resolved.relative_to(root)
    except ValueError as error:
        raise ValueError(
            f"{C1_EVIDENCE_ENV} 必须位于仓库根内，拒绝越界路径: {resolved}"
        ) from error
    if not relative_to_root.parts:
        raise ValueError(f"{C1_EVIDENCE_ENV} 不能指向仓库根目录")
    if any(
        part in _C1_FORBIDDEN_COMPONENTS for part in relative_to_root.parts
    ):
        raise ValueError(
            f"{C1_EVIDENCE_ENV} 不得指向 UI/业务运行目录: {resolved}"
        )
    lexical = Path(os.path.abspath(raw))
    try:
        lexical_relative = lexical.relative_to(artifacts_lexical)
    except ValueError as error:
        raise ValueError(
            f"{C1_EVIDENCE_ENV} 必须位于 Git 忽略的 artifacts 隔离目录内: {resolved}"
        ) from error
    if not lexical_relative.parts:
        raise ValueError(f"{C1_EVIDENCE_ENV} 不能直接使用 artifacts 根目录")
    if any(part in _C1_FORBIDDEN_COMPONENTS for part in lexical_relative.parts):
        raise ValueError(
            f"{C1_EVIDENCE_ENV} 不得指向 UI/业务运行目录: {resolved}"
        )
    probe = artifacts_lexical
    for part in lexical_relative.parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(
                f"{C1_EVIDENCE_ENV} 路径不得包含符号链接组件: {probe}"
            )
    try:
        resolved.relative_to(artifacts_root)
    except ValueError as error:
        raise ValueError(
            f"{C1_EVIDENCE_ENV} 解析后越出 artifacts 隔离目录: {resolved}"
        ) from error
    if resolved == artifacts_root:
        raise ValueError(f"{C1_EVIDENCE_ENV} 不能直接使用 artifacts 根目录")
    if resolved.exists() and (resolved.is_symlink() or not resolved.is_dir()):
        raise ValueError(f"{C1_EVIDENCE_ENV} 目标必须是非链接目录: {resolved}")
    return resolved


def _c1_json_value(value):
    if isinstance(value, Enum):
        return _c1_json_value(value.value)
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, Mapping):
        return {
            str(key): _c1_json_value(item) for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_c1_json_value(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _c1_json_value(getattr(value, field.name))
            for field in fields(value)
        }
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _c1_json_value(to_dict())
    return repr(value)


def _c1_identity_snapshot(identity) -> dict:
    return {
        "logical_key": _c1_json_value(identity.logical_key),
        "stage_task_id": identity.stage_task_id,
        "measurement_type": identity.measurement_type,
        "scan_round": identity.scan_round,
        "frequency_ghz": identity.frequency_ghz,
        "path": identity.path,
        "target_input_dbm": identity.target_input_dbm,
        "power_dbm": identity.power_dbm,
        "kind": identity.kind,
        "source_power_dbm": identity.source_power_dbm,
    }


def _c1_point_snapshot(point_item) -> dict:
    return {
        "point": _c1_identity_snapshot(point_item.point),
        "values": _c1_json_value(dict(point_item.values)),
        "valid": point_item.valid,
        "complete": point_item.complete,
    }


def _c1_round_snapshot(round_item) -> dict:
    return {
        "scan_round": round_item.scan_round,
        "status": _c1_json_value(round_item.status),
        "started_at": round_item.started_at,
        "ended_at": round_item.ended_at,
        "protection_triggered": round_item.protection_triggered,
    }


def _c1_progress_snapshot(progress) -> dict | None:
    if progress is None:
        return None
    markers = progress.markers
    last_committed = None
    if progress.last_committed is not None:
        last = progress.last_committed
        last_committed = {
            "scan_round": last.scan_round,
            "valid_points": last.valid_points,
            "point": (
                None
                if last.point is None
                else _c1_identity_snapshot(last.point)
            ),
        }
    return {
        "scan_round": progress.scan_round,
        "planned_points_total": progress.planned_points_total,
        "committed_valid_points": progress.committed_valid_points,
        "valid_frequencies": _c1_json_value(progress.valid_frequencies),
        "last_committed": last_committed,
        "markers": {
            "scan_round": markers.scan_round,
            "completed_frequencies": _c1_json_value(
                markers.completed_frequencies
            ),
            "completed_target_points": _c1_json_value(
                markers.completed_target_points
            ),
        },
    }


def _c1_summary_snapshot(summary) -> dict | None:
    if summary is None:
        return None
    return {
        "stage_task_id": summary.stage_task_id,
        "delivery_status": _c1_json_value(summary.delivery_status),
        "resume_state": _c1_json_value(summary.resume_state),
        "progress": _c1_progress_snapshot(summary.progress),
        "requires_protection_clearance": summary.requires_protection_clearance,
    }


def _c1_archive_snapshot(detail, *, progress=None, summary=None) -> dict:
    formal_round = detail.formal_result_round
    return {
        "stage_task_id": detail.summary.stage_task_id,
        "delivery_status": _c1_json_value(detail.summary.delivery_status),
        "resume_state": _c1_json_value(detail.summary.resume_state),
        "formal_result_round": (
            None if formal_round is None else formal_round.scan_round
        ),
        "rounds": [
            _c1_round_snapshot(round_item) for round_item in detail.rounds
        ],
        "points": [
            _c1_point_snapshot(point_item) for point_item in detail.points
        ],
        "point_count": len(detail.points),
        "raw_point_count": sum(
            1
            for item in detail.points
            if item.point.kind == POINT_KIND_DRIVER_RAW
        ),
        "target_point_count": sum(
            1
            for item in detail.points
            if item.point.kind == POINT_KIND_TARGET
        ),
        "progress": _c1_progress_snapshot(progress),
        "summary": _c1_summary_snapshot(summary),
    }


class _C1EvidenceRecorder:
    """仅在 AUTO_TEST_C1_EVIDENCE_DIR 显式设置时写入隔离证据目录。"""

    def __init__(self, root: Path, case: str, *, test: str, scenario: dict):
        if not _C1_SAFE_NAME.fullmatch(case):
            raise ValueError(f"非法 C1 证据用例名: {case!r}")
        self.root = root
        self.case = case
        self.directory = root / case
        if self.directory.is_symlink():
            raise ValueError(f"C1 证据用例目录不得是符号链接: {self.directory}")
        if self.directory.exists() and not self.directory.is_dir():
            raise ValueError(f"C1 证据用例路径不是目录: {self.directory}")
        self.directory.mkdir(parents=True, exist_ok=True)
        if not self.directory.resolve().is_relative_to(root):
            raise ValueError(f"C1 证据用例目录越出隔离目标目录: {self.directory}")
        self._data = {
            "schema_version": "c1-evidence/1",
            "case": case,
            "test": test,
            "scenario": _c1_json_value(scenario),
            "sqlite_snapshots": {},
            "port_sequences": {},
            "archive_states": {},
            "publish_observations": [],
            "observations": [],
        }
        self._write()

    def _write(self) -> None:
        target = self.directory / "evidence.json"
        temporary = self.directory / "evidence.json.tmp"
        temporary.write_bytes(
            json.dumps(
                self._data,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ).encode("utf-8")
        )
        temporary.replace(target)

    def snapshot_database(self, label: str, db_path: Path | str) -> dict:
        if not _C1_SAFE_NAME.fullmatch(label):
            raise ValueError(f"非法 C1 证据快照标签: {label!r}")
        source_path = Path(db_path)
        if not source_path.is_file():
            raise FileNotFoundError(f"临时 SQLite 库不存在: {source_path.name}")
        destination = self.directory / f"{label}.sqlite3"
        temporary = self.directory / f".{label}.sqlite3.tmp"
        if destination.is_symlink() or temporary.is_symlink():
            raise ValueError("C1 证据快照目标不得是符号链接")
        if temporary.exists():
            temporary.unlink()
        source_uri = f"{source_path.resolve().as_uri()}?mode=ro"
        source_connection = sqlite3.connect(source_uri, uri=True)
        try:
            source_connection.execute("PRAGMA query_only = ON")
            destination_connection = sqlite3.connect(str(temporary))
            try:
                source_connection.backup(destination_connection)
            finally:
                destination_connection.close()
        finally:
            source_connection.close()
        temporary.replace(destination)
        payload = destination.read_bytes()
        metadata = {
            "file": destination.name,
            "source_name": source_path.name,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload),
        }
        self._data["sqlite_snapshots"][label] = metadata
        self._write()
        return metadata

    def record_ports(self, label: str, instrument) -> None:
        if not _C1_SAFE_NAME.fullmatch(label):
            raise ValueError(f"非法 C1 端口证据标签: {label!r}")
        measurements = _c1_json_value(instrument.measurements)
        self._data["port_sequences"][label] = {
            "operations": _c1_json_value(instrument.operations),
            "measurements": measurements,
            "first_measurement": (
                None if not measurements else measurements[0]
            ),
            "measured_frequencies": _c1_json_value(
                instrument.measured_frequencies
            ),
            "frequency_counts": {
                str(key): value
                for key, value in sorted(instrument.frequency_counts.items())
            },
            "rf_on_calls": instrument.rf_on_calls,
            "rf_off_calls": instrument.rf_off_calls,
            "driver_off_calls": instrument.driver_off_calls,
            "cleanup_calls": instrument.cleanup_calls,
        }
        self._write()

    def record_archive_state(
        self,
        label: str,
        *,
        detail,
        progress=None,
        summary=None,
    ) -> None:
        if not _C1_SAFE_NAME.fullmatch(label):
            raise ValueError(f"非法 C1 归档状态标签: {label!r}")
        self._data["archive_states"][label] = _c1_archive_snapshot(
            detail, progress=progress, summary=summary
        )
        self._write()

    def observe(self, step: str, **details) -> None:
        self._data["observations"].append(
            {
                "seq": len(self._data["observations"]) + 1,
                "step": step,
                "details": _c1_json_value(details),
            }
        )
        self._write()

    def observe_publish(self, step: str, **details) -> None:
        self._data["publish_observations"].append(
            {
                "seq": len(self._data["publish_observations"]) + 1,
                "step": step,
                "details": _c1_json_value(details),
            }
        )
        self._write()

    def observe_formal_result_round(self, step: str, store, sid: str) -> None:
        try:
            round_value = store.read_formal_result_round(sid)
        except ResumeStoreError as error:
            self.observe_publish(
                step,
                available=False,
                error_type=type(error).__name__,
                reason_code=getattr(error, "reason_code", None),
            )
        else:
            self.observe_publish(
                step,
                available=True,
                scan_round=round_value.scan_round,
                status=_c1_json_value(round_value.status),
                ended_at=round_value.ended_at,
            )


def _c1_evidence(case: str, *, test: str, scenario: dict):
    root = _resolve_c1_evidence_directory()
    if root is None:
        return None
    return _C1EvidenceRecorder(root, case, test=test, scenario=scenario)


class _RecordingInstrument:
    """可编排读数、记录动作并实现安全清理端口的仿真仪器。"""

    signal_gen = object()

    def __init__(self, response=None, *, on_measure=None):
        self.response = response or (lambda _frequency, source: source + 1.0)
        self.on_measure = on_measure
        self.operations: list[tuple] = []
        self.measurements: list[tuple[float, float, float]] = []
        self.measured_frequencies: list[float] = []
        self.frequency_counts: dict[float, int] = {}
        self.power = 0.0
        self.frequency = 1.0
        self.rf_on_calls = 0
        self.rf_off_calls = 0
        self.driver_off_calls = 0
        self.cleanup_calls = 0

    def setup_driver_amplifier_power(self):
        self.operations.append(("setup_driver",))

    def power_on_driver(self):
        self.operations.append(("power_on_driver",))

    def power_off_driver(self):
        self.driver_off_calls += 1
        self.operations.append(("power_off_driver",))

    def set_power(self, power):
        self.power = float(power)
        self.operations.append(("set_power", power))

    def set_frequency(self, frequency):
        self.frequency = float(frequency)
        self.operations.append(("set_frequency", frequency))

    def set_center_frequency(self, frequency):
        self.operations.append(("set_center_frequency", frequency))

    def set_span(self, span):
        self.operations.append(("set_span", span))

    def rf_output_on(self):
        self.rf_on_calls += 1
        self.operations.append(("rf_output_on",))

    def rf_output_off(self):
        self.rf_off_calls += 1
        self.operations.append(("rf_output_off",))

    def measure_power_with_average(self):
        self.measured_frequencies.append(self.frequency)
        self.frequency_counts[self.frequency] = (
            self.frequency_counts.get(self.frequency, 0) + 1
        )
        self.operations.append(("measure_power", self.frequency, self.power))
        if self.on_measure is not None:
            self.on_measure(self)
        output = float(self.response(self.frequency, self.power))
        self.measurements.append((self.frequency, self.power, output))
        # 仿真响应直接给出补偿后输出；服务加回 10 dB 衰减器补偿。
        return output - 10.0

    def close_all(self, close_rf=False):
        self.operations.append(("close_all", close_rf))
        return []

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        self.cleanup_calls += 1
        self.operations.append(("cleanup", release_resources))
        if power_cleanup is not None:
            power_cleanup()
        status = CleanupStepStatus.PERFORMED
        resources = status if release_resources else CleanupStepStatus.SKIPPED
        return CleanupRecord(status, status, resources)


class _EventSink:
    def __init__(self):
        self.events: list = []

    def publish(self, event):
        self.events.append(event)

    def of_type(self, event_type):
        return [item for item in self.events if isinstance(item, event_type)]

    def clear(self):
        self.events.clear()


class _StageResultRepositorySpy:
    def __init__(self):
        self.calls: list[tuple] = []

    def load(self, _stage, _path):
        raise AssertionError("本文件用例不应触发阶段结果加载")

    def save(self, stage, result):
        self.calls.append((stage, result))
        return StageResultReference(
            stage=stage,
            measurement_id=result.measurement_id,
            path=Path("stage-results")
            / MeasurementStage.DRIVER_MAPPING.value
            / f"{result.measurement_id}.json",
            sha256="0" * 64,
            size_bytes=128,
        )


def _default_config(targets=(-20.0, -19.0), frequencies=(1.0,)):
    targets = tuple(float(value) for value in targets)
    plans = (
        [{"start_power": targets[0], "step": 1.0, "stop_power": targets[-1]}]
        if len(targets) > 1
        else [{"start_power": targets[0], "step": 1.0, "stop_power": targets[0]}]
    )
    return {
        "test_frequencies": [float(value) for value in frequencies],
        "attenuator": {"type": "10dB"},
        "signal_source": {"power_scan_plans": plans},
        "max_dut_input_power": 100.0,
        "driver_gain_estimate_db": 1.0,
        "driver_max_input_power": 20.0,
    }


def _loss_data(frequencies=(1.0, 2.0)):
    return {
        "cable_losses": {
            f"{float(frequency):g}": {"cable2": 0.0} for frequency in frequencies
        }
    }


def _make_task(
    store: SqliteResumeStore,
    *,
    frequencies=(1.0, 2.0),
    targets=(-20.0, -19.0),
    run_id=RUN_ID,
):
    identity = StageTaskIdentity.create(run_id, "driver_mapping")
    grid = PlannedMeasurementGrid(
        stage_task_id=identity.stage_task_id,
        stage="driver_mapping",
        frequencies=tuple(float(value) for value in frequencies),
        target_inputs_dbm=tuple(float(value) for value in targets),
    )
    store.create_task(
        CreateResumeTaskRequest(
            identity=identity,
            grid=grid,
            created_at=CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=identity.stage_task_id,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="1.0",
                    body=b'{"stage": "driver_mapping"}',
                ),
            ),
        )
    )
    return identity.stage_task_id, grid


def _commit_driver_round_frequency(
    store,
    stage_task_id,
    grid,
    *,
    scan_round: int,
    status: ScanRoundStatus,
    frequency: float,
    protected: bool = False,
    include_raw: bool = True,
    include_targets: bool = True,
    targets=None,
    close_round: bool | None = None,
):
    """直接向真实 SQLite 存档写入某轮某频点的 canonical raw/target 点事实。"""
    target_values = tuple(
        grid.target_inputs_dbm if targets is None else targets
    )
    round_value = ScanRound(
        stage_task_id=stage_task_id,
        scan_round=scan_round,
        status=status,
        started_at=CREATED_AT,
        ended_at=(
            None if status is ScanRoundStatus.IN_PROGRESS else ROUND_ENDED
        ),
        protection_triggered=protected,
    )
    completed_frequencies = (
        (float(frequency),)
        if include_targets and set(target_values) == set(grid.target_inputs_dbm)
        else ()
    )
    markers = CompletionMarkers(
        stage_task_id=stage_task_id,
        scan_round=scan_round,
        completed_frequencies=completed_frequencies,
        completed_target_points=tuple(
            (float(frequency), target)
            for target in target_values
            if include_targets
        ),
    )
    result = None
    if close_round is None:
        close_round = (
            status is not ScanRoundStatus.IN_PROGRESS
            and frequency == max(grid.frequencies)
        )
    commit_round = (
        ScanRound(
            stage_task_id=stage_task_id,
            scan_round=scan_round,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
            ended_at=None,
        )
        if status is not ScanRoundStatus.IN_PROGRESS
        else round_value
    )
    if include_raw:
        for target in target_values:
            source = target - 1.0
            result = store.commit_point(
                stage_task_id,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=stage_task_id,
                        measurement_type="driver_power_mapping",
                        scan_round=scan_round,
                        frequency_ghz=float(frequency),
                        kind=POINT_KIND_DRIVER_RAW,
                        source_power_dbm=source,
                    ),
                    values={
                        "source_power_dbm": source,
                        "driver_output_power_dbm": target,
                        "gain_db": target - source,
                        "analyzer_raw_dbm": target - 10.0,
                    },
                    valid=True,
                    complete=True,
                ),
                markers=markers,
                 scan_round=commit_round,
            )
    if include_targets:
        for target in target_values:
            source = target - 1.0
            result = store.commit_point(
                stage_task_id,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=stage_task_id,
                        measurement_type="driver_power_mapping",
                        scan_round=scan_round,
                        frequency_ghz=float(frequency),
                        target_input_dbm=target,
                        kind=POINT_KIND_TARGET,
                    ),
                    values={
                        "target_input_power_dbm": target,
                        "source_power_dbm": source,
                        "driver_output_power_dbm": target,
                        "gain_db": target - source,
                    },
                    valid=True,
                    complete=True,
                ),
                markers=markers,
                 scan_round=commit_round,
            )
    if close_round:
        store.save_scan_round(stage_task_id, round_value)
    return result


def _build_service(
    store,
    stage_task_id,
    grid,
    instrument,
    *,
    event_sink=None,
    token=None,
    checkpoint="internal",
    **overrides,
):
    adapter = None
    if checkpoint == "internal":
        checkpoint_value = None
    else:
        checkpoint_value = checkpoint
    if isinstance(checkpoint_value, PointCommitAdapter):
        adapter = checkpoint_value
    config = overrides.pop(
        "_config",
        None,
    ) or _default_config(
        targets=grid.target_inputs_dbm, frequencies=grid.frequencies
    )
    kwargs = dict(
        run_id=RUN_ID,
        safety_cleanup=instrument,
        event_sink=event_sink,
        cancellation_token=token,
        sleep_fn=lambda _seconds: None,
        settle_delay_s=0.0,
        checkpoint=checkpoint_value,
        resume_store=store,
        stage_task_id=stage_task_id,
        grid=grid,
    )
    kwargs.update(overrides)
    service = DriverPowerMappingService(
        config,
        instrument,
        _loss_data(grid.frequencies),
        **kwargs,
    )
    return service, (adapter or service.checkpoint)


def _build_use_case(
    store,
    stage_task_id,
    grid,
    instrument,
    *,
    token=None,
    event_sink=None,
    stage_repo=None,
    recorder=None,
):
    token = token or CancellationToken()
    recorder = recorder or RecordingStageRecorder(RUN_ID)
    stage_repo = stage_repo or _StageResultRepositorySpy()
    config = _default_config(
        targets=grid.target_inputs_dbm, frequencies=grid.frequencies
    )
    request = DriverPowerMappingRequest(
        configuration=config,
        context=SimpleNamespace(run_id=RUN_ID),
        run_directory=Path("unused-run-directory"),
        measurement_port=instrument,
        stage_recorder=recorder,
        safety_cleanup=instrument,
        event_sink=event_sink,
        cancellation_token=token,
        result_repository=_StageResultRepositorySpy(),
        stage_result_repository=stage_repo,
        input_reader=SimpleNamespace(
            read_cable_loss_result=lambda _result: _loss_data(grid.frequencies)
        ),
        loss_data=_loss_data(grid.frequencies),
        safety_options={"owns_measurement_port": True},
    )
    use_case = DriverPowerMappingUseCase(
        request,
        sleep_fn=lambda _seconds: None,
        resume_store=store,
        stage_task_id=stage_task_id,
        grid=grid,
    )
    return use_case, recorder, stage_repo, token


class _TempStoreMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "resume.sqlite3"

    def _open_store(self, *, read_only=False):
        return SqliteResumeStore.for_production(
            self.db_path, read_only=read_only, create_schema=not read_only
        )

    @staticmethod
    def _points(store, stage_task_id, *, kind=None, scan_round=None):
        points = [
            item
            for item in store.load_task(stage_task_id).points
            if item.is_valid_measured_point
        ]
        if kind is not None:
            points = [item for item in points if item.point.kind == kind]
        if scan_round is not None:
            points = [
                item
                for item in points
                if item.point.scan_round == scan_round
            ]
        return points


class DriverMappingResumeCriterionTests(_TempStoreMixin, unittest.TestCase):
    """S2.3 计划审查判据的场景与反例对照。"""

    def test_c1_evidence_directory_is_opt_in_and_rejects_unsafe_configuration(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(C1_EVIDENCE_ENV, None)
            self.assertIsNone(_resolve_c1_evidence_directory())
        unsafe_values = (
            "",
            "   ",
            "artifacts/pg05/C1/evidence-probe",
            str(_REPO_ROOT),
            str(_REPO_ROOT / "artifacts"),
            str(_REPO_ROOT / "artifacts" / ".." / "runs" / "probe"),
            str(_REPO_ROOT / "runs" / "c1-probe"),
            str(_REPO_ROOT / "test_results" / "c1-probe"),
            str(_REPO_ROOT / "simulation_resume" / "c1-probe"),
            str(_REPO_ROOT.parent / "c1-evidence-outside-probe"),
        )
        for raw_value in unsafe_values:
            with self.subTest(raw=raw_value):
                with patch.dict(
                    os.environ, {C1_EVIDENCE_ENV: raw_value}
                ):
                    with self.assertRaises(ValueError):
                        _resolve_c1_evidence_directory()
        safe_value = str(
            _REPO_ROOT
            / "artifacts"
            / "pg05"
            / "C1"
            / "validation-only-not-created"
        )
        with patch.dict(os.environ, {C1_EVIDENCE_ENV: safe_value}):
            self.assertEqual(
                _resolve_c1_evidence_directory(),
                (_REPO_ROOT / "artifacts" / "pg05" / "C1" / "validation-only-not-created").resolve(),
            )

    def test_legacy_frequency_validation_precedes_hardware_actions(self):
        for value in (10**400, True, "1.0"):
            with self.subTest(value=repr(value)):
                instrument = _RecordingInstrument()
                config = _default_config()
                config["test_frequencies"] = [value]
                service = DriverPowerMappingService(
                    config,
                    instrument,
                    _loss_data((1.0,)),
                    run_id=RUN_ID,
                    safety_cleanup=instrument,
                    settle_delay_s=0.0,
                    sleep_fn=lambda _seconds: None,
                )
                with self.assertRaises(ValueError):
                    service.run()
                self.assertNotIn(("setup_driver",), instrument.operations)
                self.assertNotIn(("power_on_driver",), instrument.operations)

    def test_comm_failure_after_committed_probes_keeps_probes_and_no_formal(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))

        def fail_on_third_measurement(instrument):
            if instrument.measure_count == 3:
                raise RuntimeError("通信中断")

        # 用测量计数属性注入失败；前两次有效探测已逐点提交。
        instrument = _RecordingInstrument(
            lambda _frequency, source: source + 0.5,
            on_measure=fail_on_third_measurement,
        )
        instrument.measure_count = 0
        original_measure = instrument.measure_power_with_average

        def counting_measure():
            instrument.measure_count += 1
            return original_measure()

        instrument.measure_power_with_average = counting_measure
        sink = _EventSink()
        service, _adapter = _build_service(
            store, sid, grid, instrument, event_sink=sink
        )

        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            service.run()

        reopened = self._open_store()
        readonly = self._open_store(read_only=True)
        raw_points = self._points(readonly, sid, kind=POINT_KIND_DRIVER_RAW)
        self.assertEqual(len(raw_points), 2, "通信失败前 2 个已提交探测必须保留")
        self.assertEqual(len(self._points(readonly, sid, kind=POINT_KIND_TARGET)), 0)
        progress = readonly.read_progress(sid)
        self.assertEqual(progress.committed_valid_points, 0)
        self.assertEqual(progress.markers.completed_frequencies, ())
        self.assertEqual(progress.markers.completed_target_points, ())
        self.assertFalse(
            progress.markers.is_frequency_group_complete(1.0, grid)
        )
        self.assertEqual(
            readonly.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        with self.assertRaises(ResumeStoreError):
            readonly.read_formal_result_round(sid)
        self.assertEqual(service.partial_payload(), {"raw_points": {}})
        self.assertFalse(service.is_formal_result_complete())
        self.assertIsNotNone(service.last_cleanup_record)
        self.assertTrue(service.last_cleanup_record.succeeded)
        self.assertGreaterEqual(instrument.cleanup_calls, 1)
        self.assertGreaterEqual(instrument.rf_off_calls, 1)
        self.assertGreaterEqual(instrument.driver_off_calls, 1)
        for point in raw_points:
            self.assertEqual(
                set(point.values),
                {
                    "source_power_dbm",
                    "driver_output_power_dbm",
                    "gain_db",
                    "analyzer_raw_dbm",
                },
            )
            self.assertTrue(all(math.isfinite(value) for value in point.values.values()))
        self.assertEqual(
            reopened.read_progress(sid).committed_valid_points, 0
        )

    def test_use_case_communication_failure_leaves_archive_without_formal_result(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        instrument = _RecordingInstrument(
            lambda _frequency, source: source + 0.5,
            on_measure=lambda inst: (
                (_ for _ in ()).throw(RuntimeError("通信中断"))
                if instrument.measure_count == 3
                else None
            ),
        )
        instrument.measure_count = 0
        original_measure = instrument.measure_power_with_average

        def counting_measure():
            instrument.measure_count += 1
            return original_measure()

        instrument.measure_power_with_average = counting_measure
        recorder = RecordingStageRecorder(RUN_ID)
        stage_repo = _StageResultRepositorySpy()
        use_case, recorder, stage_repo, _token = _build_use_case(
            store,
            sid,
            grid,
            instrument,
            recorder=recorder,
            stage_repo=stage_repo,
        )

        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            use_case.measure_all_frequencies()

        reopened = self._open_store(read_only=True)
        self.assertEqual(
            len(self._points(reopened, sid, kind=POINT_KIND_DRIVER_RAW)), 2
        )
        self.assertEqual(len(self._points(reopened, sid, kind=POINT_KIND_TARGET)), 0)
        self.assertFalse(
            reopened.read_progress(sid).markers.is_frequency_group_complete(1.0, grid)
        )
        self.assertEqual(stage_repo.calls, [], "未完成目标网格不得写正式结果")
        self.assertIn(("driver_mapping", "通信中断"), recorder.failed)

    def test_search_failure_diagnostic_file_does_not_replace_archive(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        # 平坦响应无法命中目标：搜索耗尽前每次有效探测都已归档，诊断文件只是副本。
        instrument = _RecordingInstrument(lambda _frequency, _source: -50.0)
        recorder = RecordingStageRecorder(RUN_ID)
        stage_repo = _StageResultRepositorySpy()
        use_case, recorder, stage_repo, _token = _build_use_case(
            store,
            sid,
            grid,
            instrument,
            recorder=recorder,
            stage_repo=stage_repo,
        )

        with self.assertRaises(DriverMappingError):
            use_case.measure_all_frequencies()

        reopened = self._open_store(read_only=True)
        raw_points = self._points(reopened, sid, kind=POINT_KIND_DRIVER_RAW)
        self.assertGreater(len(raw_points), 0)
        self.assertEqual(len(self._points(reopened, sid, kind=POINT_KIND_TARGET)), 0)
        self.assertFalse(
            reopened.read_progress(sid).markers.is_frequency_group_complete(1.0, grid)
        )
        # 失败诊断 JSON 只是部分文档，不能替代阶段任务库内的探测存档或形成正式结果。
        diagnostics = [path for path in recorder.partials]
        self.assertTrue(
            any(
                isinstance(payload, dict)
                and payload.get("frequency_ghz") == 1.0
                for _stage, payload, _path in diagnostics
            )
        )
        self.assertEqual(stage_repo.calls, [])
        self.assertEqual(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_resume_skips_completed_frequency_and_rescans_interrupted_in_new_round(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0, 2.0), targets=(-20.0, -19.0)
        )
        evidence = _c1_evidence(
            "multi_frequency_resume_skip_completed_and_rescan_interrupted",
            test="test_resume_skips_completed_frequency_and_rescans_interrupted_in_new_round",
            scenario={
                "description": "频点1已闭合跳过，频点2旧轮中断后新开轮重扫；旧点保留但不进入正式结果",
                "frequencies": [1.0, 2.0],
                "targets": [-20.0, -19.0],
                "response": "frequency 2.0 -> source + 1.2; 其他 -> source + 1.0",
                "injected_failure": "frequency 2.0 第 3 次测量抛 RuntimeError('通信中断')",
            },
        )

        def response1(frequency, source):
            if frequency == 2.0:
                return source + 1.2
            return source + 1.0

        def fail_third_measurement_of_second_frequency(instrument):
            if (
                instrument.frequency == 2.0
                and instrument.frequency_counts.get(2.0) == 3
            ):
                raise RuntimeError("通信中断")

        instrument1 = _RecordingInstrument(
            response1, on_measure=fail_third_measurement_of_second_frequency
        )
        service1, _ = _build_service(store, sid, grid, instrument1)

        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            service1.run()

        reopened = self._open_store()
        readonly = self._open_store(read_only=True)
        detail_ro = readonly.load_task(sid)
        self.assertIsNone(
            detail_ro.formal_result_round,
            "频点级已完成轮不能在阶段整体发布前暴露为正式结果轮",
        )
        round1_raw = self._points(readonly, sid, kind=POINT_KIND_DRIVER_RAW)
        self.assertGreater(len(round1_raw), 3)
        self.assertIn(1, {item.point.scan_round for item in round1_raw})
        progress_ro = readonly.read_progress(sid)
        if evidence is not None:
            evidence.snapshot_database("before_resume", self.db_path)
            evidence.record_archive_state(
                "before_resume",
                detail=detail_ro,
                progress=progress_ro,
                summary=readonly.read_summary(sid),
            )
            evidence.record_ports("first_run_interrupted", instrument1)
            evidence.observe_formal_result_round(
                "before_resume_formal_result_round", readonly, sid
            )
            evidence.observe_publish(
                "before_resume_state",
                formal_result_round=(
                    None
                    if detail_ro.formal_result_round is None
                    else detail_ro.formal_result_round.scan_round
                ),
                delivery_status=_c1_json_value(
                    readonly.read_summary(sid).delivery_status
                ),
                old_round_2_raw_sources=sorted(
                    {
                        item.point.source_power_dbm
                        for item in detail_ro.points
                        if item.point.kind == POINT_KIND_DRIVER_RAW
                        and item.point.frequency_ghz == 2.0
                        and item.point.scan_round == 2
                    }
                ),
                old_round_2_targets=sorted(
                    {
                        item.point.target_input_dbm
                        for item in detail_ro.points
                        if item.point.kind == POINT_KIND_TARGET
                        and item.point.frequency_ghz == 2.0
                        and item.point.scan_round == 2
                    }
                ),
            )
        self.assertEqual(progress_ro.scan_round, 2)
        self.assertEqual(progress_ro.markers.completed_frequencies, ())
        self.assertTrue(
            any(
                item.point.frequency_ghz == 1.0
                and item.point.scan_round == 1
                and item.point.kind == POINT_KIND_TARGET
                for item in detail_ro.points
            ),
            "已完成频点 A 必须在独立轮次中保留全部目标命中",
        )
        self.assertFalse(
            progress_ro.markers.is_frequency_group_complete(2.0, grid)
        )
        self.assertEqual(
            readonly.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        with self.assertRaises(ResumeStoreError):
            readonly.read_formal_result_round(sid)
        old_round_f2 = [
            item
            for item in detail_ro.points
            if item.point.frequency_ghz == 2.0 and item.point.scan_round == 2
        ]
        self.assertTrue(old_round_f2, "旧轮次中断频点探测必须可按轮次查看")
        old_f2_target_ids = [
            item.point.target_input_dbm
            for item in old_round_f2
            if item.point.kind == POINT_KIND_TARGET
        ]
        self.assertIn(-20.0, old_f2_target_ids, "旧轮次已确定目标命中可查看")
        old_f2_raw_sources = {
            item.point.source_power_dbm
            for item in old_round_f2
            if item.point.kind == POINT_KIND_DRIVER_RAW
        }
        expected_round2_sources = {-31.0, -21.0, -20.0}
        self.assertTrue(
            old_f2_raw_sources - expected_round2_sources,
            "旧轮中断频点应包含新一轮不会产生的探测源功率以区分轮次",
        )
        old_f2_target_rows = [
            item
            for item in old_round_f2
            if item.point.kind == POINT_KIND_TARGET
        ]

        # 续测只重扫中断频点 B；它从新轮次整组重测，完成频点 A 不重复扫描。
        instrument2 = _RecordingInstrument(
            lambda _frequency, source: source + 1.0
        )
        service2, _ = _build_service(reopened, sid, grid, instrument2)
        payload = service2.run()
        if evidence is not None:
            evidence.snapshot_database("after_resume", self.db_path)
            evidence.record_ports("second_run_resume", instrument2)
            evidence.observe(
                "new_round_first_measurement",
                first_measurement=(
                    None
                    if not instrument2.measurements
                    else instrument2.measurements[0]
                ),
                measured_frequencies=instrument2.measured_frequencies,
                frequency_counts={
                    str(key): value
                    for key, value in sorted(
                        instrument2.frequency_counts.items()
                    )
                },
            )

        self.assertTrue(instrument2.measured_frequencies)
        self.assertEqual(
            set(instrument2.measured_frequencies),
            {2.0},
            "正常服务路径必须跳过已完成频点，只重扫中断频点",
        )
        self.assertEqual(instrument2.frequency_counts.get(1.0, 0), 0)
        self.assertGreaterEqual(instrument2.frequency_counts.get(2.0, 0), 1)

        detail_after = reopened.load_task(sid)
        progress_after = reopened.read_progress(sid)
        self.assertEqual(progress_after.scan_round, 3)
        self.assertEqual(
            service2._completed_frequency_rounds(detail_after),
            {1.0: 1, 2.0: 3},
            "只有最新轮自身完整有效且非保护的频点才可进入正式结果",
        )
        round3_points = [
            item for item in detail_after.points if item.point.scan_round == 3
        ]
        self.assertTrue(round3_points)
        self.assertEqual(
            {item.point.frequency_ghz for item in round3_points},
            {2.0},
        )
        self.assertTrue(
            progress_after.markers.is_frequency_group_complete(2.0, grid)
        )
        self.assertEqual(progress_after.committed_valid_points, 2)
        round3 = next(item for item in detail_after.rounds if item.scan_round == 3)
        self.assertEqual(round3.status.value, "completed")
        self.assertIsNotNone(round3.ended_at)
        round1 = next(item for item in detail_after.rounds if item.scan_round == 1)
        self.assertEqual(round1.status.value, "completed")
        round2 = next(item for item in detail_after.rounds if item.scan_round == 2)
        self.assertNotEqual(round2.status.value, "completed")
        self.assertEqual(
            reopened.read_formal_result_round(sid).scan_round, 3
        )
        self.assertTrue(service2.is_formal_result_complete())
        self.assertEqual(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
            "新轮闭合全部频点后应允许整体驱放阶段进入 PENDING_PUBLISH",
        )
        # 进度只描述当前轮 3 的目标点；较早轮次的频点事实未复制进当前轮。
        self.assertEqual(progress_after.committed_valid_points, 2)
        self.assertEqual(progress_after.markers.completed_frequencies, (2.0,))
        self.assertFalse(progress_after.markers.is_grid_complete(grid))
        # 重复运行已完成任务保持幂等：不新增点、不改轮次/进度/交付状态。
        after_points = len(reopened.load_task(sid).points)
        after_rounds = reopened.load_task(sid).rounds
        repeated_payload = service2.run()
        self.assertEqual(repeated_payload, payload)
        self.assertEqual(len(reopened.load_task(sid).points), after_points)
        self.assertEqual(reopened.load_task(sid).rounds, after_rounds)
        self.assertEqual(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

        # 正式映射只采用各频点最新完整有效轮次：A 来自轮 1，B 来自轮 3；
        # B 的旧轮残缺探测/目标命中不混入正式映射。
        self.assertEqual(set(payload["target_mapping"]), {"1.0", "2.0"})
        self.assertEqual(set(payload["raw_points"]), {"1.0", "2.0"})
        self.assertEqual(len(payload["target_mapping"]["1.0"]), 2)
        self.assertEqual(len(payload["target_mapping"]["2.0"]), 2)
        self.assertEqual(
            [row["target_input_power_dbm"] for row in payload["target_mapping"]["1.0"]],
            [-20.0, -19.0],
        )
        self.assertEqual(
            [row["target_input_power_dbm"] for row in payload["target_mapping"]["2.0"]],
            [-20.0, -19.0],
        )
        formal_f2_sources = {
            row["source_power_dbm"] for row in payload["target_mapping"]["2.0"]
        }
        old_f2_target_sources = {
            item.values["source_power_dbm"] for item in old_f2_target_rows
        }
        self.assertFalse(
            formal_f2_sources & old_f2_target_sources,
            "旧轮中断频点目标命中不得进入正式 target_mapping",
        )
        self.assertTrue(
            all(
                row["source_power_dbm"] in {-21.0, -20.0}
                for row in payload["target_mapping"]["2.0"]
            )
        )
        formal_f2_raw_sources = {
            row["source_power_dbm"] for row in payload["raw_points"]["2.0"]
        }
        self.assertEqual(
            formal_f2_raw_sources, expected_round2_sources
        )
        self.assertFalse(
            formal_f2_raw_sources
            & (old_f2_raw_sources - expected_round2_sources),
            "旧轮中断频点非完整轮次的探测不得进入正式 raw_points",
        )
        # 旧轮次仍只读可查看且点数不变。
        old_points_after = [
            item
            for item in detail_after.points
            if item.point.scan_round == 2 and item.point.frequency_ghz == 2.0
        ]
        self.assertEqual(len(old_points_after), len(old_round_f2))
        self.assertEqual(
            len(self._points(reopened, sid, kind=POINT_KIND_DRIVER_RAW)), 8
        )
        self.assertEqual(
            len(self._points(reopened, sid, kind=POINT_KIND_TARGET)), 5
        )
        if evidence is not None:
            evidence.record_archive_state(
                "after_resume",
                detail=detail_after,
                progress=progress_after,
                summary=reopened.read_summary(sid),
            )
            evidence.record_archive_state(
                "after_idempotent_repeat",
                detail=reopened.load_task(sid),
                progress=reopened.read_progress(sid),
                summary=reopened.read_summary(sid),
            )
            evidence.observe_formal_result_round(
                "after_resume_formal_result_round", reopened, sid
            )
            evidence.observe_publish(
                "after_resume_state",
                payload_target_mapping_sources={
                    frequency: sorted(
                        row["source_power_dbm"] for row in rows
                    )
                    for frequency, rows in payload["target_mapping"].items()
                },
                payload_raw_point_sources={
                    frequency: sorted(
                        row["source_power_dbm"] for row in rows
                    )
                    for frequency, rows in payload["raw_points"].items()
                },
                completed_frequency_rounds={
                    str(key): value
                    for key, value in service2._completed_frequency_rounds(
                        detail_after
                    ).items()
                },
                is_formal_result_complete=service2.is_formal_result_complete(),
                delivery_status=_c1_json_value(
                    reopened.read_summary(sid).delivery_status
                ),
                old_round_2_points_before=len(old_round_f2),
                old_round_2_points_after=len(old_points_after),
                old_round_2_target_sources_after=sorted(
                    {
                        item.values["source_power_dbm"]
                        for item in old_points_after
                        if item.point.kind == POINT_KIND_TARGET
                    }
                ),
                old_round_2_target_sources_before=sorted(
                    {
                        item.values["source_power_dbm"]
                        for item in old_f2_target_rows
                    }
                ),
            )

    def test_formal_result_uses_latest_complete_non_protected_round_per_frequency(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        service, _ = _build_service(store, sid, grid, _RecordingInstrument())

        def commit_complete_round(
            round_number: int,
            *,
            shift: float,
            protected: bool = False,
        ) -> None:
            status = (
                ScanRoundStatus.PROTECTION_ABORTED
                if protected
                else ScanRoundStatus.COMPLETED
            )
            scan_round = ScanRound(
                stage_task_id=sid,
                scan_round=round_number,
                status=status,
                started_at=CREATED_AT,
                ended_at=(
                    None if protected else "2026-12-25T02:03:05Z"
                ),
                protection_triggered=protected,
            )
            commit_scan_round = (
                ScanRound(
                    stage_task_id=sid,
                    scan_round=round_number,
                    status=ScanRoundStatus.IN_PROGRESS,
                    started_at=CREATED_AT,
                    ended_at=None,
                )
                if status is ScanRoundStatus.COMPLETED
                else scan_round
            )
            markers = CompletionMarkers(
                stage_task_id=sid,
                scan_round=round_number,
                completed_frequencies=(1.0,),
                completed_target_points=((1.0, -20.0), (1.0, -19.0)),
            )
            for target in (-20.0, -19.0):
                source = target - 1.0 - shift
                output = target
                raw_point = CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="driver_power_mapping",
                        scan_round=round_number,
                        frequency_ghz=1.0,
                        kind=POINT_KIND_DRIVER_RAW,
                        source_power_dbm=source,
                    ),
                    values={
                        "source_power_dbm": source,
                        "driver_output_power_dbm": output,
                        "gain_db": output - source,
                        "analyzer_raw_dbm": output - 10.0,
                    },
                    valid=True,
                    complete=True,
                )
                store.commit_point(
                    sid, raw_point, markers=markers, scan_round=commit_scan_round
                )
                target_point = CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="driver_power_mapping",
                        scan_round=round_number,
                        frequency_ghz=1.0,
                        target_input_dbm=target,
                        kind=POINT_KIND_TARGET,
                    ),
                    values={
                        "target_input_power_dbm": target,
                        "source_power_dbm": source,
                        "driver_output_power_dbm": output,
                        "gain_db": output - source,
                    },
                    valid=True,
                    complete=True,
                )
                store.commit_point(
                    sid, target_point, markers=markers, scan_round=commit_scan_round
                )
            if status is ScanRoundStatus.COMPLETED:
                store.save_scan_round(sid, scan_round)

        # 旧完整轮 1、新完整轮 2 都存在时取最新非保护完整轮 2。
        commit_complete_round(1, shift=0.0)
        commit_complete_round(2, shift=1.0)

        detail = store.load_task(sid)
        self.assertEqual(
            service._completed_frequency_rounds(detail), {1.0: 2}
        )
        payload = service._build_formal_payload_from_detail(detail)
        self.assertEqual(
            {
                row["source_power_dbm"]
                for row in payload["target_mapping"]["1.0"]
            },
            {-22.0, -21.0},
            "正式目标表只采用最新完整非保护轮的目标命中",
        )
        self.assertEqual(
            {row["source_power_dbm"] for row in payload["raw_points"]["1.0"]},
            {-22.0, -21.0},
            "正式原始点与目标命中来自同一完整非保护轮",
        )
        self.assertTrue(service.is_formal_result_complete())
        self.assertEqual(
            store.read_formal_result_round(sid).scan_round,
            2,
            "正式结果轮次读取选最新完整有效非保护轮",
        )
        detail = store.load_task(sid)
        current_progress = store.read_progress(sid)
        assessment = evaluate_measurement_completion(
            markers=current_progress.markers,
            grid=grid,
            progress=current_progress,
            rounds=detail.rounds,
            protection=store.read_summary(sid).protection,
            points=detail.points,
        )
        self.assertTrue(assessment.measurement_complete)
        transition = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=assessment.as_delivery_facts(),
            )
        )
        self.assertTrue(transition.allowed)
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_one_raw_probe_cannot_support_two_nearby_target_hits(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.7)
        )
        service, _ = _build_service(store, sid, grid, _RecordingInstrument())
        service.commit_raw_probe(
            1.0, -20.0, -19.9, -29.0, scan_round=1, publish_realtime=False
        )
        service.commit_target_hit(
            1.0, -20.0, -20.0, -19.9, scan_round=1, publish_realtime=False
        )
        service.commit_target_hit(
            1.0, -19.7, -20.0, -19.9, scan_round=1, publish_realtime=False
        )

        self.assertFalse(service.is_formal_result_complete())
        with self.assertRaises(ResumeStoreError):
            store.read_formal_result_round(sid)
        progress = store.read_progress(sid)
        detail = store.load_task(sid)
        assessment = evaluate_measurement_completion(
            markers=progress.markers,
            grid=grid,
            progress=progress,
            rounds=detail.rounds,
            points=detail.points,
        )
        self.assertFalse(assessment.measurement_complete)
        transition = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=assessment.as_delivery_facts(),
            )
        )
        self.assertFalse(transition.allowed)

    def test_service_completed_frequency_rounds_requires_each_latest_completed_round(self):
        def write_points(
            directory: str,
            *,
            grid_frequencies: tuple[float, ...],
            commits: tuple[tuple[int, ScanRoundStatus, float, bool], ...],
        ):
            store = SqliteResumeStore.for_production(
                Path(directory) / "resume.sqlite3"
            )
            sid, grid = _make_task(
                store,
                frequencies=grid_frequencies,
                targets=(-20.0, -19.0),
            )
            for index, (scan_round, status, frequency, protected) in enumerate(commits):
                _commit_driver_round_frequency(
                    store,
                    sid,
                    grid,
                    scan_round=scan_round,
                    status=status,
                    frequency=frequency,
                    protected=protected,
                    close_round=(
                        status is not ScanRoundStatus.IN_PROGRESS
                        and (
                            index + 1 == len(commits)
                            or commits[index + 1][0] != scan_round
                        )
                    ),
                )
            service, _ = _build_service(
                store, sid, grid, _RecordingInstrument()
            )
            return store, sid, grid, service

        # 反例：频点 1 最新轮 1 为 IN_PROGRESS、频点 2 最新轮 2 为 COMPLETED。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0, 2.0),
                commits=(
                    (1, ScanRoundStatus.IN_PROGRESS, 1.0, False),
                    (2, ScanRoundStatus.COMPLETED, 2.0, False),
                ),
            )
            detail = store.load_task(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail), {2.0: 2}
            )
            self.assertFalse(service.is_formal_result_complete())
            with self.assertRaises(MeasurementError):
                service._build_formal_payload_from_detail(detail)
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_round(sid)
            with store._transaction() as connection:
                self.assertFalse(
                    store._persisted_measurement_complete(connection, sid)
                )
            decision = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=DeliveryFacts(
                        valid_points_complete=True,
                        grid_complete=True,
                        complete_valid_round_exists=True,
                        protection_cleared=True,
                    ),
                )
            )
            self.assertFalse(decision.allowed)
            self.assertEqual(
                decision.reason_code, "persisted_measurement_incomplete"
            )
            self.assertIs(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.MEASURING,
            )

        # 每频点最新轮未完成时即使旧轮完整也不得回退。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0,),
                commits=(
                    (1, ScanRoundStatus.COMPLETED, 1.0, False),
                    (2, ScanRoundStatus.IN_PROGRESS, 1.0, False),
                ),
            )
            detail = store.load_task(sid)
            self.assertEqual(service._completed_frequency_rounds(detail), {})
            self.assertFalse(service.is_formal_result_complete())
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_round(sid)
            with store._transaction() as connection:
                self.assertFalse(
                    store._persisted_measurement_complete(connection, sid)
                )

        # 保护中止的更高轮带点时拒绝，不得回退旧完成轮。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0, 2.0),
                commits=(
                    (1, ScanRoundStatus.COMPLETED, 1.0, False),
                    (2, ScanRoundStatus.COMPLETED, 2.0, False),
                    (3, ScanRoundStatus.PROTECTION_ABORTED, 1.0, True),
                ),
            )
            detail = store.load_task(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail), {2.0: 2}
            )
            self.assertFalse(service.is_formal_result_complete())
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_round(sid)
            with store._transaction() as connection:
                self.assertFalse(
                    store._persisted_measurement_complete(connection, sid)
                )

        # 全频点各自最新完整非保护轮编号不同时允许整体完成并进入 PENDING_PUBLISH。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0, 2.0),
                commits=(
                    (1, ScanRoundStatus.COMPLETED, 1.0, False),
                    (2, ScanRoundStatus.COMPLETED, 2.0, False),
                ),
            )
            detail = store.load_task(sid)
            progress = store.read_progress(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail),
                {1.0: 1, 2.0: 2},
            )
            self.assertTrue(service.is_formal_result_complete())
            payload = service._build_formal_payload_from_detail(detail)
            self.assertEqual(set(payload["raw_points"]), {"1.0", "2.0"})
            self.assertEqual(set(payload["target_mapping"]), {"1.0", "2.0"})
            self.assertEqual(progress.scan_round, 2)
            self.assertEqual(progress.committed_valid_points, 2)
            self.assertEqual(progress.markers.completed_frequencies, (2.0,))
            self.assertFalse(progress.markers.is_grid_complete(grid))
            self.assertEqual(
                store.read_formal_result_round(sid).scan_round, 2
            )
            with store._transaction() as connection:
                self.assertTrue(
                    store._persisted_measurement_complete(connection, sid)
                )
            transition = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=evaluate_measurement_completion(
                        markers=progress.markers,
                        grid=grid,
                        progress=progress,
                        rounds=detail.rounds,
                        points=detail.points,
                    ).as_delivery_facts(),
                )
            )
            self.assertTrue(transition.allowed)
            self.assertIs(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )

    def test_service_resume_skips_frequency_with_completed_round_and_finishes_in_new_round(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteResumeStore.for_production(
                Path(directory) / "resume.sqlite3"
            )
            sid, grid = _make_task(
                store,
                frequencies=(1.0, 2.0),
                targets=(-20.0, -19.0),
            )
            _commit_driver_round_frequency(
                store,
                sid,
                grid,
                scan_round=1,
                status=ScanRoundStatus.COMPLETED,
                frequency=1.0,
                close_round=True,
            )
            _commit_driver_round_frequency(
                store,
                sid,
                grid,
                scan_round=2,
                status=ScanRoundStatus.IN_PROGRESS,
                frequency=2.0,
                include_targets=False,
            )
            instrument = _RecordingInstrument(
                lambda _frequency, source: source + 1.0
            )
            service, _ = _build_service(store, sid, grid, instrument)
            self.assertEqual(
                service._completed_frequency_rounds(store.load_task(sid)),
                {1.0: 1},
            )
            payload = service.run()
            self.assertTrue(instrument.measured_frequencies)
            self.assertEqual(
                set(instrument.measured_frequencies), {2.0},
                "已有最新完整非保护轮的频点应在续测中跳过",
            )
            detail = store.load_task(sid)
            progress = store.read_progress(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail),
                {1.0: 1, 2.0: 3},
            )
            self.assertEqual(progress.scan_round, 3)

            self.assertEqual(progress.committed_valid_points, 2)
            self.assertEqual(progress.markers.completed_frequencies, (2.0,))
            self.assertFalse(progress.markers.is_grid_complete(grid))
            self.assertEqual(set(payload["target_mapping"]), {"1.0", "2.0"})
            self.assertEqual(set(payload["raw_points"]), {"1.0", "2.0"})
            self.assertEqual(
                store.read_formal_result_round(sid).scan_round, 3
            )
            self.assertEqual(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )
            repeated = service.run()
            self.assertEqual(repeated, payload)
            self.assertEqual(
                len(store.load_task(sid).points), len(detail.points)
            )

    def test_resume_round_limit_rejects_before_hardware_actions(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=2**63 - 1,
            status=ScanRoundStatus.IN_PROGRESS,
            frequency=1.0,
            include_targets=False,
        )
        instrument = _RecordingInstrument()
        service, _ = _build_service(store, sid, grid, instrument)
        with self.assertRaises(MeasurementError):
            service.run()
        self.assertNotIn(("setup_driver",), instrument.operations)
        self.assertNotIn(("power_on_driver",), instrument.operations)

    def test_retry_same_target_and_source_does_not_double_count_or_formal_rows(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        service, adapter = _build_service(store, sid, grid, _RecordingInstrument())
        self.assertIs(service.checkpoint, adapter)

        raw = service.commit_raw_probe(1.0, -31.0, -30.0, -40.0)
        self.assertTrue(raw.accepted)
        self.assertFalse(raw.idempotent_duplicate)
        duplicate_raw = service.commit_raw_probe(1.0, -31.0, -30.0, -40.0)
        self.assertIsNotNone(duplicate_raw)
        self.assertFalse(duplicate_raw.accepted)
        self.assertTrue(duplicate_raw.idempotent_duplicate)
        self.assertEqual(
            len(self._points(store, sid, kind=POINT_KIND_DRIVER_RAW)), 1
        )
        self.assertEqual(store.read_progress(sid).committed_valid_points, 0)

        # 源功率不在目标输入网格内仍是独立 driver_raw_point，不增加目标进度。
        service.commit_raw_probe(1.0, -21.0, -20.0, -30.0)
        service.commit_raw_probe(1.0, -20.0, -19.0, -29.0)
        self.assertEqual(
            len(self._points(store, sid, kind=POINT_KIND_DRIVER_RAW)), 3
        )
        self.assertEqual(store.read_progress(sid).committed_valid_points, 0)

        first = service.commit_target_hit(1.0, -20.0, -21.0, -20.0, publish_progress=False)
        self.assertTrue(first.accepted)
        second = service.commit_target_hit(1.0, -20.0, -21.0, -20.0, publish_progress=False)
        self.assertIsNotNone(second)
        self.assertTrue(second.idempotent_duplicate)
        progress = store.read_progress(sid)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertEqual(
            progress.markers.completed_target_points, ((1.0, -20.0),)
        )
        self.assertEqual(progress.markers.completed_frequencies, ())

        # 超出既有实测容差的“命中”不得提交为 driver_target_point。
        before = store.load_task(sid).points
        with self.assertRaises(Exception):
            service.commit_target_hit(1.0, -19.0, -20.0, -18.5)
        self.assertEqual(store.load_task(sid).points, before)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 1)

        final = service.commit_target_hit(1.0, -19.0, -20.0, -19.0)
        self.assertTrue(final.accepted)
        progress_done = store.read_progress(sid)
        self.assertEqual(progress_done.committed_valid_points, 2)
        self.assertEqual(
            progress_done.markers.completed_frequencies, (1.0,)
        )
        self.assertEqual(
            progress_done.markers.completed_target_points,
            ((1.0, -20.0), (1.0, -19.0)),
        )

        # 完成后重试同一目标/源功率仍不重复计数，也不抛存储错误。
        after_complete = service.commit_target_hit(1.0, -19.0, -20.0, -19.0)
        self.assertIsNone(after_complete)
        after_raw = service.commit_raw_probe(1.0, -20.0, -19.0, -29.0)
        self.assertIsNone(after_raw)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 2)
        self.assertEqual(
            len(self._points(store, sid, kind=POINT_KIND_TARGET)), 2
        )
        payload = service._build_formal_payload_from_detail(store.load_task(sid))
        self.assertEqual(
            [row["target_input_power_dbm"] for row in payload["target_mapping"]["1.0"]],
            [-20.0, -19.0],
        )
        self.assertEqual(len(payload["target_mapping"]["1.0"]), 2)
        self.assertEqual(len({row["source_power_dbm"] for row in payload["raw_points"]["1.0"]}), 3)

    def test_only_complete_target_grid_marks_frequency_complete_and_closes_round(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        sink = _EventSink()
        service, _ = _build_service(
            store, sid, grid, _RecordingInstrument(), event_sink=sink
        )
        for source, output, raw in (
            (-31.0, -30.0, -40.0),
            (-21.0, -20.0, -30.0),
            (-20.0, -19.0, -29.0),
        ):
            service.commit_raw_probe(1.0, source, output, raw)

        service.commit_target_hit(1.0, -20.0, -21.0, -20.0)
        progress_one = store.read_progress(sid)
        self.assertEqual(progress_one.committed_valid_points, 1)
        self.assertEqual(progress_one.markers.completed_frequencies, ())
        self.assertFalse(
            progress_one.markers.is_frequency_group_complete(1.0, grid)
        )
        round_one = next(
            item for item in store.load_task(sid).rounds if item.scan_round == 1
        )
        self.assertEqual(round_one.status.value, "in_progress")
        self.assertIsNone(round_one.ended_at)
        with self.assertRaises(ResumeStoreError):
            store.read_formal_result_round(sid)
        self.assertFalse(service.is_formal_result_complete())
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

        sink.clear()
        service.commit_target_hit(1.0, -19.0, -20.0, -19.0)
        progress_done = store.read_progress(sid)
        self.assertEqual(progress_done.committed_valid_points, 2)
        self.assertEqual(progress_done.markers.completed_frequencies, (1.0,))
        self.assertEqual(
            progress_done.markers.completed_target_points,
            ((1.0, -20.0), (1.0, -19.0)),
        )
        round_done = next(
            item for item in store.load_task(sid).rounds if item.scan_round == 1
        )
        self.assertEqual(round_done.status.value, "completed")
        self.assertIsNotNone(round_done.ended_at)
        self.assertEqual(
            store.read_formal_result_round(sid), round_done
        )
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        detail_done = store.load_task(sid)
        for delivery_status in (
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
        ):
            detail_at_status = replace(
                detail_done,
                summary=replace(
                    detail_done.summary, delivery_status=delivery_status
                ),
            )
            self.assertEqual(
                detail_at_status.formal_result_round,
                round_done,
                f"交付态 {delivery_status.value} 仍应保留正式轮次只读展示",
            )
        assessment = evaluate_measurement_completion(
            markers=progress_done.markers,
            grid=grid,
            progress=progress_done,
            rounds=detail_done.rounds,
            protection=store.read_summary(sid).protection,
            points=detail_done.points,
        )
        self.assertTrue(assessment.measurement_complete)
        self.assertTrue(service.is_formal_result_complete())
        self.assertEqual(len(sink.of_type(ProgressEvent)), 1)
        self.assertAlmostEqual(sink.of_type(ProgressEvent)[0].fraction, 1.0)

    def test_storage_failure_emits_alarm_shutdown_and_calls_safety_cleanup(self):
        for use_external_adapter in (True, False):
            with self.subTest(use_external_adapter=use_external_adapter):
                db = Path(self._tmp.name) / f"storage-{use_external_adapter}.sqlite3"
                store = SqliteResumeStore.for_production(db)
                sid, grid = _make_task(
                    store, frequencies=(1.0,), targets=(-20.0, -19.0)
                )
                seeder, _ = _build_service(
                    store, sid, grid, _RecordingInstrument()
                )
                seeder.commit_raw_probe(1.0, -31.0, -30.0, -40.0)
                seeder.commit_raw_probe(1.0, -30.0, -29.0, -39.0)
                before_progress = store.read_progress(sid)
                before_points = store.load_task(sid).points
                before_summary = store.read_summary(sid)

                sink = _EventSink()
                token = CancellationToken()
                instrument = _RecordingInstrument(
                    lambda _frequency, source: source + 1.0
                )
                cleanup = RecordingSafetyCleanup()
                if use_external_adapter:
                    adapter = PointCommitAdapter(
                        store, stage_task_id=sid, event_sink=sink
                    )
                    service, _ = _build_service(
                        store,
                        sid,
                        grid,
                        instrument,
                        event_sink=sink,
                        token=token,
                        checkpoint=adapter,
                        safety_cleanup=cleanup,
                    )
                else:
                    service, _ = _build_service(
                        store,
                        sid,
                        grid,
                        instrument,
                        event_sink=sink,
                        token=token,
                        safety_cleanup=cleanup,
                    )
                adapter = service.checkpoint
                sink.clear()

                with patch.object(
                    store,
                    "_write_progress",
                    side_effect=ResumeStoreError("injected disk write failure"),
                ):
                    with self.assertRaises(ResumeStoreError):
                        service.run()

                after_progress = store.read_progress(sid)
                self.assertEqual(store.load_task(sid).points, before_points)
                self.assertEqual(len(store.load_task(sid).points), 2)
                self.assertEqual(
                    after_progress.committed_valid_points,
                    before_progress.committed_valid_points,
                )
                self.assertEqual(after_progress.markers, before_progress.markers)
                self.assertEqual(after_progress.scan_round, before_progress.scan_round)
                self.assertEqual(
                    after_progress.last_committed, before_progress.last_committed
                )
                self.assertEqual(store.read_summary(sid).delivery_status, before_summary.delivery_status)
                self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
                self.assertFalse(service.is_formal_result_complete())

                failure = adapter.last_storage_failure
                self.assertIsNotNone(failure)
                self.assertEqual(failure.last_committed, before_progress.last_committed)
                self.assertEqual(failure.progress, before_progress)
                self.assertIsNotNone(failure.point)
                self.assertEqual(failure.point.kind, POINT_KIND_DRIVER_RAW)
                self.assertTrue(token.is_cancelled)
                self.assertEqual(
                    token.reason.split(":")[0], "checkpoint_storage_failure"
                )
                error_messages = [
                    event
                    for event in sink.of_type(MessageEvent)
                    if event.level == "error"
                ]
                self.assertEqual(
                    len(error_messages), 1, "存储失败必须恰好产出一等 error 报警"
                )
                self.assertIn("last committed position", error_messages[0].message)
                self.assertEqual(sink.of_type(RealtimeDataEvent), [])
                self.assertEqual(sink.of_type(ProgressEvent), [])
                self.assertGreaterEqual(len(cleanup.calls), 1)
                self.assertGreaterEqual(instrument.rf_off_calls, 1)
                self.assertIsNotNone(service.last_cleanup_record)
                self.assertTrue(service.last_cleanup_record.succeeded)

    def test_delivery_transition_failure_emits_alarm_shutdown_and_cleans_up(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument(lambda _frequency, source: source + 1.0)
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "transition_delivery_status",
            side_effect=ResumeStoreError("injected delivery transition failure"),
        ):
            with self.assertRaisesRegex(
                ResumeStoreError, "injected delivery transition failure"
            ):
                service.run()

        errors = [
            event
            for event in sink.of_type(MessageEvent)
            if event.level == "error"
        ]
        self.assertEqual(len(errors), 1)
        self.assertIn("last committed position", errors[0].message)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertGreaterEqual(instrument.rf_off_calls, 1)
        self.assertIsNotNone(service.last_cleanup_record)
        self.assertTrue(service.last_cleanup_record.succeeded)

    def test_sqlite_transition_failure_is_reported_and_wrapped(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument(lambda _frequency, source: source + 1.0)
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "transition_delivery_status",
            side_effect=ResumeStoreError("disk I/O error"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "disk I/O error"):
                service.run()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("last committed position", errors[0].message)
        self.assertTrue(token.is_cancelled)
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_broken_alarm_sink_does_not_replace_store_error_or_skip_stop(self):
        class BrokenSink:
            def publish(self, _event):
                raise RuntimeError("alarm transport failed")

        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = BrokenSink()
        token = CancellationToken()
        instrument = _RecordingInstrument(lambda _frequency, source: source + 1.0)
        cleanup = RecordingSafetyCleanup()
        adapter = PointCommitAdapter(store, stage_task_id=sid, event_sink=sink)
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            checkpoint=adapter,
            safety_cleanup=cleanup,
        )

        with patch.object(
            store,
            "_write_progress",
            side_effect=ResumeStoreError("primary write failure"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "primary write failure"):
                service.run()

        self.assertTrue(token.is_cancelled)
        self.assertFalse(adapter.last_storage_failure_alarm_published)
        self.assertTrue(adapter.last_storage_failure.callback_errors)
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_finalize_existing_failure_reports_and_cleans_up(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            frequency=1.0,
        )
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument()
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "_require_current_schema_version",
            side_effect=sqlite3.OperationalError("injected finalize existing failure"),
        ):
            with self.assertRaisesRegex(
                ResumeStoreError, "injected finalize existing failure"
            ):
                service.run()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(instrument.measured_frequencies, [])
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_resume_plan_read_failure_reports_stop_and_cleanup(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument()
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "read_summary",
            side_effect=ResumeStoreError("injected summary read failure"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "summary read failure"):
                service.run()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(instrument.measured_frequencies, [])
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_formal_completion_read_failure_is_not_reported_as_incomplete(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        service, _ = _build_service(
            store,
            sid,
            grid,
            _RecordingInstrument(),
            event_sink=sink,
            token=token,
        )
        sink.clear()

        with patch.object(
            store,
            "load_task",
            side_effect=ResumeStoreError("injected formal read failure"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "formal read failure"):
                service.is_formal_result_complete()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(token.is_cancelled)

    def test_pre_cancelled_resume_records_cleanup_without_starting_instrument(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        token = CancellationToken()
        token.request_stop(reason="already cancelled")
        instrument = _RecordingInstrument()
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            token=token,
            safety_cleanup=cleanup,
        )

        with self.assertRaises(MeasurementCancelled):
            service.run()

        self.assertEqual(instrument.measured_frequencies, [])
        self.assertEqual(instrument.rf_on_calls, 0)
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)
        self.assertTrue(service.last_cleanup_record.succeeded)

    def test_protection_read_only_and_stage_identity_reject_before_instrument(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        seed, _ = _build_service(store, sid, grid, _RecordingInstrument())
        seed.commit_raw_probe(1.0, -31.0, -30.0, -40.0)

        readonly = self._open_store(read_only=True)
        instrument = _RecordingInstrument()
        service, _ = _build_service(readonly, sid, grid, instrument)
        with self.assertRaises(Exception):
            service.run()
        self.assertEqual(instrument.measured_frequencies, [])

        other_sid = build_stage_task_id(OTHER_RUN_ID, "driver_mapping")
        adapter = PointCommitAdapter(store, stage_task_id=other_sid)
        with self.assertRaises(ValueError):
            _build_service(
                store, sid, grid, _RecordingInstrument(), checkpoint=adapter
            )

    def test_use_case_resume_saves_one_formal_result_from_completed_rounds(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0,)
        )
        evidence = _c1_evidence(
            "use_case_resume_unique_formal_publish",
            test="test_use_case_resume_saves_one_formal_result_from_completed_rounds",
            scenario={
                "description": "单频点单目标第3次测量中断后经用例恢复，仅发布一次正式结果且新轮首点重测",
                "frequencies": [1.0],
                "targets": [-20.0],
                "response": "source + 0.5",
                "injected_failure": "第 3 次测量抛 RuntimeError('通信中断')",
            },
        )
        instrument = _RecordingInstrument(lambda _frequency, source: source + 0.5)
        counter = {"count": 0}
        original_measure = instrument.measure_power_with_average

        def fail_third_measurement():
            counter["count"] += 1
            if counter["count"] == 3:
                raise RuntimeError("通信中断")
            return original_measure()

        instrument.measure_power_with_average = fail_third_measurement
        first_uc, first_recorder, first_repo, _ = _build_use_case(
            store, sid, grid, instrument
        )
        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            first_uc.measure_all_frequencies()
        self.assertEqual(first_repo.calls, [])
        if evidence is not None:
            evidence.snapshot_database("before_resume", self.db_path)
            detail_before = store.load_task(sid)
            progress_before = store.read_progress(sid)
            evidence.record_archive_state(
                "before_resume",
                detail=detail_before,
                progress=progress_before,
                summary=store.read_summary(sid),
            )
            evidence.record_ports("first_run_interrupted", instrument)
            evidence.observe_formal_result_round(
                "before_resume_formal_result_round", store, sid
            )
            evidence.observe_publish(
                "first_run_failed_before_formal_publish",
                stage_repository_call_count=len(first_repo.calls),
                recorder_completed_count=len(first_recorder.completed),
                recorder_partials_count=len(first_recorder.partials),
                recorder_failed=[
                    {"stage": _c1_json_value(stage), "error": error}
                    for stage, error in first_recorder.failed
                ],
                is_formal_result_complete=first_uc._service.is_formal_result_complete(),
            )

        reopened = self._open_store()
        instrument2 = _RecordingInstrument(lambda _frequency, source: source + 0.5)
        second_uc, second_recorder, second_repo, _ = _build_use_case(
            reopened, sid, grid, instrument2
        )
        result = second_uc.measure_all_frequencies()
        self.assertEqual(result.status.value, "completed")
        self.assertEqual(len(second_repo.calls), 1)
        self.assertEqual(second_repo.calls[0][0], MeasurementStage.DRIVER_MAPPING)
        saved = second_repo.calls[0][1]
        self.assertEqual(
            saved.target_points[0].target_input_power_dbm, -20.0
        )
        self.assertEqual(
            [stage for stage, _reference, _kwargs in second_recorder.completed],
            ["driver_mapping"],
        )
        self.assertEqual(first_recorder.completed, [])
        self.assertTrue(second_uc._service.is_formal_result_complete())
        progress = reopened.read_progress(sid)
        self.assertEqual(progress.scan_round, 2)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertEqual(progress.markers.completed_frequencies, (1.0,))
        self.assertEqual(
            reopened.read_formal_result_round(sid).scan_round, 2
        )
        if evidence is not None:
            evidence.snapshot_database("after_resume", self.db_path)
            detail_after = reopened.load_task(sid)
            progress_after = reopened.read_progress(sid)
            evidence.record_archive_state(
                "after_resume",
                detail=detail_after,
                progress=progress_after,
                summary=reopened.read_summary(sid),
            )
            evidence.record_ports("second_run_resume", instrument2)
            evidence.observe(
                "new_round_first_measurement",
                first_measurement=(
                    None
                    if not instrument2.measurements
                    else instrument2.measurements[0]
                ),
                measurements=instrument2.measurements,
                measured_frequencies=instrument2.measured_frequencies,
            )
            evidence.observe_formal_result_round(
                "after_resume_formal_result_round", reopened, sid
            )
            evidence.observe_publish(
                "second_run_published_formal_result",
                stage_repository_call_count=len(second_repo.calls),
                stage_repository_calls=[
                    {
                        "stage": _c1_json_value(stage),
                        "measurement_id": getattr(
                            result_value, "measurement_id", None
                        ),
                        "result": (
                            _c1_json_value(result_value.to_dict())
                            if hasattr(result_value, "to_dict")
                            else None
                        ),
                    }
                    for stage, result_value in second_repo.calls
                ],
                recorder_completed_count=len(second_recorder.completed),
                recorder_completed=[
                    {
                        "stage": _c1_json_value(stage),
                        "result_path": details.get("result_path"),
                        "reference": _c1_json_value(reference),
                    }
                    for stage, reference, details in second_recorder.completed
                ],
                first_run_stage_repository_calls=len(first_repo.calls),
                first_run_recorder_completed_count=len(
                    first_recorder.completed
                ),
                is_formal_result_complete=second_uc._service.is_formal_result_complete(),
                delivery_status=_c1_json_value(
                    reopened.read_summary(sid).delivery_status
                ),
                progress=_c1_progress_snapshot(progress_after),
            )

    def test_resume_old_archive_without_round_state_starts_new_round_without_backfill(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        evidence = _c1_evidence(
            "old_archive_missing_round_state_new_round_without_backfill",
            test="test_resume_old_archive_without_round_state_starts_new_round_without_backfill",
            scenario={
                "description": "旧档仅有轮1点事实而缺失轮次登记；不推断/不回填，续测从轮2新起点重测且旧点保留",
                "frequencies": [1.0],
                "targets": [-20.0, -19.0],
                "old_round_1_targets": [-20.0],
                "response": "source + 3.0",
            },
        )
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            frequency=1.0,
            include_raw=True,
            include_targets=True,
            targets=(-20.0,),
            close_round=False,
        )
        # 模拟旧档：点事实保留但缺少扫描轮次登记；缺失状态只能只读兼容，不能推断或回填。
        with store._transaction() as connection:
            connection.execute(
                "DELETE FROM scan_rounds WHERE stage_task_id = ?", (sid,)
            )
        readonly = self._open_store(read_only=True)
        old_detail = readonly.load_task(sid)
        self.assertEqual(old_detail.rounds, ())
        self.assertTrue(old_detail.points)
        old_snapshot = [
            (item.point.logical_key, dict(item.values))
            for item in old_detail.points
        ]

        service_ro, _ = _build_service(
            readonly, sid, grid, _RecordingInstrument()
        )
        self.assertEqual(
            service_ro._completed_frequency_rounds(old_detail), {}
        )
        self.assertFalse(service_ro.is_formal_result_complete())

        # 直接向缺失轮次状态的旧轮写入或补写轮次行都必须被拒绝且不改档。
        markers = CompletionMarkers(stage_task_id=sid, scan_round=1)
        old_round = ScanRound(
            stage_task_id=sid,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
            ended_at=None,
        )
        old_raw = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type="driver_power_mapping",
                scan_round=1,
                frequency_ghz=1.0,
                kind=POINT_KIND_DRIVER_RAW,
                source_power_dbm=-55.0,
            ),
            values={
                "source_power_dbm": -55.0,
                "driver_output_power_dbm": -54.0,
                "gain_db": 1.0,
                "analyzer_raw_dbm": -64.0,
            },
            valid=True,
            complete=True,
        )
        with self.assertRaisesRegex(
            ResumeStoreError, "旧存档缺少扫描轮次登记"
        ):
            store.commit_point(
                sid, old_raw, markers=markers, scan_round=old_round
            )
        closed_old_round = ScanRound(
            stage_task_id=sid,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            started_at=CREATED_AT,
            ended_at=ROUND_ENDED,
        )
        with self.assertRaisesRegex(
            ResumeStoreError, "旧存档缺少扫描轮次登记"
        ):
            store.save_scan_round(sid, closed_old_round)
        self.assertEqual(readonly.load_task(sid).rounds, ())
        self.assertEqual(
            [
                (item.point.logical_key, dict(item.values))
                for item in readonly.load_task(sid).points
            ],
            old_snapshot,
        )
        if evidence is not None:
            evidence.snapshot_database("before_resume", self.db_path)
            detail_before = readonly.load_task(sid)
            evidence.record_archive_state(
                "before_resume",
                detail=detail_before,
                progress=readonly.read_progress(sid),
                summary=readonly.read_summary(sid),
            )
            evidence.observe_formal_result_round(
                "before_resume_formal_result_round", readonly, sid
            )
            evidence.observe_publish(
                "before_resume_old_archive_state",
                rounds=[_c1_round_snapshot(r) for r in detail_before.rounds],
                point_count=len(detail_before.points),
                completed_frequency_rounds={
                    str(key): value
                    for key, value in service_ro._completed_frequency_rounds(
                        detail_before
                    ).items()
                },
                is_formal_result_complete=service_ro.is_formal_result_complete(),
                backfill_commit_rejected=True,
                backfill_round_rejected=True,
            )

        # 续测从新轮起点重新测量；旧点保留在存档，不进入新轮正式结果。
        instrument = _RecordingInstrument(
            lambda _frequency, source: source + 3.0
        )
        service, _ = _build_service(store, sid, grid, instrument)
        payload = service.run()

        self.assertEqual(set(instrument.measured_frequencies), {1.0})
        detail_after = store.load_task(sid)
        progress_after = store.read_progress(sid)
        self.assertEqual(progress_after.scan_round, 2)
        self.assertEqual(
            [item.scan_round for item in detail_after.rounds], [2]
        )
        self.assertEqual(
            detail_after.rounds[0].status, ScanRoundStatus.COMPLETED
        )
        old_points_after = [
            item for item in detail_after.points if item.point.scan_round == 1
        ]
        self.assertEqual(
            [
                (item.point.logical_key, dict(item.values))
                for item in old_points_after
            ],
            old_snapshot,
            "旧档缺失轮次状态不得被回填或改写",
        )
        round2_points = [
            item for item in detail_after.points if item.point.scan_round == 2
        ]
        self.assertTrue(round2_points)
        self.assertEqual(
            {item.point.frequency_ghz for item in round2_points}, {1.0}
        )
        self.assertEqual(
            {row["source_power_dbm"] for row in payload["target_mapping"]["1.0"]},
            {-23.0, -22.0},
        )
        self.assertEqual(
            {
                row["source_power_dbm"]
                for row in payload["raw_points"]["1.0"]
            },
            {
                item.values["source_power_dbm"]
                for item in round2_points
                if item.point.kind == POINT_KIND_DRIVER_RAW
            },
            "正式 raw_points 只能来自新轮，旧轮探测不得混入",
        )
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        if evidence is not None:
            evidence.snapshot_database("after_resume", self.db_path)
            evidence.record_archive_state(
                "after_resume",
                detail=detail_after,
                progress=progress_after,
                summary=store.read_summary(sid),
            )
            evidence.record_ports("resume_new_round", instrument)
            evidence.observe(
                "new_round_first_measurement",
                first_measurement=(
                    None
                    if not instrument.measurements
                    else instrument.measurements[0]
                ),
                measured_frequencies=instrument.measured_frequencies,
            )
            evidence.observe_formal_result_round(
                "after_resume_formal_result_round", store, sid
            )
            evidence.observe_publish(
                "after_resume_state",
                rounds=[
                    _c1_round_snapshot(r) for r in detail_after.rounds
                ],
                old_points_preserved=old_snapshot,
                old_points_after=old_points_after,
                payload_target_sources=sorted(
                    row["source_power_dbm"]
                    for row in payload["target_mapping"]["1.0"]
                ),
                payload_raw_sources=sorted(
                    row["source_power_dbm"]
                    for row in payload["raw_points"]["1.0"]
                ),
                is_formal_result_complete=service.is_formal_result_complete(),
                delivery_status=_c1_json_value(
                    store.read_summary(sid).delivery_status
                ),
            )

    def test_resume_does_not_fallback_when_latest_point_round_lacks_round_status(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0,)
        )
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            frequency=1.0,
            close_round=True,
        )
        seed_service, _ = _build_service(store, sid, grid, _RecordingInstrument())
        self.assertEqual(
            seed_service._completed_frequency_rounds(store.load_task(sid)),
            {1.0: 1},
        )
        store.commit_point(
            sid,
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="driver_power_mapping",
                    scan_round=2,
                    frequency_ghz=1.0,
                    kind=POINT_KIND_DRIVER_RAW,
                    source_power_dbm=-40.0,
                ),
                values={
                    "source_power_dbm": -40.0,
                    "driver_output_power_dbm": -39.0,
                    "gain_db": 1.0,
                    "analyzer_raw_dbm": -49.0,
                },
                valid=True,
                complete=True,
            ),
            markers=CompletionMarkers(stage_task_id=sid, scan_round=2),
            scan_round=ScanRound(
                stage_task_id=sid,
                scan_round=2,
                status=ScanRoundStatus.IN_PROGRESS,
                started_at=CREATED_AT,
                ended_at=None,
            ),
        )
        with store._transaction() as connection:
            connection.execute(
                "DELETE FROM scan_rounds WHERE stage_task_id = ? AND scan_round = 2",
                (sid,),
            )

        detail_old = store.load_task(sid)
        service, _ = _build_service(
            store,
            sid,
            grid,
            _RecordingInstrument(lambda _frequency, source: source + 2.0),
        )
        self.assertEqual(
            service._completed_frequency_rounds(detail_old),
            {},
            "更高位置的点缺少轮次状态时不得回退到旧完整轮",
        )
        self.assertFalse(service.is_formal_result_complete())
        with self.assertRaises(ResumeStoreError):
            store.read_formal_result_round(sid)

        instrument = _RecordingInstrument(
            lambda _frequency, source: source + 2.0
        )
        service_run, _ = _build_service(store, sid, grid, instrument)
        payload = service_run.run()
        detail_after = store.load_task(sid)
        self.assertEqual(store.read_progress(sid).scan_round, 3)
        self.assertEqual(
            [item.scan_round for item in detail_after.rounds], [1, 3]
        )
        old_round2 = [
            item for item in detail_after.points if item.point.scan_round == 2
        ]
        self.assertEqual(len(old_round2), 1)
        self.assertEqual(old_round2[0].values["source_power_dbm"], -40.0)
        self.assertEqual(
            {row["source_power_dbm"] for row in payload["target_mapping"]["1.0"]},
            {-22.0},
        )
        self.assertEqual(
            store.read_formal_result_round(sid).scan_round, 3
        )

    def test_single_frequency_multi_target_resume_after_interruptions_starts_from_new_round(self):
        scenarios = (
            ("before_first_raw_commit", 1, 1, 0, 0),
            ("after_first_raw_before_target_commit", 2, 2, 1, 0),
            ("after_first_target_hit", 3, 2, 2, 1),
        )
        for label, fail_at, expected_round, old_raw_count, old_target_count in scenarios:
            with self.subTest(scenario=label):
                db_dir = Path(self._tmp.name) / label
                db_dir.mkdir()
                db_path = db_dir / "resume.sqlite3"
                store = SqliteResumeStore.for_production(db_path)
                sid, grid = _make_task(
                    store,
                    frequencies=(1.0,),
                    targets=(-20.0, -19.0),
                )
                evidence = _c1_evidence(
                    f"single_frequency_multi_target_{label}",
                    test="test_single_frequency_multi_target_resume_after_interruptions_starts_from_new_round",
                    scenario={
                        "description": "单频点双目标在指定中断边界失败后，续测从新轮起点重测且旧点保留",
                        "scenario_label": label,
                        "fail_at_measurement_count": fail_at,
                        "expected_resume_round": expected_round,
                        "expected_old_raw_count": old_raw_count,
                        "expected_old_target_count": old_target_count,
                        "frequencies": [1.0],
                        "targets": [-20.0, -19.0],
                        "response": "首轮 source + 1.0；续测 source + 3.0",
                        "injected_failure": (
                            f"frequency 1.0 第 {fail_at} 次测量抛 RuntimeError('读数中断')"
                        ),
                    },
                )

                def fail_measurement(inst, _fail_at=fail_at):
                    if inst.frequency_counts.get(1.0) == _fail_at:
                        raise RuntimeError("读数中断")

                first = _RecordingInstrument(
                    lambda _frequency, source: source + 1.0,
                    on_measure=fail_measurement,
                )
                service_first, _ = _build_service(
                    store, sid, grid, first
                )
                with self.assertRaisesRegex(RuntimeError, "读数中断"):
                    service_first.run()

                reopened = SqliteResumeStore.for_production(db_path)
                readonly = SqliteResumeStore.for_production(
                    db_path, read_only=True, create_schema=False
                )
                old_detail = readonly.load_task(sid)
                old_points = [
                    (item.point.logical_key, dict(item.values))
                    for item in old_detail.points
                ]
                self.assertEqual(
                    len(
                        [
                            item
                            for item in old_detail.points
                            if item.point.kind == POINT_KIND_DRIVER_RAW
                        ]
                    ),
                    old_raw_count,
                )
                self.assertEqual(
                    len(
                        [
                            item
                            for item in old_detail.points
                            if item.point.kind == POINT_KIND_TARGET
                        ]
                    ),
                    old_target_count,
                )
                old_rounds = old_detail.rounds
                if evidence is not None:
                    evidence.snapshot_database("before_resume", db_path)
                    evidence.record_archive_state(
                        "before_resume",
                        detail=old_detail,
                        progress=readonly.read_progress(sid),
                        summary=readonly.read_summary(sid),
                    )
                    evidence.record_ports("first_run_interrupted", first)
                    evidence.observe_formal_result_round(
                        "before_resume_formal_result_round", readonly, sid
                    )
                    evidence.observe_publish(
                        "before_resume_state",
                        old_rounds=[
                            _c1_round_snapshot(r)
                            for r in old_detail.rounds
                        ],
                        old_points=old_points,
                        delivery_status=_c1_json_value(
                            readonly.read_summary(sid).delivery_status
                        ),
                    )

                second = _RecordingInstrument(
                    lambda _frequency, source: source + 3.0
                )
                service_second, _ = _build_service(
                    reopened, sid, grid, second
                )
                payload = service_second.run()

                self.assertTrue(second.measurements)
                self.assertEqual(
                    second.measurements[0][1], -31.0,
                    "新轮首笔探测必须从该频点新轮起点重新开始",
                )
                self.assertEqual(
                    set(second.measured_frequencies), {1.0}
                )
                detail_after = reopened.load_task(sid)
                self.assertEqual(
                    reopened.read_progress(sid).scan_round,
                    expected_round,
                )
                if old_points:
                    old_after = [
                        (item.point.logical_key, dict(item.values))
                        for item in detail_after.points
                        if item.point.scan_round == 1
                    ]
                    self.assertEqual(
                        old_after, old_points, "旧轮已提交点必须原样保留只读"
                    )
                for old_round in old_rounds:
                    current_old = next(
                        (
                            item
                            for item in detail_after.rounds
                            if item.scan_round == old_round.scan_round
                        ),
                        None,
                    )
                    self.assertEqual(current_old, old_round)
                new_round_points = [
                    item
                    for item in detail_after.points
                    if item.point.scan_round == expected_round
                ]
                self.assertTrue(new_round_points)
                new_raw_points = [
                    item
                    for item in new_round_points
                    if item.point.kind == POINT_KIND_DRIVER_RAW
                ]
                new_target_points = [
                    item
                    for item in new_round_points
                    if item.point.kind == POINT_KIND_TARGET
                ]
                self.assertTrue(new_raw_points)
                self.assertEqual(
                    {item.point.target_input_dbm for item in new_target_points},
                    {-20.0, -19.0},
                )
                self.assertEqual(
                    len(payload["raw_points"]["1.0"]), len(new_raw_points)
                )
                self.assertEqual(
                    {
                        row["source_power_dbm"]
                        for row in payload["raw_points"]["1.0"]
                    },
                    {
                        item.values["source_power_dbm"]
                        for item in new_raw_points
                    },
                )
                self.assertEqual(
                    len(payload["target_mapping"]["1.0"]),
                    len(new_target_points),
                )
                self.assertEqual(
                    {
                        row["source_power_dbm"]
                        for row in payload["target_mapping"]["1.0"]
                    },
                    {
                        item.values["source_power_dbm"]
                        for item in new_target_points
                    },
                )
                self.assertEqual(
                    {
                        row["source_power_dbm"]
                        for row in payload["target_mapping"]["1.0"]
                    },
                    {-23.0, -22.0},
                    "正式目标表只能来自新轮目标命中",
                )
                self.assertEqual(
                    set(
                        row["target_input_power_dbm"]
                        for row in payload["target_mapping"]["1.0"]
                    ),
                    {-20.0, -19.0},
                )
                self.assertEqual(
                    reopened.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                if evidence is not None:
                    evidence.snapshot_database("after_resume", db_path)
                    progress_after = reopened.read_progress(sid)
                    evidence.record_archive_state(
                        "after_resume",
                        detail=detail_after,
                        progress=progress_after,
                        summary=reopened.read_summary(sid),
                    )
                    evidence.record_ports("second_run_resume", second)
                    evidence.observe(
                        "new_round_first_measurement",
                        first_measurement=second.measurements[0],
                        measurements=second.measurements,
                        measured_frequencies=second.measured_frequencies,
                        frequency_counts={
                            str(key): value
                            for key, value in sorted(
                                second.frequency_counts.items()
                            )
                        },
                    )
                    evidence.observe_formal_result_round(
                        "after_resume_formal_result_round", reopened, sid
                    )
                    evidence.observe_publish(
                        "after_resume_state",
                        scan_round=progress_after.scan_round,
                        old_points_before=old_points,
                        old_points_after=[
                            _c1_point_snapshot(item)
                            for item in detail_after.points
                            if item.point.scan_round == 1
                        ],
                        new_round_raw_sources=sorted(
                            item.values["source_power_dbm"]
                            for item in new_raw_points
                        ),
                        new_round_target_sources=sorted(
                            item.values["source_power_dbm"]
                            for item in new_target_points
                        ),
                        payload_target_sources=sorted(
                            row["source_power_dbm"]
                            for row in payload["target_mapping"]["1.0"]
                        ),
                        payload_raw_sources=sorted(
                            row["source_power_dbm"]
                            for row in payload["raw_points"]["1.0"]
                        ),
                        is_formal_result_complete=service_second.is_formal_result_complete(),
                        delivery_status=_c1_json_value(
                            reopened.read_summary(sid).delivery_status
                        ),
                    )

    def test_closed_and_publish_only_resume_uses_zero_measurements(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0, 2.0), targets=(-20.0, -19.0)
        )
        evidence = _c1_evidence(
            "publish_only_closed_resume_zero_measurements",
            test="test_closed_and_publish_only_resume_uses_zero_measurements",
            scenario={
                "description": "双频点已分别由轮1/轮2闭合，仅发布/已完成恢复均零采点、零上电且存储不变",
                "frequencies": [1.0, 2.0],
                "targets": [-20.0, -19.0],
                "round_1_frequency": 1.0,
                "round_2_frequency": 2.0,
                "injected_failure": None,
            },
        )
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            frequency=1.0,
            close_round=True,
        )
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=2,
            status=ScanRoundStatus.COMPLETED,
            frequency=2.0,
            close_round=True,
        )
        if evidence is not None:
            detail_seed = store.load_task(sid)
            evidence.snapshot_database(
                "before_publish_only_resume", self.db_path
            )
            evidence.record_archive_state(
                "before_publish_only_resume",
                detail=detail_seed,
                progress=store.read_progress(sid),
                summary=store.read_summary(sid),
            )
            evidence.observe_formal_result_round(
                "before_publish_only_formal_result_round", store, sid
            )
            evidence.observe_publish(
                "before_publish_only_state",
                formal_result_round=(
                    None
                    if detail_seed.formal_result_round is None
                    else detail_seed.formal_result_round.scan_round
                ),
                delivery_status=_c1_json_value(
                    store.read_summary(sid).delivery_status
                ),
            )

        instrument = _RecordingInstrument()
        service, _ = _build_service(store, sid, grid, instrument)
        self.assertEqual(service._plan_resume().mode, "finalize_existing")
        payload = service.run()
        self.assertEqual(instrument.measured_frequencies, [])
        self.assertEqual(instrument.rf_on_calls, 0)
        self.assertNotIn(("setup_driver",), instrument.operations)
        self.assertNotIn(("power_on_driver",), instrument.operations)
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        self.assertEqual(
            set(payload["target_mapping"]), {"1.0", "2.0"}
        )
        before_detail = store.load_task(sid)
        before_progress = store.read_progress(sid)
        if evidence is not None:
            evidence.snapshot_database(
                "after_publish_only_resume", self.db_path
            )
            evidence.record_archive_state(
                "after_publish_only_resume",
                detail=before_detail,
                progress=before_progress,
                summary=store.read_summary(sid),
            )
            evidence.record_ports("publish_only_resume", instrument)
            evidence.observe_formal_result_round(
                "after_publish_only_formal_result_round", store, sid
            )
            evidence.observe_publish(
                "after_publish_only_state",
                plan_mode="finalize_existing",
                measured_frequencies=instrument.measured_frequencies,
                rf_on_calls=instrument.rf_on_calls,
                operations=instrument.operations,
                payload_target_mapping_sources={
                    frequency: sorted(
                        row["source_power_dbm"] for row in rows
                    )
                    for frequency, rows in payload["target_mapping"].items()
                },
                payload_raw_point_sources={
                    frequency: sorted(
                        row["source_power_dbm"] for row in rows
                    )
                    for frequency, rows in payload["raw_points"].items()
                },
                is_formal_result_complete=service.is_formal_result_complete(),
                delivery_status=_c1_json_value(
                    store.read_summary(sid).delivery_status
                ),
                progress=_c1_progress_snapshot(before_progress),
            )

        instrument2 = _RecordingInstrument()
        service2, _ = _build_service(
            self._open_store(), sid, grid, instrument2
        )
        self.assertEqual(service2._plan_resume().mode, "complete_existing")
        repeated = service2.run()
        self.assertEqual(repeated, payload)
        self.assertEqual(instrument2.measured_frequencies, [])
        self.assertEqual(instrument2.rf_on_calls, 0)
        self.assertNotIn(("setup_driver",), instrument2.operations)
        self.assertNotIn(("power_on_driver",), instrument2.operations)
        self.assertEqual(store.load_task(sid), before_detail)
        self.assertEqual(store.read_progress(sid), before_progress)
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

        readonly = self._open_store(read_only=True)
        instrument3 = _RecordingInstrument()
        service3, _ = _build_service(
            readonly, sid, grid, instrument3
        )
        self.assertEqual(service3._plan_resume().mode, "complete_existing")
        self.assertEqual(service3.run(), payload)
        self.assertEqual(instrument3.measured_frequencies, [])
        self.assertEqual(instrument3.rf_on_calls, 0)
        self.assertNotIn(("setup_driver",), instrument3.operations)
        self.assertNotIn(("power_on_driver",), instrument3.operations)
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        if evidence is not None:
            evidence.record_ports(
                "idempotent_complete_existing_repeat", instrument2
            )
            evidence.record_ports(
                "readonly_complete_existing_repeat", instrument3
            )
            evidence.snapshot_database("after_zero_measurement_repeats", self.db_path)
            evidence.record_archive_state(
                "after_zero_measurement_repeats",
                detail=store.load_task(sid),
                progress=store.read_progress(sid),
                summary=store.read_summary(sid),
            )
            evidence.observe_publish(
                "after_zero_measurement_repeats_state",
                repeated_payload_equal=repeated == payload,
                readonly_payload_equal=True,
                repeat_measured_frequencies=instrument2.measured_frequencies,
                repeat_rf_on_calls=instrument2.rf_on_calls,
                readonly_measured_frequencies=instrument3.measured_frequencies,
                readonly_rf_on_calls=instrument3.rf_on_calls,
                delivery_status=_c1_json_value(
                    store.read_summary(sid).delivery_status
                ),
            )


class DriverMappingC2AlignmentTests(_TempStoreMixin, unittest.TestCase):
    """C2：安全门起点推导与服务真实计划共享同一轮次公式。"""

    def test_c2_safety_gate_start_round_matches_service_plan_on_old_archive(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=4,
            status=ScanRoundStatus.IN_PROGRESS,
            frequency=1.0,
            include_raw=True,
            include_targets=True,
            close_round=False,
        )
        with store._transaction() as connection:
            connection.execute(
                "DELETE FROM scan_rounds WHERE stage_task_id = ? AND scan_round = 4",
                (sid,),
            )
        summary = store.read_summary(sid)
        self.assertEqual(summary.progress.scan_round, 4)
        service, _ = _build_service(store, sid, grid, _RecordingInstrument())
        plan = service._plan_resume()
        self.assertEqual(plan.mode, "run")
        service_round = plan.frequency_rounds[0][1]
        self.assertEqual(service_round, 5)
        start = ResumeSafetyGate._compute_service_aligned_start(
            sid, "driver_mapping", store, summary, grid
        )
        self.assertIsNotNone(start)
        self.assertEqual(start.scan_round, service_round)
        self.assertEqual(start.frequency_ghz, 1.0)
        self.assertEqual(start.target_input_dbm, -20.0)
        self.assertEqual(start.reason, "unfinished_frequency_group")

        # 进度轮 > 1 但库内无点/轮次行时，服务与安全门仍一致从进度轮之后开新轮。
        replay_dir = Path(self._tmp.name) / "progress_only"
        replay_dir.mkdir()
        store2 = SqliteResumeStore.for_production(replay_dir / "resume.sqlite3")
        sid2, grid2 = _make_task(
            store2, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        _commit_driver_round_frequency(
            store2,
            sid2,
            grid2,
            scan_round=3,
            status=ScanRoundStatus.IN_PROGRESS,
            frequency=1.0,
            include_raw=True,
            include_targets=True,
            close_round=False,
        )
        with store2._transaction() as connection:
            connection.execute(
                "DELETE FROM points WHERE stage_task_id = ? AND scan_round = 3",
                (sid2,),
            )
            connection.execute(
                "DELETE FROM scan_rounds WHERE stage_task_id = ? AND scan_round = 3",
                (sid2,),
            )
        summary2 = store2.read_summary(sid2)
        self.assertEqual(summary2.progress.scan_round, 3)
        service2, _ = _build_service(store2, sid2, grid2, _RecordingInstrument())
        service_plan2 = service2._plan_resume()
        start2 = ResumeSafetyGate._compute_service_aligned_start(
            sid2, "driver_mapping", store2, summary2, grid2
        )
        self.assertIsNotNone(start2)
        self.assertEqual(
            start2.scan_round, service_plan2.frequency_rounds[0][1]
        )
        self.assertEqual(start2.scan_round, 4)

    def test_c2_safety_gate_rejects_closed_driver_mapping_for_rescan(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0,)
        )
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            frequency=1.0,
            include_raw=True,
            include_targets=True,
            close_round=True,
        )
        summary = store.read_summary(sid)
        service, _ = _build_service(store, sid, grid, _RecordingInstrument())
        self.assertEqual(service._plan_resume().mode, "finalize_existing")
        with self.assertRaises(ResumeSafetyGateError) as caught:
            ResumeSafetyGate._compute_service_aligned_start(
                sid, "driver_mapping", store, summary, grid
            )
        self.assertEqual(
            caught.exception.reason_code, "resume_measurement_complete"
        )

    def test_c2_protection_rescan_mismatch_or_match_with_service_plan_on_grid_1_2(self):
        # 1) 网格 (1,2)，触发点在非首个未闭合频点 2.0：服务先测 1.0，安全门必须 fail-closed。
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0, 2.0), targets=(-20.0, -19.0)
        )
        trigger_2 = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="driver_power_mapping",
            scan_round=1,
            frequency_ghz=2.0,
            target_input_dbm=-20.0,
        )
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason="DUT input power exceeded limit",
                triggered_round=1,
                triggered_point=trigger_2,
                cleared_at=ROUND_ENDED,
            ),
        )
        summary = store.read_summary(sid)
        service, _ = _build_service(store, sid, grid, _RecordingInstrument())
        plan = service._plan_resume()
        self.assertEqual(plan.mode, "run")
        self.assertEqual(float(plan.frequency_rounds[0][0].ghz), 1.0)
        self.assertEqual(plan.frequency_rounds[0][1], 2)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            ResumeSafetyGate._compute_service_aligned_start(
                sid, "driver_mapping", store, summary, grid
            )
        self.assertEqual(
            caught.exception.reason_code, "protection_rescan_wrong_start"
        )

        # 2) 频点 1.0 已闭合，仅 2.0 未闭合且保护触发轮次(4)与点轮次(2)不同：
        #    安全门起点必须与服务真实计划首测 (2.0, round 5) 完全一致并带首目标。
        store2 = SqliteResumeStore.for_production(
            self.db_path.parent / "protection_match.sqlite3"
        )
        sid2, grid2 = _make_task(
            store2, frequencies=(1.0, 2.0), targets=(-20.0, -19.0)
        )
        _commit_driver_round_frequency(
            store2,
            sid2,
            grid2,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            frequency=1.0,
            include_raw=True,
            include_targets=True,
            close_round=True,
        )
        trigger_2_round2 = LogicalPointIdentity(
            stage_task_id=sid2,
            measurement_type="driver_power_mapping",
            scan_round=2,
            frequency_ghz=2.0,
            target_input_dbm=-19.0,
        )
        store2.save_protection(
            sid2,
            ProtectionRecord(
                stage_task_id=sid2,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason="DUT input power exceeded limit",
                triggered_round=4,
                triggered_point=trigger_2_round2,
                cleared_at=ROUND_ENDED,
            ),
        )
        summary2 = store2.read_summary(sid2)
        service2, _ = _build_service(
            store2, sid2, grid2, _RecordingInstrument()
        )
        plan2 = service2._plan_resume()
        self.assertEqual(plan2.mode, "run")
        self.assertEqual(len(plan2.frequency_rounds), 1)
        self.assertEqual(float(plan2.frequency_rounds[0][0].ghz), 2.0)
        self.assertEqual(plan2.frequency_rounds[0][1], 5)
        start2 = ResumeSafetyGate._compute_service_aligned_start(
            sid2, "driver_mapping", store2, summary2, grid2
        )
        self.assertIsNotNone(start2)
        self.assertEqual(start2.reason, "protection_rescan")
        self.assertEqual(float(start2.frequency_ghz), 2.0)
        self.assertEqual(start2.scan_round, plan2.frequency_rounds[0][1])
        self.assertEqual(float(start2.target_input_dbm), -20.0)

        # 3) 全部频点闭合且存在已清除 protection：安全门拒绝经测量路径重扫，
        #    服务实际只返回 finalize_existing（发布/收敛路径可继续）。
        store3 = SqliteResumeStore.for_production(
            self.db_path.parent / "protection_closed.sqlite3"
        )
        sid3, grid3 = _make_task(
            store3, frequencies=(1.0, 2.0), targets=(-20.0, -19.0)
        )
        for frequency in (1.0, 2.0):
            _commit_driver_round_frequency(
                store3,
                sid3,
                grid3,
                scan_round=1,
                status=ScanRoundStatus.COMPLETED,
                frequency=frequency,
                include_raw=True,
                include_targets=True,
            )
        trigger_closed = LogicalPointIdentity(
            stage_task_id=sid3,
            measurement_type="driver_power_mapping",
            scan_round=2,
            frequency_ghz=1.0,
            target_input_dbm=-20.0,
        )
        store3.save_protection(
            sid3,
            ProtectionRecord(
                stage_task_id=sid3,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason="DUT input power exceeded limit",
                triggered_round=2,
                triggered_point=trigger_closed,
                cleared_at=ROUND_ENDED,
            ),
        )
        summary3 = store3.read_summary(sid3)
        service3, _ = _build_service(
            store3, sid3, grid3, _RecordingInstrument()
        )
        self.assertEqual(service3._plan_resume().mode, "finalize_existing")
        with self.assertRaises(ResumeSafetyGateError) as caught3:
            ResumeSafetyGate._compute_service_aligned_start(
                sid3, "driver_mapping", store3, summary3, grid3
            )
        self.assertEqual(
            caught3.exception.reason_code, "resume_measurement_complete"
        )


if __name__ == "__main__":
    unittest.main()
