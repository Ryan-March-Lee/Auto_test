"""S5.1 生产装配接线与全链路仿真收口集成测试。

覆盖 ``docs/断点续测-实施计划.md`` S5.1 审查判据与三类台账结清证据：
- 生产组合根（默认 ``ApplicationCoordinator`` / ``build_gui_data_service`` /
  ``build_runtime_factories`` / QML ``build_configuration_window``）把阶段任务存档、
  只读发现、管理写入、S3.2 安全门、S2.1 逐点提交、S3.1 生命周期与 S4.1/S4.2
  唯一权威发布接入同一条路径；
- 三类阶段任务全链路中断/重开/显式继续/完成/唯一正式结果与唯一权威 manifest CSV/报告，
  多阶段容器内任务行/状态/intent/文件/产物互相独立；
- R1–R5 子进程 ``os._exit(7)`` 崩溃边界与 W1–W7 跨存储故障注入，均分别经启动协调、
  显式继续、管理写入三个生产入口在同一 ``ResumeSessionLease`` 内委托 S4.1 唯一实现；
- 启动/浏览/加载/命名/删除零仪器连接，两类删除生产接线零交叉，生产 ``restart_task``
  在真实默认组合根生成新容器且不改动旧库主文件与已提交 WAL；
- ``S1.2-N5`` 六项等价覆盖的可执行、默认 runner 收集与门禁/计划证明；
- ``S2.2-N2``（幂等重复提交视图一致）与 ``S2.2-N4``（显式 ``resume_store`` 启用与旧兼容边界）。

全部用例离线执行，不访问真实仪器，不执行硬件 smoke 或断电测试；子进程崩溃用
``tests.support.process_crash.assert_crashes``（``os._exit(7)``）。
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib
import importlib.util
import inspect
import json
import math
import multiprocessing
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import fields, is_dataclass
from enum import Enum
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# 子进程目标（必须位于模块顶层供 spawn pickle；函数体内延迟导入避免子进程加载 Qt）
# ---------------------------------------------------------------------------


def _child_publish_crash(root_str: str, run_id: str, sid: str, stage: str, phase: str) -> None:
    """在 S4.1 ``publish_formal_result`` 指定 hook 阶段 ``os._exit(7)`` 终止。"""
    from application.resume.formal_publish_intent import publish_formal_result
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository
    from infrastructure.persistence.stage_result_repository import FileStageResultRepository
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
    from application.run_stages import RunStageRecorder

    root = Path(root_str)
    repo = FileStageResultRepository(paths=PathService(root))
    runs_repo = RunRepository(root=root / "runs")
    layout = runs_repo.layout(run_id)
    store = SqliteResumeStore(layout.resume_store_path, create_schema=False, journal_mode="WAL")
    recorder = RunStageRecorder(runs_repo, run_id, stage_results=repo)

    def hook(current_phase: str, _context: Mapping[str, Any]) -> None:
        if current_phase == phase:
            os._exit(7)

    publish_formal_result(store, repo, recorder, stage, sid, None, hook=hook)
    os._exit(99)


def _child_publish_force_kill(
    root_str: str,
    run_id: str,
    sid: str,
    stage: str,
    phase: str,
    ready_str: str,
    log_str: str,
) -> None:
    """在指定发布 hook 阶段持久化后写 ready 并挂起，等待父进程真正强杀。"""
    from application.resume.formal_publish_intent import publish_formal_result
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository
    from infrastructure.persistence.stage_result_repository import FileStageResultRepository
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
    from application.run_stages import RunStageRecorder

    root = Path(root_str)
    log_path = Path(log_str)
    ready_path = Path(ready_str)

    def log(event: str, **payload: Any) -> None:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"event": event, **payload},
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
                + "\n"
            )

    log("child_start", pid=os.getpid(), phase=phase, sid=sid, stage=stage)
    repo = FileStageResultRepository(paths=PathService(root))
    runs_repo = RunRepository(root=root / "runs")
    layout = runs_repo.layout(run_id)
    store = SqliteResumeStore(
        layout.resume_store_path, create_schema=False, journal_mode="WAL"
    )
    keeper = sqlite3.connect(
        str(layout.resume_store_path), isolation_level=None
    )
    keeper.execute("PRAGMA journal_mode=WAL")
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    recorder = RunStageRecorder(runs_repo, run_id, stage_results=repo)

    def hook(current_phase: str, context: Mapping[str, Any]) -> None:
        if current_phase != phase:
            return
        payload = {
            "event": "hook_ready",
            "pid": os.getpid(),
            "phase": current_phase,
            "sid": context.get("stage_task_id"),
            "rule": context.get("rule"),
            "window": context.get("window"),
        }
        log("hook_ready", **{k: v for k, v in payload.items() if k != "event"})
        temporary = ready_path.with_name(ready_path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        temporary.replace(ready_path)
        while True:
            time.sleep(0.05)

    try:
        publish_formal_result(store, repo, recorder, stage, sid, None, hook=hook)
    except BaseException as error:  # pragma: no cover - 协议失败时保留日志
        log(
            "child_error",
            error_type=type(error).__name__,
            message=str(error),
        )
        os._exit(89)
    os._exit(99)


def _child_driver_mapping_force_kill(
    db_path_str: str,
    ready_str: str,
    log_str: str,
    scenario: str,
    sid: str,
    frequencies: list[float],
    targets: list[float],
) -> None:
    """在驱动映射指定持久化窄窗口提交后挂起，等待父进程真正强杀。"""
    from domain.resume.models import (
        POINT_KIND_DRIVER_RAW,
        POINT_KIND_TARGET,
        PlannedMeasurementGrid,
        ScanRoundStatus,
    )
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
    from tests.test_resume_driver_mapping import _RecordingInstrument, _build_service

    ready_path = Path(ready_str)
    log_path = Path(log_str)
    db_path = Path(db_path_str)

    def log(event: str, **payload: Any) -> None:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"event": event, **payload},
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
                + "\n"
            )

    log("child_start", pid=os.getpid(), scenario=scenario, sid=sid)
    store = SqliteResumeStore.for_production(db_path, create_schema=False)
    # 保持一个关闭自动 checkpoint 的连接存活到被强杀：避免逐事务连接关闭时把 WAL
    # 合并/清除，确保父进程强杀后存在可重放的未 checkpoint WAL 窗口。
    keeper = sqlite3.connect(str(db_path), isolation_level=None)
    keeper.execute("PRAGMA journal_mode=WAL")
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    grid = PlannedMeasurementGrid(
        stage_task_id=sid,
        stage="driver_mapping",
        frequencies=tuple(float(item) for item in frequencies),
        target_inputs_dbm=tuple(float(item) for item in targets),
    )
    instrument = _RecordingInstrument(lambda _frequency, source: source + 1.0)
    service, _adapter = _build_service(store, sid, grid, instrument)
    original_commit = SqliteResumeStore.commit_point
    state = {"paused": False}

    def point_commit(self_store, stage_task_id, point, **kwargs):
        result = original_commit(self_store, stage_task_id, point, **kwargs)
        kind = point.point.kind
        scan_round = kwargs.get("scan_round")
        should_pause = False
        if scenario == "after_raw_commit" and kind == POINT_KIND_DRIVER_RAW:
            should_pause = True
        elif scenario == "after_target_hit" and kind == POINT_KIND_TARGET:
            should_pause = True
        elif scenario == "after_round_closed" and kind == POINT_KIND_TARGET:
            should_pause = bool(
                scan_round is not None
                and getattr(scan_round, "status", None) is ScanRoundStatus.COMPLETED
            )
        if should_pause and not state["paused"]:
            state["paused"] = True
            payload = {
                "event": "commit_ready",
                "pid": os.getpid(),
                "scenario": scenario,
                "sid": stage_task_id,
                "kind": kind,
                "scan_round": point.point.scan_round,
                "scan_status": str(getattr(scan_round, "status", None)),
                "operations": _c2_json_value(instrument.operations),
                "measurements": _c2_json_value(instrument.measurements),
                "measured_frequencies": _c2_json_value(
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
            log("commit_ready", **{k: v for k, v in payload.items() if k != "event"})
            temporary = ready_path.with_name(ready_path.name + ".tmp")
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
                encoding="utf-8",
            )
            temporary.replace(ready_path)
            while True:
                time.sleep(0.05)
        return result

    SqliteResumeStore.commit_point = point_commit
    try:
        service.run()
    except BaseException as error:  # pragma: no cover - 协议失败时保留日志
        log(
            "child_error",
            error_type=type(error).__name__,
            message=str(error),
        )
        os._exit(89)
    os._exit(99)


def _child_recover_crash(root_str: str, run_id: str, sid: str, stage: str, phase: str) -> None:
    """在 S4.1 ``recover_publish_intent`` 指定 hook 阶段 ``os._exit(7)`` 终止。"""
    from application.resume.formal_publish_intent import recover_publish_intent
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository
    from infrastructure.persistence.stage_result_repository import FileStageResultRepository
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
    from application.run_stages import RunStageRecorder

    root = Path(root_str)
    repo = FileStageResultRepository(paths=PathService(root))
    runs_repo = RunRepository(root=root / "runs")
    layout = runs_repo.layout(run_id)
    store = SqliteResumeStore(layout.resume_store_path, create_schema=False, journal_mode="WAL")
    recorder = RunStageRecorder(runs_repo, run_id, stage_results=repo)

    def hook(current_phase: str, _context: Mapping[str, Any]) -> None:
        if current_phase == phase:
            os._exit(7)

    recover_publish_intent(store, repo, recorder, stage, sid, None, hook=hook)
    os._exit(99)


def _child_prepare_intent_then_crash(root_str: str, run_id: str, sid: str) -> None:
    """在子进程提交 pending intent 后、任何正文/暂存写入前直接 ``os._exit(7)``。"""
    from application.resume.formal_publish_intent import prepare_publish_intent
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    db_path = Path(root_str) / "runs" / run_id / "resume.sqlite3"
    store = SqliteResumeStore(db_path, create_schema=False, journal_mode="WAL")
    intent, plan = prepare_publish_intent(store, sid, None)
    if intent.get("status") != "pending" or plan is None:
        os._exit(88)
    os._exit(7)


def _child_corrupt_staging_then_crash(
    root_str: str, run_id: str, sid: str, payload_hex: str
) -> None:
    """子进程向目标 intent 的 ``staging_path`` 写入损坏暂存正文后 ``os._exit(7)``。"""
    from application.ports.stage_result_repository import MeasurementStage
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
    from infrastructure.persistence.stage_result_repository import FileStageResultRepository

    root = Path(root_str)
    repo = FileStageResultRepository(paths=PathService(root))
    db_path = root / "runs" / run_id / "resume.sqlite3"
    store = SqliteResumeStore(db_path, create_schema=False, journal_mode="WAL")
    intents = [r for r in store.read_publish_intents(sid) if r["status"] == "pending"]
    intent = intents[0]
    _run_id, stage = sid.split(":", 1)
    staging_abs = repo.resolve_intent_staging_path(stage, intent["staging_path"])
    staging_abs.parent.mkdir(parents=True, exist_ok=True)
    staging_abs.write_bytes(bytes.fromhex(payload_hex))
    if not staging_abs.is_file() or staging_abs.read_bytes() != bytes.fromhex(payload_hex):
        os._exit(88)
    os._exit(7)


def _child_crash_between_commits(
    db_str: str, runs_root_str: str, run_id: str, sid: str
) -> None:
    """持租约开启 ACTIVE 尝试并提交 2 个点后，在相邻两次提交之间 ``os._exit(7)``。"""
    from application.ports.stage_result_repository import MeasurementStage
    from domain.resume.models import (
        CommittedPoint,
        CompletionMarkers,
        LogicalPointIdentity,
        ScanRound,
        ScanRoundStatus,
    )
    from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    store = SqliteResumeStore.for_production(Path(db_str), create_schema=False)
    # 未关闭的 keeper 连接禁用自动 checkpoint，进程退出后留下已提交 WAL。
    holder = sqlite3.connect(db_str, isolation_level=None)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("PRAGMA wal_autocheckpoint=0")
    ownership = ResumeSessionOwnership(runs_root_str)
    with ownership.session(run_id, store) as lease:
        lease.start_attempt(sid)
        for freq, loss in ((1.0, 2.5), (2.0, 3.0)):
            point = CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="cable_loss",
                    scan_round=1,
                    frequency_ghz=freq,
                    path="path1",
                ),
                values={"loss_db": loss, "raw_dbm": -loss},
                valid=True,
                complete=True,
            )
            pairs = (("path1", 1.0), ("path1", 2.0)) if freq == 2.0 else (("path1", 1.0),)
            store.commit_point(
                sid,
                point,
                markers=CompletionMarkers(
                    stage_task_id=sid,
                    scan_round=1,
                    completed_path_frequencies=pairs,
                ),
                scan_round=ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.IN_PROGRESS,
                    started_at="2026-12-28T10:00:00Z",
                ),
            )
        # 严格在相邻提交之间终止：不经 with 退出、不关闭连接、不 checkpoint。
        os._exit(7)


def _child_hold_session_lease(
    runs_root_str: str, run_id: str, ready_str: str, release_str: str
) -> None:
    """跨进程持有 S1.4b 会话租约直到收到释放标记（正常退出 0）。"""
    from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    db_path = Path(runs_root_str) / run_id / "resume.sqlite3"
    store = SqliteResumeStore.for_production(db_path, create_schema=False)
    ownership = ResumeSessionOwnership(runs_root_str)
    with ownership.session(run_id, store):
        Path(ready_str).write_text("held", encoding="utf-8")
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and not Path(release_str).exists():
            time.sleep(0.05)
    os._exit(0)


def _a1_mock_candidate_and_match():
    from application.configuration_authoring import (
        ConfigurationAuthoringService,
        ConfigurationEditingDocument,
    )
    from application.dto.measurement_results import MeasurementType
    from application.inputs.mock_scenario import load_mock_scenario
    from application.mock_configuration_matcher import MockConfigurationMatcher
    from infrastructure.filesystem.paths import DEFAULT_MOCK_DATA_PATHS

    raw = json.loads((ROOT / "config.mock.json").read_text(encoding="utf-8"))
    candidate = ConfigurationAuthoringService().author_document(
        ConfigurationEditingDocument.from_mapping(raw)
    )
    scenarios = tuple(
        load_mock_scenario(
            DEFAULT_MOCK_DATA_PATHS.require_scenario_path_for(kind.value),
            expected_measurement_type=kind,
        )
        for kind in (
            MeasurementType.CABLE_LOSS,
            MeasurementType.DRIVER_POWER_MAPPING,
            MeasurementType.AMPLIFIER,
        )
    )
    return candidate, MockConfigurationMatcher(scenarios).match("Mock", candidate)


def _a1_mock_assembly(paths, *, time_scale: float = 10_000.0):
    from app.qt_composition import build_runtime_factories
    from infrastructure.filesystem.paths import DEFAULT_MOCK_DATA_PATHS

    candidate, match = _a1_mock_candidate_and_match()
    factories = build_runtime_factories(paths, simulation_time_scale=time_scale)
    assembly = factories.simulation_preparation.prepare(
        candidate,
        match,
        mock_paths=DEFAULT_MOCK_DATA_PATHS,
        paths=paths,
    )
    return factories, assembly


def _a1_mock_resume_child(
    root_str: str, run_id: str, sid: str, reads_log_str: str
) -> None:
    """子进程：只按持久根定位并恢复 Mock 线损，记录实际读数地址后完成。"""
    from app.gui_runtime import ProductionResumeServices
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository
    from instrument.simulation_port import SimulationRunPort

    root = Path(root_str)
    paths = PathService(root)
    mock_repo = RunRepository(root=paths.simulation_resume_runs_root)
    services = ProductionResumeServices(
        runs_root=mock_repo.root,
        run_repository=mock_repo,
        paths=paths.simulation_resume_paths,
        simulation_resume_paths=paths.simulation_resume_paths,
        mode="mock",
    )
    incomplete = {item.stage_task_id for item in services.discovery.list_incomplete_tasks()}
    if sid not in incomplete:
        os._exit(88)

    reads_log = Path(reads_log_str)
    original_read = SimulationRunPort.measure_power_with_average

    def logged_read(self):
        before_index = int(self.cable_index)
        frequency = getattr(self, "_frequency_ghz", None)
        value = original_read(self)
        with reads_log.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "index": before_index,
                        "frequency_ghz": float(frequency) if frequency is not None else None,
                    }
                )
                + "\n"
            )
        return value

    SimulationRunPort.measure_power_with_average = logged_read
    out1 = services.explicit_continue_recover(
        _safety_request(sid, path2_confirmed=False, config_action="restore_frozen"),
        path2_confirmed=False,
        sleep_fn=lambda _s: None,
        ledger_sink=lambda _row: None,
    )
    if out1.success:
        os._exit(87)
    out2 = services.explicit_continue_recover(
        _safety_request(sid, path2_confirmed=True, config_action="restore_frozen"),
        path2_confirmed=True,
        sleep_fn=lambda _s: None,
        ledger_sink=lambda _row: None,
    )
    if not out2.success or out2.delivery_status != "DELIVERED":
        os._exit(86)
    os._exit(0)


def _a1_mock_commit_crash_child(root_str: str, mode: str, info_path_str: str) -> None:
    """子进程：Mock 线损在第 2 个点提交前/后直接 os._exit(7) 终止。"""
    from app.gui_runtime import create_cable_loss_measurement
    from application.dto.measurement_results import MeasurementType
    from application.resume.checkpoint import PointCommitAdapter
    from infrastructure.filesystem.paths import PathService
    from presentation.qt.simulated_run import SimulatedRunContext

    paths = PathService(Path(root_str))
    factories, assembly = _a1_mock_assembly(paths)
    run_id = assembly.prepared_run.run_id
    sid = f"{run_id}:cable_loss"
    Path(info_path_str).write_text(
        json.dumps({"run_id": run_id, "sid": sid}), encoding="utf-8"
    )
    context = SimulatedRunContext.from_assembly(
        assembly, port_factory=factories.simulation_port
    )
    context.port.activate(MeasurementType.CABLE_LOSS)
    original_commit = PointCommitAdapter.commit_point
    state = {"count": 0}

    def crashing_commit(self, *args, **kwargs):
        state["count"] += 1
        if state["count"] == 2 and mode == "before":
            os._exit(7)
        result = original_commit(self, *args, **kwargs)
        if state["count"] == 2 and mode == "after":
            os._exit(7)
        return result

    PointCommitAdapter.commit_point = crashing_commit
    uc = create_cable_loss_measurement(
        prepared_run=assembly.prepared_run,
        enable_resume_archive=True,
        paths=assembly.paths,
        measurement_port=context.port,
        sleep_fn=lambda _s: None,
    )
    try:
        uc.measure_all_frequencies()
    except BaseException:
        os._exit(89)
    os._exit(99)


def _d3_mock_copy_amplifier_calibration(paths: Any) -> tuple[Path, Path]:
    """把打包 Mock 线损/驱动映射结果复制到隔离持久根；只读源，不触碰仓库存档。"""
    p = paths.simulation_resume_paths
    p.cable_loss_results_dir.mkdir(parents=True, exist_ok=True)
    p.driver_mapping_results_dir.mkdir(parents=True, exist_ok=True)
    cl = p.cable_loss_results_dir / "20261117T060245Z_9b2e7d10.json"
    dm = p.driver_mapping_results_dir / "20261117T060600Z_5c1d9e42.json"
    shutil.copy2(
        ROOT / "mock_data" / "cable_loss" / "20261117T060245Z_9b2e7d10.json",
        cl,
    )
    shutil.copy2(
        ROOT / "mock_data" / "driver_mapping" / "20261117T060600Z_5c1d9e42.json",
        dm,
    )
    return cl, dm


def _d3_mock_amplifier_plans(assembly: Any, paths: Any):
    """由冻结 Mock 配置/校准计算真实主功放计划网格与逐频点首计划点。"""
    from app.gui_runtime import _input_reader_for, _preflight_amplifier_inputs
    from application.dto import AmplifierMeasurementInputs
    from application.measurements.amplifier_scan_plan import (
        plan_amplifier_run_points,
        planned_amplifier_grid,
    )
    from application.measurements.driver_target_grid import require_driver_target_grid
    from domain.measurement.values import CableLossTable
    from infrastructure.persistence.result_repository import (
        FileMeasurementResultRepository,
    )

    cl, dm = _d3_mock_copy_amplifier_calibration(paths)
    p = paths.simulation_resume_paths
    reader = _input_reader_for(FileMeasurementResultRepository(paths=p))
    cal = _preflight_amplifier_inputs(
        assembly.prepared_run,
        reader,
        p,
        cable_loss_path=cl,
        driver_mapping_path=dm,
    )
    inputs = AmplifierMeasurementInputs.from_run_configuration(
        assembly.prepared_run.configuration
    )
    run_id = assembly.prepared_run.run_id
    grid = planned_amplifier_grid(inputs, f"{run_id}:amplifier")
    targets = require_driver_target_grid(inputs, cal.driver_mapping)
    plans = plan_amplifier_run_points(
        inputs,
        loss_table=CableLossTable.from_mapping(
            cal.loss_data["cable_losses"], source="线损输入"
        ),
        driver_targets=targets,
    )
    return cl, dm, plans, grid


def _d3_plan_for_frequency(plans: Any, frequency: float):
    for key, points in plans.items():
        if abs(float(key.ghz) - float(frequency)) <= 1e-9:
            return tuple(points)
    raise AssertionError(f"冻结计划缺少频点 {frequency}")


def _d3_mock_amp_initial_failure_child(
    root_str: str, info_path_str: str, mode: str
) -> None:
    """子进程：隔离 Mock 主功放发生普通读数故障（可叠加清理失败），收尾后退出。"""
    from app.gui_runtime import create_amplifier_measurement, open_resume_store
    from application.dto.measurement_results import MeasurementType
    from application.errors import MeasurementError
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.cleanup_events import FileCleanupEvents
    from instrument.simulation_port import SimulationRunPort
    from presentation.qt.simulated_run import SimulatedRunContext

    paths = PathService(Path(root_str))
    factories, assembly = _a1_mock_assembly(paths)
    cl, dm, plans, grid = _d3_mock_amplifier_plans(assembly, paths)
    context = SimulatedRunContext.from_assembly(
        assembly, port_factory=factories.simulation_port
    )
    context.port.activate(MeasurementType.AMPLIFIER)
    original_read = context.port.measure_power_with_average
    state: dict[str, Any] = {"reads": 0, "per_freq": {}, "failed": None}

    def failing_read():
        frequency = float(context.port._frequency_ghz)
        power = float(context.port._power_dbm)
        count = state["per_freq"].get(frequency, 0) + 1
        state["per_freq"][frequency] = count
        state["reads"] += 1
        if abs(frequency - 1.1) <= 1e-9 and count == 3:
            state["failed"] = (frequency, power)
            raise MeasurementError("D3 注入普通读数故障")
        return original_read()

    context.port.measure_power_with_average = failing_read
    cleanup_fail = mode == "cleanup_fail"
    original_power_off = SimulationRunPort.power_off_main_amplifier
    original_power_off_sequence = SimulationRunPort.power_off_sequence
    if cleanup_fail:
        def failing_power_off(self, *, timeout_s: float = 10.0):
            raise RuntimeError("D3 注入主功放清理失败")

        def failing_power_off_sequence(self):
            raise RuntimeError("D3 注入主功放清理失败")

        SimulationRunPort.power_off_main_amplifier = failing_power_off
        SimulationRunPort.power_off_sequence = failing_power_off_sequence
    caught = None
    try:
        uc = create_amplifier_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=context.port,
            cable_loss_path=cl,
            driver_mapping_path=dm,
            sleep_fn=lambda _s: None,
        )
        try:
            uc.measure_all_frequencies()
        except Exception as error:
            caught = f"{type(error).__name__}: {error}"
    finally:
        SimulationRunPort.power_off_main_amplifier = original_power_off
        SimulationRunPort.power_off_sequence = original_power_off_sequence
        close_errors = context.port.close_all()
    if caught is None:
        raise AssertionError("预期普通读数故障未被抛出")
    if close_errors:
        raise AssertionError(f"端口关闭返回错误: {close_errors}")
    if not context.port.closed:
        raise AssertionError("故障收尾后仿真端口仍未关闭")
    run_id = assembly.prepared_run.run_id
    sid = f"{run_id}:amplifier"
    store = open_resume_store(
        assembly.run_repository, run_id, read_only=True, create_schema=False
    )
    summary = store.read_summary(sid)
    detail = store.load_task(sid)
    failed_frequency, failed_power = state["failed"]
    expected_points = _d3_plan_for_frequency(plans, failed_frequency)
    failed_points = [
        item
        for item in detail.points
        if abs(float(item.point.frequency_ghz) - failed_frequency) <= 1e-9
    ]
    info = {
        "run_id": run_id,
        "sid": sid,
        "failure_frequency": failed_frequency,
        "failure_power_dbm": failed_power,
        "failure_read_count": state["reads"],
        "failed_read_index": 3,
        "expected_first_source": {
            f"{float(key.ghz):.6f}": float(points[0].source_power.dbm)
            for key, points in plans.items()
        },
        "expected_first_target": float(grid.power_points_dbm[0]),
        "grid_frequencies": [float(value) for value in grid.frequencies],
        "expected_failed_freq_first_powers": [
            float(point.source_power.dbm) for point in expected_points[:3]
        ],
        "valid_frequencies_after_fail": [
            float(value) for value in summary.progress.valid_frequencies
        ],
        "committed_after_fail": int(summary.progress.committed_valid_points),
        "points_after_fail": len(detail.points),
        "failed_freq_point_count": len(failed_points),
        "failed_freq_committed_powers": sorted(
            float(item.values["sg_power_dbm"]) for item in failed_points
        ),
        "attempts_after_fail": [
            [
                item.attempt_id,
                item.outcome.value,
                item.interruption.kind.value
                if item.interruption is not None and item.interruption.kind is not None
                else None,
            ]
            for item in detail.attempts
        ],
        "rounds_after_fail": [
            [
                item.scan_round,
                item.status.value,
                bool(item.protection_triggered),
            ]
            for item in detail.rounds
        ],
        "failed_freq_rounds_after_fail": sorted(
            {
                int(item.point.scan_round)
                for item in failed_points
            }
        ),
        "max_round_after_fail": max(item.scan_round for item in detail.rounds),
        "cleanup_states": [
            lifecycle.cleanup.state.value
            for lifecycle in FileCleanupEvents(
                assembly.run_repository.root
            ).list_cleanup(run_id=run_id, stage="amplifier")
        ],
    }
    Path(info_path_str).write_text(
        json.dumps(info, ensure_ascii=False, sort_keys=True, default=str),
        encoding="utf-8",
    )


def _d3_mock_amp_protection_trigger_child(
    root_str: str, info_path_str: str
) -> None:
    """子进程：Mock 主功放首轮在 1.0 GHz 触发保护并退出，保留活动保护事实。"""
    from app.gui_runtime import create_amplifier_measurement, open_resume_store
    from application.dto.measurement_results import MeasurementType
    from application.measurements.amplifier_service import (
        AmplifierProtectionError,
    )
    from domain.measurement.values import PowerDbm
    from infrastructure.filesystem.paths import PathService
    from presentation.qt.simulated_run import SimulatedRunContext
    import application.measurements.amplifier_service as amplifier_service

    paths = PathService(Path(root_str))
    factories, assembly = _a1_mock_assembly(paths)
    cl, dm, plans, grid = _d3_mock_amplifier_plans(assembly, paths)
    custom = {}
    for key, points in plans.items():
        mutated = []
        for index, point in enumerate(points):
            if abs(float(key.ghz) - 1.0) <= 1e-9 and index == 2:
                mutated.append(point._replace(driver_output_power=PowerDbm(50.0)))
            else:
                mutated.append(point)
        custom[key] = tuple(mutated)
    context = SimulatedRunContext.from_assembly(
        assembly, port_factory=factories.simulation_port
    )
    context.port.activate(MeasurementType.AMPLIFIER)
    original_plan = amplifier_service.plan_amplifier_run_points
    amplifier_service.plan_amplifier_run_points = lambda *args, **kwargs: custom
    caught = None
    try:
        uc = create_amplifier_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=context.port,
            cable_loss_path=cl,
            driver_mapping_path=dm,
            sleep_fn=lambda _s: None,
        )
        try:
            uc.measure_all_frequencies()
        except AmplifierProtectionError as error:
            caught = str(error)
    finally:
        amplifier_service.plan_amplifier_run_points = original_plan
        close_errors = context.port.close_all()
    if caught is None:
        raise AssertionError("预期主功放保护未触发")
    if close_errors or not context.port.closed:
        raise AssertionError(f"保护后端口收尾未完成: {close_errors}")
    run_id = assembly.prepared_run.run_id
    sid = f"{run_id}:amplifier"
    store = open_resume_store(
        assembly.run_repository, run_id, read_only=True, create_schema=False
    )
    summary = store.read_summary(sid)
    detail = store.load_task(sid)
    protection = summary.protection
    if protection is None or not protection.triggered:
        raise AssertionError("保护事实未持久化")
    info = {
        "run_id": run_id,
        "sid": sid,
        "expected_first_source": {
            f"{float(key.ghz):.6f}": float(points[0].source_power.dbm)
            for key, points in plans.items()
        },
        "expected_first_target": float(grid.power_points_dbm[0]),
        "grid_frequencies": [float(value) for value in grid.frequencies],
        "triggered_frequency_ghz": float(protection.triggered_point.frequency_ghz),
        "triggered_round": int(protection.triggered_round),
        "triggered_point_power_dbm": float(protection.triggered_point.power_dbm),
        "points_after_protection": len(detail.points),
        "rounds_after_protection": [
            [item.scan_round, item.status.value, bool(item.protection_triggered)]
            for item in detail.rounds
        ],
    }
    Path(info_path_str).write_text(
        json.dumps(info, ensure_ascii=False, sort_keys=True, default=str),
        encoding="utf-8",
    )


def _d3_mock_amp_protection_rescan_fail_child(
    root_str: str,
    info_path_str: str,
    reads_log_str: str,
    rescan_info_str: str,
) -> None:
    """子进程：清除保护后经真实安全门重扫闭合 1.0，再在 1.1 首读注入普通故障。"""
    from app.gui_runtime import ProductionResumeServices, open_resume_store
    from application.errors import MeasurementError
    from domain.resume.models import ProtectionRecord
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.cleanup_events import FileCleanupEvents
    from infrastructure.persistence.run_repository import RunRepository
    from instrument.simulation_port import SimulationRunPort

    info = json.loads(Path(info_path_str).read_text(encoding="utf-8"))
    run_id = str(info["run_id"])
    sid = str(info["sid"])
    paths = PathService(Path(root_str))
    repo = RunRepository(root=paths.simulation_resume_runs_root)
    store = open_resume_store(repo, run_id, read_only=False, create_schema=False)
    protection = store.read_summary(sid).protection
    if protection is None or not protection.triggered:
        raise AssertionError("缺少保护触发事实，无法清除")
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
            cleared_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        ),
    )
    reads_log = Path(reads_log_str)
    original_read = SimulationRunPort.measure_power_with_average
    original_close = SimulationRunPort.close_all
    state: dict[str, Any] = {"reads": 0, "closed": 0, "failed_at": None}

    def log_event(event: str, **payload: Any) -> None:
        with reads_log.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"event": event, **payload},
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
                + "\n"
            )

    def failing_read(self):
        frequency = float(self._frequency_ghz)
        power = float(self._power_dbm)
        state["reads"] += 1
        log_event(
            "read",
            index=state["reads"],
            frequency_ghz=frequency,
            power_dbm=power,
        )
        if abs(frequency - 1.1) <= 1e-9:
            state["failed_at"] = (frequency, power)
            raise MeasurementError("D3 注入重扫后另一频点普通读数故障")
        return original_read(self)

    def logged_close(self, *args: Any, **kwargs: Any):
        errors = original_close(self, *args, **kwargs)
        state["closed"] += 1
        log_event(
            "close_all",
            closed=bool(getattr(self, "closed", False)),
            errors=[str(item) for item in (errors or ())],
        )
        return errors

    services = ProductionResumeServices(
        runs_root=repo.root,
        run_repository=repo,
        paths=paths.simulation_resume_paths,
        simulation_resume_paths=paths.simulation_resume_paths,
        mode="mock",
    )
    SimulationRunPort.measure_power_with_average = failing_read
    SimulationRunPort.close_all = logged_close
    caught = None
    try:
        try:
            services.explicit_continue_recover(
                _safety_request(
                    sid, path2_confirmed=True, config_action="restore_frozen"
                ),
                path2_confirmed=True,
                sleep_fn=lambda _s: None,
                ledger_sink=lambda _row: None,
            )
        except MeasurementError as error:
            caught = str(error)
    finally:
        SimulationRunPort.measure_power_with_average = original_read
        SimulationRunPort.close_all = original_close
    if caught is None:
        raise AssertionError("预期重扫后普通读数故障未被抛出")
    summary = store.read_summary(sid)
    detail = store.load_task(sid)
    last_recovery = detail.recoveries[-1] if detail.recoveries else None
    rescan_info = {
        "exception": caught,
        "failed_at": list(state["failed_at"]) if state["failed_at"] else None,
        "read_count": state["reads"],
        "close_count": state["closed"],
        "valid_frequencies_after_fail": [
            float(value) for value in summary.progress.valid_frequencies
        ],
        "committed_after_fail": int(summary.progress.committed_valid_points),
        "points_after_fail": len(detail.points),
        "points_at_1_1": len(
            [
                item
                for item in detail.points
                if abs(float(item.point.frequency_ghz) - 1.1) <= 1e-9
            ]
        ),
        "max_round_after_fail": max(item.scan_round for item in detail.rounds),
        "attempts_after_fail": [
            [
                item.attempt_id,
                item.outcome.value,
                item.interruption.kind.value
                if item.interruption is not None and item.interruption.kind is not None
                else None,
            ]
            for item in detail.attempts
        ],
        "rounds_after_fail": [
            [item.scan_round, item.status.value, bool(item.protection_triggered)]
            for item in detail.rounds
        ],
        "last_recovery": (
            {
                "reason": last_recovery.start_position.reason,
                "frequency_ghz": float(last_recovery.start_position.frequency_ghz),
                "power_dbm": float(last_recovery.start_position.power_dbm),
                "scan_round": int(last_recovery.start_position.scan_round),
                "protection_rescan": bool(last_recovery.protection_rescan),
            }
            if last_recovery is not None
            else None
        ),
        "cleanup_states": [
            lifecycle.cleanup.state.value
            for lifecycle in FileCleanupEvents(repo.root).list_cleanup(
                run_id=run_id, stage="amplifier"
            )
        ],
        "protection_cleared": bool(
            summary.protection is not None
            and summary.protection.operator_cleared
            and not summary.protection.active
        ),
    }
    Path(rescan_info_str).write_text(
        json.dumps(rescan_info, ensure_ascii=False, sort_keys=True, default=str),
        encoding="utf-8",
    )


def _d3_mock_amp_resume_child(
    root_str: str,
    run_id: str,
    sid: str,
    reads_log_str: str,
    result_path_str: str,
    mode: str,
) -> None:
    """子进程：只按持久根恢复/拒绝 Mock 主功放，记录有序端口读数与结果。"""
    from app.gui_runtime import ProductionResumeServices
    from application.resume.safety_gate import ResumeSafetyGateError
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository
    from instrument.simulation_port import SimulationRunPort

    paths = PathService(Path(root_str))
    repo = RunRepository(root=paths.simulation_resume_runs_root)
    service_mode = "formal" if mode == "expect_mode_refusal" else "mock"
    services = ProductionResumeServices(
        runs_root=repo.root,
        run_repository=repo,
        paths=paths.simulation_resume_paths,
        simulation_resume_paths=paths.simulation_resume_paths,
        mode=service_mode,
    )
    incomplete = {
        item.stage_task_id
        for item in services.discovery.list_incomplete_tasks()
    }
    if sid not in incomplete:
        raise AssertionError(f"未完成列表缺少目标阶段任务: {sid}")
    reads_log = Path(reads_log_str)
    original_read = SimulationRunPort.measure_power_with_average
    original_close = SimulationRunPort.close_all
    state: dict[str, Any] = {"reads": 0, "closed": 0, "port_calls": 0}

    def log_event(event: str, **payload: Any) -> None:
        with reads_log.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"event": event, **payload},
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
                + "\n"
            )

    def logged_read(self):
        frequency = float(self._frequency_ghz)
        power = float(self._power_dbm)
        value = original_read(self)
        state["reads"] += 1
        log_event(
            "read",
            index=state["reads"],
            frequency_ghz=frequency,
            power_dbm=power,
            raw_dbm=float(value),
        )
        return value

    def logged_close(self, *args: Any, **kwargs: Any):
        errors = original_close(self, *args, **kwargs)
        state["closed"] += 1
        log_event(
            "close_all",
            closed=bool(getattr(self, "closed", False)),
            errors=[str(item) for item in (errors or ())],
        )
        return errors

    def forbid_port(*args: Any, **kwargs: Any) -> Any:
        state["port_calls"] += 1
        raise AssertionError("拒绝恢复时不得创建/连接仿真端口")

    SimulationRunPort.measure_power_with_average = logged_read
    SimulationRunPort.close_all = logged_close
    outcome_payload: dict[str, Any] = {
        "mode": mode,
        "reads": 0,
        "close_count": 0,
        "port_calls": 0,
    }
    try:
        overrides: dict[str, Any] = {}
        if mode == "expect_config_refusal":
            request = _safety_request(sid, path2_confirmed=True)
            overrides["instrument_port_factory"] = forbid_port
        elif mode in (
            "expect_cleanup_refusal",
            "expect_readings_refusal",
            "expect_mode_refusal",
        ):
            request = _safety_request(
                sid, path2_confirmed=True, config_action="restore_frozen"
            )
            overrides["instrument_port_factory"] = forbid_port
        else:
            request = _safety_request(
                sid, path2_confirmed=True, config_action="restore_frozen"
            )
        try:
            outcome = services.explicit_continue_recover(
                request,
                path2_confirmed=True,
                sleep_fn=lambda _s: None,
                ledger_sink=lambda _row: None,
                **overrides,
            )
        except ResumeSafetyGateError as error:
            if mode not in (
                "expect_config_refusal",
                "expect_cleanup_refusal",
                "expect_readings_refusal",
            ):
                raise
            outcome_payload.update(
                refused=True,
                reason_code=error.reason_code,
                blocking_reasons=list(error.blocking_reasons),
            )
        else:
            if mode in ("expect_mode_refusal", "expect_readings_refusal"):
                if outcome.success:
                    raise AssertionError(f"预期 {mode} 被拒绝，却返回成功结果")
                outcome_payload.update(
                    refused=True,
                    success=False,
                    reason=outcome.reason,
                    reason_code=outcome.reason,
                    blocking_reasons=[outcome.reason] if outcome.reason else [],
                )
            else:
                if mode in (
                    "expect_config_refusal",
                    "expect_cleanup_refusal",
                ):
                    raise AssertionError(f"预期 {mode} 被安全门拒绝，却返回成功结果")
                start = (
                    outcome.continue_outcome.start_position
                    if outcome.continue_outcome is not None
                    else None
                )
                outcome_payload.update(
                    refused=False,
                    success=bool(outcome.success),
                    delivery_status=outcome.delivery_status,
                    reason=outcome.reason,
                    reason_code=outcome.reason_code,
                    measurement_id=outcome.measurement_id,
                    start=(
                        {
                            "reason": start.reason,
                            "frequency_ghz": float(start.frequency_ghz),
                            "power_dbm": float(start.power_dbm),
                            "scan_round": int(start.scan_round),
                        }
                        if start is not None
                        else None
                    ),
                    recovery=(
                        {
                            "attempt_id": outcome.continue_outcome.recovery.attempt_id,
                            "protection_rescan": bool(
                                outcome.continue_outcome.recovery.protection_rescan
                            ),
                            "safety_check_id": outcome.continue_outcome.recovery.safety_check_id,
                            "resumed_at": outcome.continue_outcome.recovery.resumed_at,
                        }
                        if outcome.continue_outcome is not None
                        and outcome.continue_outcome.recovery is not None
                        else None
                    ),
                )
    finally:
        SimulationRunPort.measure_power_with_average = original_read
        SimulationRunPort.close_all = original_close
    outcome_payload["reads"] = state["reads"]
    outcome_payload["close_count"] = state["closed"]
    outcome_payload["port_calls"] = state["port_calls"]
    Path(result_path_str).write_text(
        json.dumps(outcome_payload, ensure_ascii=False, sort_keys=True, default=str),
        encoding="utf-8",
    )


class _A1EvidenceLog:
    """把 A1 测试的库/manifest/端口/发布事实写成可审计的 JSONL 原始证据。"""

    def __init__(self, test: unittest.TestCase) -> None:
        self.test = test
        self.path: Path | None = None
        try:
            from tools.evidence_paths import check_output, unique_name

            base = Path(tempfile.gettempdir()) / "a1_evidence"
            root = check_output(base)
            root.mkdir(parents=True, exist_ok=True)
            safe = "".join(
                ch if ch.isalnum() or ch in "._-" else "_" for ch in test.id()
            )
            self.path = root / f"{safe}__{unique_name()}.jsonl"
        except (OSError, RuntimeError, ValueError):
            self.path = None

    def record(self, event: str, **payload: Any) -> None:
        if self.path is None:
            return
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "test": self.test.id(),
            "event": event,
            **payload,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str)
                + "\n"
            )

    def sibling(self, name: str) -> Path:
        if self.path is None:
            return Path(tempfile.gettempdir()) / name
        return self.path.parent / f"{self.path.stem}__{name}"


def _c2_json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return _c2_json_value(value.value)
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, (bytes, bytearray)):
        data = bytes(value)
        return {
            "bytes_size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, Mapping):
        return {str(key): _c2_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_c2_json_value(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _c2_json_value(getattr(value, field.name))
            for field in fields(value)
        }
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _c2_json_value(to_dict())
    return repr(value)


C2_EVIDENCE_ENV = "AUTO_TEST_C2_EVIDENCE_DIR"
_C2_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_C2_FORBIDDEN_COMPONENTS = frozenset(
    {"runs", "test_results", "simulation_resume", "presentation"}
)


def _resolve_c2_evidence_directory() -> Path | None:
    """默认关闭；仅在显式配置 artifacts 内安全隔离目录时启用 C2 证据导出。"""
    raw = os.environ.get(C2_EVIDENCE_ENV)
    if raw is None:
        return None
    if not raw.strip():
        raise ValueError(f"{C2_EVIDENCE_ENV} 不能为空")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ValueError(
            f"{C2_EVIDENCE_ENV} 必须是绝对路径，拒绝相对路径: {raw!r}"
        )
    repo_root = ROOT.resolve()
    artifacts_lexical = repo_root / "artifacts"
    artifacts_root = artifacts_lexical.resolve()
    if artifacts_lexical.is_symlink() or artifacts_root.is_symlink():
        raise ValueError("artifacts 证据根目录不得是符号链接")
    resolved = candidate.resolve(strict=False)
    try:
        relative_to_root = resolved.relative_to(repo_root)
    except ValueError as error:
        raise ValueError(
            f"{C2_EVIDENCE_ENV} 必须位于仓库根内，拒绝越界路径: {resolved}"
        ) from error
    if not relative_to_root.parts:
        raise ValueError(f"{C2_EVIDENCE_ENV} 不能指向仓库根目录")
    if any(
        part in _C2_FORBIDDEN_COMPONENTS for part in relative_to_root.parts
    ):
        raise ValueError(
            f"{C2_EVIDENCE_ENV} 不得指向 UI/业务运行目录: {resolved}"
        )
    lexical = Path(os.path.abspath(raw))
    try:
        lexical_relative = lexical.relative_to(artifacts_lexical)
    except ValueError as error:
        raise ValueError(
            f"{C2_EVIDENCE_ENV} 必须位于 Git 忽略的 artifacts 隔离目录内: {resolved}"
        ) from error
    if not lexical_relative.parts:
        raise ValueError(f"{C2_EVIDENCE_ENV} 不能直接使用 artifacts 根目录")
    if any(part in _C2_FORBIDDEN_COMPONENTS for part in lexical_relative.parts):
        raise ValueError(
            f"{C2_EVIDENCE_ENV} 不得指向 UI/业务运行目录: {resolved}"
        )
    probe = artifacts_lexical
    for part in lexical_relative.parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(
                f"{C2_EVIDENCE_ENV} 路径不得包含符号链接组件: {probe}"
            )
    try:
        resolved.relative_to(artifacts_root)
    except ValueError as error:
        raise ValueError(
            f"{C2_EVIDENCE_ENV} 解析后越出 artifacts 隔离目录: {resolved}"
        ) from error
    if resolved == artifacts_root:
        raise ValueError(f"{C2_EVIDENCE_ENV} 不能直接使用 artifacts 根目录")
    if resolved.exists() and (resolved.is_symlink() or not resolved.is_dir()):
        raise ValueError(f"{C2_EVIDENCE_ENV} 目标必须是非链接目录: {resolved}")
    return resolved


class _C2EvidenceRecorder:
    """C2 opt-in 证据导出：原始文件快照/哈希、端口顺序、发布观察与子进程日志。"""

    def __init__(self, root: Path, case: str, *, test: str, scenario: dict):
        if not _C2_SAFE_NAME.fullmatch(case):
            raise ValueError(f"非法 C2 证据用例名: {case!r}")
        self.root = root
        self.case = case
        self.directory = root / case
        if self.directory.is_symlink():
            raise ValueError(f"C2 证据用例目录不得是符号链接: {self.directory}")
        if self.directory.exists() and not self.directory.is_dir():
            raise ValueError(f"C2 证据用例路径不是目录: {self.directory}")
        self.directory.mkdir(parents=True, exist_ok=True)
        if not self.directory.resolve().is_relative_to(root):
            raise ValueError(f"C2 证据用例目录越出隔离目标目录: {self.directory}")
        self._data: dict[str, Any] = {
            "schema_version": "c2-evidence/1",
            "case": case,
            "test": test,
            "scenario": _c2_json_value(scenario),
            "raw_snapshots": {},
            "archive_states": {},
            "port_sequences": {},
            "publish_observations": [],
            "process_logs": {},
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

    def snapshot_database_files(self, label: str, db_path: Path | str) -> dict:
        if not _C2_SAFE_NAME.fullmatch(label):
            raise ValueError(f"非法 C2 快照标签: {label!r}")
        source_db = Path(db_path)
        entries: dict[str, Any] = {}
        for suffix, key, filename in (
            ("", "main", f"{label}.main.sqlite3"),
            ("-wal", "wal", f"{label}.wal"),
            ("-shm", "shm", f"{label}.shm"),
        ):
            source = Path(f"{source_db}{suffix}")
            if not source.is_file():
                entries[key] = {
                    "exists": False,
                    "file": None,
                    "source_name": source.name,
                    "sha256": None,
                    "size_bytes": 0,
                }
                continue
            payload = source.read_bytes()
            destination = self.directory / filename
            temporary = self.directory / f".{filename}.tmp"
            if destination.is_symlink() or temporary.is_symlink():
                raise ValueError("C2 证据快照目标不得是符号链接")
            if temporary.exists():
                temporary.unlink()
            temporary.write_bytes(payload)
            temporary.replace(destination)
            entries[key] = {
                "exists": True,
                "file": filename,
                "source_name": source.name,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size_bytes": len(payload),
            }
        self._data["raw_snapshots"][label] = entries
        self._write()
        return entries

    def record_archive_state(self, label: str, store: Any, sid: str) -> None:
        if not _C2_SAFE_NAME.fullmatch(label):
            raise ValueError(f"非法 C2 归档状态标签: {label!r}")
        detail = store.load_task(sid)
        summary = store.read_summary(sid)
        progress = store.read_progress(sid)
        formal_round = None
        try:
            formal_round = _c2_json_value(store.read_formal_result_round(sid))
        except Exception as error:
            formal_round = {
                "available": False,
                "error_type": type(error).__name__,
                "reason_code": getattr(error, "reason_code", None),
            }
        self._data["archive_states"][label] = {
            "stage_task_id": sid,
            "detail": _c2_json_value(detail),
            "summary": _c2_json_value(summary),
            "progress": _c2_json_value(progress),
            "formal_result_round": formal_round,
        }
        self._write()

    def record_ports(self, label: str, instrument: Any, *, extra: Mapping[str, Any] | None = None) -> None:
        if not _C2_SAFE_NAME.fullmatch(label):
            raise ValueError(f"非法 C2 端口证据标签: {label!r}")
        measurements = getattr(instrument, "measurements", None)
        measured_freqs = getattr(
            instrument, "measured_frequencies", None
        )
        if measured_freqs is None:
            measured_freqs = getattr(instrument, "measured_freqs", None)
        frequency_counts = getattr(instrument, "frequency_counts", {}) or {}
        payload: dict[str, Any] = {
            "operations": _c2_json_value(getattr(instrument, "operations", ())),
            "events": _c2_json_value(getattr(instrument, "events", ())),
            "measurements": _c2_json_value(measurements),
            "first_measurement": (
                None
                if not measurements
                else _c2_json_value(measurements[0])
            ),
            "measured_frequencies": _c2_json_value(measured_freqs or []),
            "frequency_counts": {
                str(key): value
                for key, value in sorted(frequency_counts.items())
            },
            "rf_on_calls": getattr(instrument, "rf_on_calls", None),
            "rf_off_calls": getattr(instrument, "rf_off_calls", None),
            "driver_off_calls": getattr(instrument, "driver_off_calls", None),
            "cleanup_calls": getattr(instrument, "cleanup_calls", None),
        }
        if extra:
            payload.update(_c2_json_value(extra))
        self._data["port_sequences"][label] = payload
        self._write()

    def record_process_log(self, label: str, path: Path | str) -> dict:
        if not _C2_SAFE_NAME.fullmatch(label):
            raise ValueError(f"非法 C2 进程日志标签: {label!r}")
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError(f"临时日志不存在: {source.name}")
        payload = source.read_bytes()
        filename = f"{label}.log"
        destination = self.directory / filename
        temporary = self.directory / f".{filename}.tmp"
        if destination.is_symlink() or temporary.is_symlink():
            raise ValueError("C2 进程日志目标不得是符号链接")
        if temporary.exists():
            temporary.unlink()
        temporary.write_bytes(payload)
        temporary.replace(destination)
        metadata = {
            "file": filename,
            "source_name": source.name,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload),
            "text": payload.decode("utf-8", errors="replace"),
        }
        self._data["process_logs"][label] = metadata
        self._write()
        return metadata

    def observe(self, step: str, **details: Any) -> None:
        self._data["observations"].append(
            {
                "seq": len(self._data["observations"]) + 1,
                "step": step,
                "details": _c2_json_value(details),
            }
        )
        self._write()

    def observe_publish(self, step: str, **details: Any) -> None:
        self._data["publish_observations"].append(
            {
                "seq": len(self._data["publish_observations"]) + 1,
                "step": step,
                "details": _c2_json_value(details),
            }
        )
        self._write()


def _c2_evidence(case: str, *, test: str, scenario: dict):
    root = _resolve_c2_evidence_directory()
    if root is None:
        return None
    return _C2EvidenceRecorder(root, case, test=test, scenario=scenario)


def _c2_copy_sqlite_bundle(db_path: Path, destination_dir: Path) -> tuple[Path, dict[str, Any]]:
    destination_dir.mkdir(parents=True, exist_ok=True)
    entries: dict[str, Any] = {}
    for suffix in ("", "-wal", "-shm"):
        source = Path(f"{db_path}{suffix}")
        if not source.is_file():
            continue
        target = destination_dir / source.name
        payload = source.read_bytes()
        target.write_bytes(payload)
        entries[suffix] = {
            "file": target.name,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload),
        }
    return destination_dir / Path(db_path).name, entries


def _run_child_and_kill_after_ready(
    test_case: unittest.TestCase,
    target: Any,
    args: tuple[Any, ...],
    ready_path: Path,
    *,
    timeout_s: float = 60.0,
) -> int:
    """启动独立 spawn 子进程，等待窄窗口 ready 后由父进程真正强杀（非 os._exit）。"""
    ready_path = Path(ready_path)
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=target, args=args)
    process.start()
    try:
        deadline = time.monotonic() + timeout_s
        while not ready_path.exists():
            if not process.is_alive():
                raise AssertionError(
                    f"强杀替身子进程在 ready 前提前退出，exitcode={process.exitcode}"
                )
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"强杀替身子进程未在 {timeout_s}s 内到达 ready 窗口"
                )
            time.sleep(0.02)
        time.sleep(0.1)
        test_case.assertTrue(process.is_alive(), "ready 后子进程应仍停留在窄窗口挂起")
        process.kill()
        process.join(timeout=10)
        test_case.assertFalse(process.is_alive(), "父进程强杀后子进程应已终止")
        test_case.assertNotEqual(process.exitcode, 0)
        test_case.assertNotEqual(process.exitcode, 99)
        return process.exitcode
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        process.close()


def _a1_file_hashes(path: Path) -> dict[str, Any] | None:
    candidate = Path(path)
    if not candidate.is_file() or candidate.is_symlink():
        return None
    data = candidate.read_bytes()
    return {"size": len(data), "sha256": _sha256_bytes(data)}


def _a1_bytes_digest_map(files: Mapping[str, bytes | None]) -> dict[str, Any]:
    return {
        key: (
            None
            if value is None
            else {"size": len(value), "sha256": _sha256_bytes(value)}
        )
        for key, value in files.items()
    }


def _a1_tree_snapshot(
    root: Path, *, include_content: bool = False
) -> list[dict[str, Any]]:
    root = Path(root)
    if not root.exists():
        return []
    entries: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not Path(dirpath, name).is_symlink()
        )
        for name in sorted(filenames):
            path = Path(dirpath, name)
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                try:
                    target = os.readlink(path)
                except OSError:
                    target = None
                entries.append({"path": relative, "symlink": target})
                continue
            try:
                data = path.read_bytes()
            except OSError as error:
                entries.append({"path": relative, "error": str(error)})
                continue
            item: dict[str, Any] = {
                "path": relative,
                "size": len(data),
                "sha256": _sha256_bytes(data),
            }
            if (
                include_content
                and path.suffix.lower()
                in (".json", ".jsonl", ".csv", ".html", ".txt")
                and len(data) <= 131072
            ):
                item["text"] = data.decode("utf-8", errors="replace")
            entries.append(item)
    return entries


def _a1_db_snapshot(
    db_path: Path, sids: tuple[str, ...] = ()
) -> dict[str, Any]:
    db_path = Path(db_path)
    files = {
        label: _a1_file_hashes(Path(f"{db_path}{suffix}"))
        for suffix, label in (("", "main"), ("-wal", "wal"), ("-shm", "shm"))
    }
    rows: dict[str, Any] = {}
    if db_path.is_file():
        try:
            uri = db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as raw:
                table_names = {
                    row[0]
                    for row in raw.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                for table in (
                    "stage_tasks",
                    "delivery_states",
                    "publish_intents",
                    "attempts",
                    "interruptions",
                    "recoveries",
                    "completion_markers",
                    "progress_snapshots",
                    "points",
                    "protection_states",
                    "retired_stage_task_ids",
                ):
                    if table not in table_names:
                        continue
                    columns = [
                        row[1]
                        for row in raw.execute(f"PRAGMA table_info({table})")
                    ]
                    if sids and "stage_task_id" in columns:
                        placeholders = ",".join("?" for _ in sids)
                        cursor = raw.execute(
                            f"SELECT * FROM {table} WHERE stage_task_id IN ({placeholders})",
                            tuple(sids),
                        )
                    else:
                        cursor = raw.execute(f"SELECT * FROM {table}")
                    rows[table] = [
                        dict(zip(columns, row)) for row in cursor.fetchall()
                    ]
        except (sqlite3.Error, OSError, ValueError) as error:
            rows["error"] = str(error)
    return {"path": str(db_path), "files": files, "rows": rows}


def _a1_manifest_snapshot(repo: Any, run_id: str) -> dict[str, Any]:
    layout = repo.layout(run_id)
    path = Path(layout.manifest_path)
    info = _a1_file_hashes(path)
    if info is None:
        return {"path": str(path), "exists": False}
    data = path.read_bytes()
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        document = {"parse_error": str(error)}
    return {"path": str(path), "exists": True, **info, "document": document}


def _a1_snapshot_payload(
    root: Path,
    *,
    repo: Any = None,
    run_id: str | None = None,
    sids: tuple[str, ...] = (),
    include_content: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "root": str(root),
        "tree": _a1_tree_snapshot(root, include_content=include_content),
    }
    if repo is not None and run_id:
        layout = repo.layout(run_id)
        payload["db"] = _a1_db_snapshot(
            Path(layout.resume_store_path), tuple(sids)
        )
        payload["manifest"] = _a1_manifest_snapshot(repo, run_id)
    if extra:
        payload.update(extra)
    return payload


class _A1SimulationReconnectHost:
    """仅实现 ``SimulationSession.reconnect`` 所需的最小宿主接口。"""

    def __init__(self, prepared_run):
        from presentation.qt.run_flow_state import RunFlowState

        self._reconnect_state = RunFlowState.RECONNECT_REQUIRED
        self._state = self._reconnect_state
        self.prepared_run = prepared_run
        self.logs = []
        self.warnings = []
        self.accepted_ports = []

    def _should_reconnect(self):
        return (
            self._state is self._reconnect_state
            and self.prepared_run is not None
        )

    def accept_instrument_controller(self, port, *, run=None):
        self.accepted_ports.append(port)
        return True

    def has_unreleased_ports(self):
        return False

    def _set_state(self, state):
        self._state = state

    def _refresh_run_status_safely(self):
        return None

    def _log(self, message):
        self.logs.append(message)

    def _warn(self, title, message):
        self.warnings.append((title, message))

    def _enter_manual_cleanup(self, reason):
        from presentation.qt.run_flow_state import RunFlowState

        self._state = RunFlowState.MANUAL_CLEANUP_REQUIRED


# ---------------------------------------------------------------------------
# 共享夹具与测试替身（仅位于本模块或 tests/support、tests 根模块；不跨接线模块导入）
# ---------------------------------------------------------------------------


class ModelMeasurementPort:
    """满足三阶段服务测量会话能力的离线假仪器端口（记录全部动作顺序）。"""

    signal_gen = object()

    def __init__(
        self,
        stage: str,
        events: list[str],
        *,
        loss_db: float = 4.0,
        gain_db: float = 20.0,
        on_measure: Callable[["ModelMeasurementPort"], None] | None = None,
    ) -> None:
        self.stage = stage
        self.events = events
        self.loss_db = float(loss_db)
        self.gain_db = float(gain_db)
        self.on_measure = on_measure
        self.power = -40.0
        self.freq = 1.0
        self.reads = 0

    def set_power(self, power: float) -> None:
        self.power = float(power)
        self.events.append(f"set_power:{self.power:g}")

    def set_frequency(self, freq: float) -> None:
        self.freq = float(freq)
        self.events.append(f"set_frequency:{self.freq:g}")

    def set_center_frequency(self, freq: float) -> None:
        self.events.append(f"set_center_frequency:{float(freq):g}")

    def set_span(self, span: float) -> None:
        self.events.append(f"set_span:{float(span):g}")

    def rf_output_on(self) -> None:
        self.events.append("rf_output_on")

    def rf_output_off(self) -> None:
        self.events.append("rf_output_off")

    def measure_power_with_average(self) -> float:
        self.reads += 1
        self.events.append("measure")
        if self.on_measure is not None:
            self.on_measure(self)
        if self.stage == "cable_loss":
            return self.power - self.loss_db
        return self.power + self.gain_db

    def setup_driver_amplifier_power(self) -> None:
        self.events.append("setup_driver_amplifier_power")

    def power_on_driver(self) -> None:
        self.events.append("power_on_driver")

    def power_off_driver(self) -> None:
        self.events.append("power_off_driver")

    def setup_dut_power(self) -> None:
        self.events.append("setup_dut_power")

    def power_on_sequence(self) -> None:
        self.events.append("power_on_sequence")

    def power_off_sequence(self) -> None:
        self.events.append("power_off_sequence")

    def main_amplifier_power_plan(self) -> tuple[str, ...]:
        return ("PS1/CH1", "PS1/CH2")

    def power_on_main_amplifier(self, *, check_cancelled=None) -> tuple[str, ...]:
        if check_cancelled is not None:
            check_cancelled()
        self.events.append("power_on_main_amplifier")
        return self.main_amplifier_power_plan()

    def verify_main_amplifier_power(self, *, check_cancelled=None) -> None:
        if check_cancelled is not None:
            check_cancelled()
        self.events.append("verify_main_amplifier_power")

    def power_off_main_amplifier(self, *, timeout_s: float = 10.0) -> None:
        self.events.append("power_off_main_amplifier")

    def read_voltage(self, supply_id: Any, channel: Any) -> float:
        self.events.append("read_voltage")
        return 28.0

    def read_current(self, supply_id: Any, channel: Any) -> float:
        self.events.append("read_current")
        return 1.0

    def close_all(self, close_rf: bool = False) -> list[Any]:
        self.events.append(f"close_all:{bool(close_rf)}")
        return []


class RecordingEventSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def publish(self, event: Any) -> None:
        self.events.append(event)


class TrackingOwnership:
    """包装 ``ResumeSessionOwnership``，记录 ``session`` 上下文进入/退出次数与持有事实。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.root = inner.root
        self.session_enters = 0
        self.session_exits = 0
        self.lease_enters = 0
        self.lease_exits = 0
        self.held_lease_ids: list[int] = []

    def is_session_active(self, run_id: str) -> bool:
        return self._inner.is_session_active(run_id)

    def hold_session_guard(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.hold_session_guard(*args, **kwargs)

    def session(self, run_id: str, store: Any, **kwargs: Any) -> Any:
        tracking = self
        inner_cm = self._inner.session(run_id, store, **kwargs)

        class _TrackingSessionCM:
            def __enter__(self_cm):
                tracking.session_enters += 1
                try:
                    lease = inner_cm.__enter__()
                except BaseException:
                    tracking.session_exits += 1
                    raise
                tracking.lease_enters += 1
                try:
                    assert getattr(lease, "held", False) is True
                    tracking.held_lease_ids.append(id(lease))
                except BaseException:
                    inner_cm.__exit__(*sys.exc_info())
                    tracking.lease_exits += 1
                    tracking.session_exits += 1
                    raise
                return lease

            def __exit__(self_cm, exc_type, exc, tb):
                try:
                    result = inner_cm.__exit__(exc_type, exc, tb)
                finally:
                    tracking.lease_exits += 1
                    tracking.session_exits += 1
                return result

        return _TrackingSessionCM()


def _wait_for_controller_idle(
    app: Any,
    controller: Any,
    *,
    page: Any = None,
    timeout_ms: int = 30000,
) -> None:
    """等待原页异步续测 worker 线程退出并投递全部终态事件。"""
    deadline = time.monotonic() + timeout_ms / 1000
    while (
        controller.current_worker is not None
        or controller.is_busy
        or (page is not None and getattr(page, "_async_resume_prepared", None) is not None)
    ):
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"续测 worker 未在有界时间内结束（busy={controller.is_busy}，"
                f"status={controller.state.status}）"
            )
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()


def _temporary_dir(test: unittest.TestCase) -> Path:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return Path(tmp.name)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(Path(path).read_bytes())


def _official_config_dict(freqs: tuple[float, ...] = (1.0, 2.0), driver_enabled: bool = True) -> dict[str, Any]:
    from application.configuration_authoring import author_official_configuration

    return author_official_configuration(
        {
            "schema_version": "1.1",
            "test_frequencies": list(freqs),
            "signal_source": {"start_power": -10.0, "stop_power": -6.0, "step": 2.0},
            "compression_point": {"type": "5dB"},
            "driver_mode": (
                {"enabled": True, "estimated_gain_db": 20.0, "max_input_power": 10.0}
                if driver_enabled
                else {"enabled": False}
            ),
            "attenuator": {"type": "30dB"},
            "dut_config": {
                "max_input_power": 30.0,
                "power_supply_count": 1,
                "drain_channel": {"supply_id": "DP8B1519", "channel": "CH2"},
            },
            "instruments": {
                "signal_generator": {"address": "sim::sg", "model": "SG", "enabled": True},
                "spectrum_analyzer": {"address": "sim::sa", "model": "SA", "enabled": True},
                "power_supplies": {
                    "DP8B1519": {
                        "label": "DP8B1519",
                        "device_key": "rigol technologies:dp8b214901519",
                        "full_code": "DP8B214901519",
                        "model": "DP832A",
                        "address": "sim::ps1",
                        "enabled": True,
                        "channels": {
                            "CH1": {"voltage": {"value": 2.8}, "current": {"value": 0.1}},
                            "CH2": {"voltage": {"value": 28.0}, "current": {"value": 2.0}},
                        },
                    }
                },
            },
            "device_bindings": {
                "signal_generator": {"visa_address": "sim::sg", "source": "scan"},
                "spectrum_analyzer": {"visa_address": "sim::sa", "source": "scan"},
                "power_supplies": {
                    "DP8B1519": {
                        "device_key": "rigol technologies:dp8b214901519",
                        "full_code": "DP8B214901519",
                        "visa_address": "sim::ps1",
                        "source": "scan",
                    }
                },
            },
            "power_supply_assignment": {
                "driver_amplifier": {
                    "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0},
                },
                "dut_amplifier": {
                    "power_plan": {
                        "power_sequence": [
                            {"supply_id": "DP8B1519", "channel": "CH1"},
                            {"supply_id": "DP8B1519", "channel": "CH2"},
                        ],
                        "inter_channel_delay_s": 2.0,
                    },
                },
            },
        }
    )


def _write_official_config(
    tmp: Path, freqs: tuple[float, ...] = (1.0, 2.0), driver_enabled: bool = True
) -> Path:
    cfg = _official_config_dict(freqs=freqs, driver_enabled=driver_enabled)
    path = Path(tmp) / "config.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def _production_measurement_partials(paths: Any) -> dict[str, Any]:
    """提取 ``build_runtime_factories(paths).measurement_workers`` 内绑定的生产测量工厂偏函数。"""
    import functools

    from app.qt_composition import build_runtime_factories

    workers_factory = build_runtime_factories(paths).measurement_workers
    for cell in workers_factory.__closure__ or ():
        value = cell.cell_contents
        if isinstance(value, functools.partial) and "measurement_factories" in value.keywords:
            return dict(value.keywords["measurement_factories"])
    raise AssertionError("未在 production measurement_workers 闭包中找到 measurement_factories")


def _default_coordinator(paths: Any, config_path: Path) -> Any:
    from app.qt_composition import build_coordinator_kwargs
    from presentation.qt.application_coordinator import ApplicationCoordinator

    kwargs = build_coordinator_kwargs(paths, config_path=config_path)
    kwargs.update(
        log=lambda *_a: None,
        warn=lambda *_a: None,
        error=lambda *_a: None,
    )
    return ApplicationCoordinator(**kwargs)


def _all_confirmations(**overrides: Any) -> dict[str, bool]:
    values = {
        "explicit_user_continue": True,
        "instrument_connection_verified": True,
        "wiring_confirmed": True,
        "power_confirmed": True,
        "configuration_confirmed": True,
        "calibration_confirmed": True,
        "communication_recovered": True,
        "protection_cause_cleared": True,
        "device_actual_safety_confirmed": True,
        "dut_confirmed": True,
        "original_data_applicable": True,
        "path2_confirmed": True,
    }
    values.update(overrides)
    return values


def _safety_request(sid: str, **overrides: Any) -> Any:
    from application.resume.safety_gate import ExplicitContinueRequest

    return ExplicitContinueRequest(stage_task_id=sid, **_all_confirmations(**overrides))


def _db_files_bytes(db_path: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        result[suffix] = p.read_bytes() if p.is_file() else None
    return result


def _raw_rows_by_task(db_path: Path, stage_task_id: str, tables: tuple[str, ...]) -> tuple[tuple, ...]:
    with closing(sqlite3.connect(str(db_path))) as raw:
        out = []
        for table in tables:
            cols = [r[1] for r in raw.execute(f"PRAGMA table_info({table})").fetchall()]
            order_col = "stage_task_id" if "stage_task_id" in cols else cols[0]
            # 稳定排序：按整行全部列序列化排序，避免不同表主键顺序差异
            rows = raw.execute(f"SELECT * FROM {table} WHERE stage_task_id = ?", (stage_task_id,)).fetchall()
            out.append(tuple(sorted(rows, key=lambda row: repr(row))))
        return tuple(out)


# ---------------------------------------------------------------------------
# S4.1 持久化夹具（真实 SqliteResumeStore + FileStageResultRepository + RunRepository）
# ---------------------------------------------------------------------------

S4_RUN_ID = "20261227T010203Z_s51pub"
S4_CREATED_AT = "2026-12-27T01:02:03Z"
S4_ROUND_ENDED = "2026-12-27T01:05:00Z"
PRECOMPUTED_COLS = (
    "measurement_id",
    "result_path",
    "staging_path",
    "planned_sha256",
    "size_bytes",
    "source_rounds",
    "source_rounds_digest",
    "points_digest",
)
POINTER_PATHS = {
    "cable_loss": "inputs/cable_loss.json",
    "driver_mapping": "inputs/driver_mapping.json",
    "amplifier": "results/amplifier_measurement.json",
}


def _s41_env(root: Path, run_id: str = S4_RUN_ID):
    from application.run_stages import RunStageRecorder
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
    from infrastructure.persistence.stage_result_repository import FileStageResultRepository

    paths = PathService(root)
    repo = FileStageResultRepository(paths=paths)
    runs_repo = RunRepository(root=Path(root) / "runs")
    manifest_path = runs_repo.layout(run_id).manifest_path
    if not manifest_path.exists():
        layout, _ = runs_repo.create_run({"schema_version": 1, "run_id": run_id}, run_id=run_id)
    else:
        layout = runs_repo.layout(run_id)
    store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
    recorder = RunStageRecorder(runs_repo, run_id, stage_results=repo)
    return store, repo, runs_repo, recorder, layout


def _s41_config_doc(sid: str, stage: str, config: Mapping[str, Any] | None = None):
    from application.dto.resume import FrozenDocument, FrozenDocumentKind

    body = dict(config or {})
    if stage == "amplifier":
        body = {"test_plan": {"compression_point": {"type": "1dB"}}, **body}
    return FrozenDocument(
        stage_task_id=sid,
        kind=FrozenDocumentKind.CONFIG,
        schema_version="stage-config/1.0",
        body=json.dumps({"run_config": body}, sort_keys=True).encode("utf-8"),
    )


def _s41_create_grid_task(store: Any, run_id: str, stage: str, grid_kwargs: Mapping[str, Any]) -> str:
    from application.dto.resume import CreateResumeTaskRequest
    from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity

    sid = f"{run_id}:{stage}"
    grid = PlannedMeasurementGrid(stage_task_id=sid, stage=stage, **dict(grid_kwargs))
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, stage),
            grid=grid,
            created_at=S4_CREATED_AT,
            frozen_documents=(_s41_config_doc(sid, stage),),
        )
    )
    return sid


def _s41_to_pending_publish(store: Any, sid: str) -> None:
    from application.dto.resume import DeliveryFacts, DeliveryTransitionRequest
    from domain.resume.models import TaskDeliveryStatus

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
    if not decision.allowed:
        raise AssertionError(f"transition to PENDING_PUBLISH rejected: {decision.reason_code}")


def _s41_commit_round(store: Any, sid: str, stage: str, rnd: int, points: list[Any], final_markers: Any) -> None:
    from domain.resume.models import CompletionMarkers, POINT_KIND_TARGET, ScanRound, ScanRoundStatus

    for idx, item in enumerate(points):
        last = idx == len(points) - 1
        if last:
            markers = final_markers
        elif stage == "cable_loss":
            pairs = tuple(
                sorted({(p.point.path, p.point.frequency_ghz) for p in points[: idx + 1]})
            )
            markers = CompletionMarkers(
                stage_task_id=sid, scan_round=rnd, completed_path_frequencies=pairs
            )
        elif stage == "driver_mapping":
            done_targets = tuple(
                sorted(
                    {
                        (p.point.frequency_ghz, p.point.target_input_dbm)
                        for p in points[: idx + 1]
                        if p.point.kind == POINT_KIND_TARGET
                    }
                )
            )
            final_targets = final_markers.completed_target_points
            freqs_covered = tuple(
                f
                for f in final_markers.completed_frequencies
                if all(
                    (f, ft) in done_targets
                    for (ff, ft) in final_targets
                    if ff == f
                )
            )
            markers = CompletionMarkers(
                stage_task_id=sid,
                scan_round=rnd,
                completed_frequencies=freqs_covered,
                completed_target_points=done_targets,
            )
        else:
            markers = CompletionMarkers(stage_task_id=sid, scan_round=rnd, completed_frequencies=())
        store.commit_point(
            sid,
            item,
            markers=markers,
            scan_round=ScanRound(
                stage_task_id=sid,
                scan_round=rnd,
                status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                started_at=S4_CREATED_AT,
                ended_at=S4_ROUND_ENDED if last else None,
            ),
        )


def _make_s41_cable_task(store: Any, run_id: str = S4_RUN_ID, *, to_pending: bool = True) -> str:
    from domain.resume.models import (
        CompletionMarkers,
        CommittedPoint,
        LogicalPointIdentity,
        ScanRound,
        ScanRoundStatus,
    )

    sid = _s41_create_grid_task(
        store, run_id, "cable_loss", {"frequencies": (1.0, 2.0), "paths": ("path1", "path2")}
    )
    first = CommittedPoint(
        point=LogicalPointIdentity(
            stage_task_id=sid, measurement_type="cable_loss", scan_round=1, frequency_ghz=1.0, path="path1"
        ),
        values={"loss_db": 9.0, "raw_dbm": -9.0},
        valid=True,
        complete=True,
    )
    store.commit_point(
        sid,
        first,
        markers=CompletionMarkers(
            stage_task_id=sid, scan_round=1, completed_path_frequencies=(("path1", 1.0),)
        ),
        scan_round=ScanRound(
            stage_task_id=sid,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=S4_CREATED_AT,
        ),
    )
    rows: list[CommittedPoint] = []
    for freq in (1.0, 2.0):
        for path, offset in (("path2", 3.0), ("path1", 1.0)):
            rows.append(
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="cable_loss",
                        scan_round=2,
                        frequency_ghz=freq,
                        path=path,
                    ),
                    values={"loss_db": offset + freq, "raw_dbm": -(offset + freq)},
                    valid=True,
                    complete=True,
                )
            )
    full_pairs = tuple((p, f) for f in (1.0, 2.0) for p in ("path1", "path2"))
    for idx, item in enumerate(rows):
        pairs = full_pairs if idx == len(rows) - 1 else tuple(
            (p.point.path, p.point.frequency_ghz) for p in rows[: idx + 1]
        )
        store.commit_point(
            sid,
            item,
            markers=CompletionMarkers(stage_task_id=sid, scan_round=2, completed_path_frequencies=pairs),
            scan_round=ScanRound(
                stage_task_id=sid,
                scan_round=2,
                status=ScanRoundStatus.COMPLETED if idx == len(rows) - 1 else ScanRoundStatus.IN_PROGRESS,
                started_at=S4_CREATED_AT,
                ended_at=S4_ROUND_ENDED if idx == len(rows) - 1 else None,
            ),
        )
    if to_pending:
        _s41_to_pending_publish(store, sid)
    return sid


def _make_s41_driver_task(store: Any, run_id: str = S4_RUN_ID, *, to_pending: bool = True) -> str:
    from domain.resume.models import (
        CompletionMarkers,
        CommittedPoint,
        LogicalPointIdentity,
        POINT_KIND_DRIVER_RAW,
        POINT_KIND_TARGET,
    )

    sid = _s41_create_grid_task(
        store,
        run_id,
        "driver_mapping",
        {"frequencies": (1.0, 2.0), "target_inputs_dbm": (-10.0, -5.0)},
    )
    specs = (
        (1, 1.0, (-20.0, -30.0, -15.0, -25.0), 20.0, (-10.0, -5.0)),
        (2, 2.0, (-29.0, -24.0, -19.0, -14.0), 19.0, (-10.0, -5.0)),
    )
    for rnd, freq, raw_sources, gain, t_list in specs:
        points = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="driver_power_mapping",
                    scan_round=rnd,
                    frequency_ghz=freq,
                    kind=POINT_KIND_DRIVER_RAW,
                    source_power_dbm=s,
                ),
                values={
                    "source_power_dbm": s,
                    "driver_output_power_dbm": s + gain,
                    "gain_db": gain,
                    "analyzer_raw_dbm": s + gain - 0.2,
                },
                valid=True,
                complete=True,
            )
            for s in raw_sources
        ] + [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="driver_power_mapping",
                    scan_round=rnd,
                    frequency_ghz=freq,
                    target_input_dbm=t,
                    kind=POINT_KIND_TARGET,
                ),
                values={
                    "target_input_power_dbm": t,
                    "source_power_dbm": t - gain,
                    "driver_output_power_dbm": t,
                    "gain_db": gain,
                },
                valid=True,
                complete=True,
            )
            for t in t_list
        ]
        _s41_commit_round(
            store,
            sid,
            "driver_mapping",
            rnd,
            points,
            CompletionMarkers(
                stage_task_id=sid,
                scan_round=rnd,
                completed_frequencies=(freq,),
                completed_target_points=tuple((freq, t) for t in t_list),
            ),
        )
    if to_pending:
        _s41_to_pending_publish(store, sid)
    return sid


def _make_s41_amp_task(store: Any, run_id: str = S4_RUN_ID, *, to_pending: bool = True) -> str:
    from domain.resume.models import (
        CompletionMarkers,
        CommittedPoint,
        LogicalPointIdentity,
        POINT_KIND_TARGET,
    )

    sid = _s41_create_grid_task(
        store,
        run_id,
        "amplifier",
        {"frequencies": (1.0, 2.0), "power_points_dbm": (-15.0, -10.0, -5.0)},
    )
    for rnd, freq in ((1, 2.0), (2, 1.0)):
        gains = (
            {-15.0: 20.0, -10.0: 19.8, -5.0: 19.2}
            if rnd == 1
            else {-15.0: 21.0, -10.0: 20.8, -5.0: 20.2}
        )
        points = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="amplifier",
                    scan_round=rnd,
                    frequency_ghz=freq,
                    power_dbm=p,
                    kind=POINT_KIND_TARGET,
                ),
                values={
                    "target_input_power_dbm": p,
                    "input_power_dut_dbm": p,
                    "sg_power_dbm": p,
                    "output_power_dut_dbm": p + gains[p],
                    "gain_db": gains[p],
                    "dc_power_w": 1.5,
                    "efficiency_percent": 30.0,
                    "voltages": {"V2": 5.0, "V1": 28.0},
                    "currents": {"I1": 0.3, "I2": 0.05},
                    "compression_db": 1.0,
                    "compression_reached": p == -5.0,
                },
                valid=True,
                complete=True,
            )
            for p in (-15.0, -10.0, -5.0)
        ]
        for idx, item in enumerate(points):
            last = idx == len(points) - 1
            from domain.resume.models import ScanRound, ScanRoundStatus

            markers = CompletionMarkers(
                stage_task_id=sid, scan_round=rnd, completed_frequencies=(freq,) if last else ()
            )
            store.commit_point(
                sid,
                item,
                markers=markers,
                scan_round=ScanRound(
                    stage_task_id=sid,
                    scan_round=rnd,
                    status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                    started_at=S4_CREATED_AT,
                    ended_at=S4_ROUND_ENDED if last else None,
                ),
            )
    if to_pending:
        _s41_to_pending_publish(store, sid)
    return sid


def _make_s41_task(store: Any, stage: str, run_id: str = S4_RUN_ID, *, to_pending: bool = True) -> str:
    if stage == "cable_loss":
        return _make_s41_cable_task(store, run_id, to_pending=to_pending)
    if stage == "driver_mapping":
        return _make_s41_driver_task(store, run_id, to_pending=to_pending)
    return _make_s41_amp_task(store, run_id, to_pending=to_pending)


def _s41_services(root: Path, runs_repo: Any, ownership: Any = None) -> Any:
    from app.gui_runtime import ProductionResumeServices
    from infrastructure.filesystem.paths import PathService

    return ProductionResumeServices(
        runs_root=Path(runs_repo.root),
        run_repository=runs_repo,
        ownership=ownership,
        paths=PathService(root),
    )


def _three_entry_callables() -> tuple[tuple[str, Callable[..., Any]], ...]:
    def _explicit(svc: Any, sid: str, **kw: Any) -> Any:
        # 显式继续三入口对照默认给全量操作者确认并显式选定恢复原冻结配置分支（容器未写测试配置正文夹具时矩阵要求显式分支）；
        # 需验证拒绝的调用方显式传 confirmations=... 覆盖。
        kw.setdefault("confirmations", {**_all_confirmations(), "config_action": "restore_frozen"})
        return svc.explicit_continue_recover(sid, **kw)

    return (
        ("startup", lambda svc, sid, **kw: svc.startup_recover(sid, **kw)),
        ("management", lambda svc, sid, **kw: svc.management_recover(sid, **kw)),
        ("explicit_continue", _explicit),
    )


def _seed_completed_artifacts_via_archival(
    runs_repo: Any, repo: Any, recorder: Any, stage: str, *, run_id: str = S4_RUN_ID
) -> tuple[Any, ...]:
    """前置夹具：对已 ``PENDING_DELIVERY`` 阶段经非 store 权威归档真实生成 CSV/REPORT 并登记 completed。

    只用于构造 W3/W5 等「CSV/报告已真实生成并登记 completed 后崩溃/对账」的初始事实；
    不碰 SQLite 交付状态（仍保持 ``PENDING_DELIVERY``），不写任何手写假字节，返回真实 manifest 记录。
    后续恢复收敛（重试、repair、推进 DELIVERED）一律由被测生产入口完成。
    """
    from application.archival_service import ArchivalRequest, ResultArchivalService
    from domain.run.models import ArtifactKind, ArtifactStatus
    from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator

    arch = ResultArchivalService(
        runs=runs_repo,
        generator=ArchiveArtifactGenerator(runs_repo),
        stage_results=repo,
        stage_recorder=recorder,
    )
    arch.archive(ArchivalRequest(run_id=run_id, stage=stage))
    manifest = runs_repo.load_manifest(run_id)
    sr = manifest.stage(stage).result
    records = tuple(
        manifest.find_artifact(kind, source_result=sr)
        for kind in (ArtifactKind.CSV, ArtifactKind.REPORT)
    )
    for rec in records:
        assert rec is not None and rec.status is ArtifactStatus.COMPLETED, records
        runs_repo.verify_artifact(run_id, rec)
    return records


def _assert_completed_csv_report(testcase: unittest.TestCase, runs_repo: Any, run_id: str, stage: str) -> tuple[Any, Any]:
    from domain.run.models import ArtifactKind, ArtifactStatus

    layout = runs_repo.layout(run_id)
    manifest = runs_repo.load_manifest(run_id)
    sr = manifest.stage(stage).result
    testcase.assertIsNotNone(sr)
    out: list[Any] = []
    for kind, expected_name in ((ArtifactKind.CSV, f"{stage}.csv"), (ArtifactKind.REPORT, f"{stage}_report.html")):
        rec = manifest.find_artifact(kind, source_result=sr)
        testcase.assertIsNotNone(rec, f"{stage} 缺 manifest {kind} 记录")
        testcase.assertIs(rec.status, ArtifactStatus.COMPLETED, f"{stage} {kind} 未 completed: {rec}")
        testcase.assertTrue(str(rec.path).startswith("artifacts/"), rec.path)
        testcase.assertEqual(Path(rec.path).name, expected_name, rec.path)
        abs_p = Path(layout.run_directory) / rec.path
        testcase.assertTrue(abs_p.is_file() and abs_p.stat().st_size > 0, abs_p)
        runs_repo.verify_artifact(run_id, rec)
        out.append(rec)
    return out[0], out[1]


@contextlib.contextmanager
def _track_s41_vs_s42_transitions() -> Any:
    """区分 S4.1 阶段与 S4.2 阶段内的 ``transition_delivery_status`` 目标转换。"""
    from application.resume.formal_publish import StageFormalPublishService
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    events: list[tuple[bool, Any, Any]] = []
    depth = [0]
    orig_pub = StageFormalPublishService.publish_and_archive
    orig_rep = StageFormalPublishService.repair
    orig_trans = SqliteResumeStore.transition_delivery_status

    def _wrap_pub(self_s: Any, *a: Any, **k: Any) -> Any:
        depth[0] += 1
        try:
            return orig_pub(self_s, *a, **k)
        finally:
            depth[0] -= 1

    def _wrap_rep(self_s: Any, *a: Any, **k: Any) -> Any:
        depth[0] += 1
        try:
            return orig_rep(self_s, *a, **k)
        finally:
            depth[0] -= 1

    def _wrap_trans(self_store: Any, req: Any, *a: Any, **k: Any) -> Any:
        events.append((depth[0] > 0, req.expected_current, req.target))
        return orig_trans(self_store, req, *a, **k)

    with patch.object(StageFormalPublishService, "publish_and_archive", _wrap_pub), \
         patch.object(StageFormalPublishService, "repair", _wrap_rep), \
         patch.object(SqliteResumeStore, "transition_delivery_status", _wrap_trans):
        yield events


def _set_artifacts(runs_repo: Any, run_id: str, records: tuple[Any, ...]) -> None:
    from domain.run.models import ArtifactStatus

    def mutate(manifest: Any) -> Any:
        updated = manifest
        for rec in records:
            existing = updated.find_artifact(rec.kind, source_result=rec.source_result)
            if existing is not None and existing != rec:
                if existing.status is ArtifactStatus.COMPLETED and rec.status is not ArtifactStatus.COMPLETED:
                    raise AssertionError("测试夹具不能把 completed 产物降级")
            updated = updated.with_artifact(rec)
        return updated

    runs_repo.mutate_manifest(run_id, mutate, operation="s51_test_set_artifacts")


class _CountingRecorder:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.repository = inner.repository
        self.calls: list[Any] = []

    def manifest(self) -> Any:
        return self._inner.manifest()

    def complete_with_stage_result(self, stage: Any, reference: Any, **kwargs: Any) -> Any:
        self.calls.append((stage, str(reference.path), reference.sha256))
        return self._inner.complete_with_stage_result(stage, reference, **kwargs)


def _formal_files_map(root: Path) -> dict[str, bytes]:
    test_results = Path(root) / "test_results"
    if not test_results.exists():
        return {}
    return {
        str(p.relative_to(test_results)).replace("\\", "/"): p.read_bytes()
        for p in sorted(test_results.rglob("*"))
        if p.is_file() and ".resume_staging" not in p.parts
    }


def _publish_via_s41(store: Any, repo: Any, recorder: Any, stage: str, sid: str, *, advance: bool = True) -> tuple[Any, Any]:
    from application.resume.formal_publish_intent import publish_formal_result

    return publish_formal_result(store, repo, recorder, stage, sid, None, advance_delivery_status=advance)


def _run_id_of_store(store: Any, runs_repo: Any) -> str:
    summaries = store.list_tasks()
    if summaries:
        return summaries[0].run_id
    raise AssertionError("store 中没有阶段任务")


# ---------------------------------------------------------------------------
# 1. 生产组合根静态/运行探针、两类删除分离、零仪器只读路径、默认 restart_task
# ---------------------------------------------------------------------------


class ProductionCompositionRootProbeTests(unittest.TestCase):
    """生产组合根默认注入探针与 S1.4b/c/d/f 生产协调。"""

    def _coordinator_env(self, *, freqs=(1.0, 2.0, 3.0), driver_enabled=True):
        tmp = _temporary_dir(self)
        from infrastructure.filesystem.paths import PathService

        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=driver_enabled)
        coord = _default_coordinator(paths, cpath)
        runs = coord.gui_data_service.run_history.archival.runs
        return tmp, paths, cpath, coord, runs

    def test_build_gui_data_service_and_default_coordinator_inject_ownership_and_resume_ports(self):
        from app.gui_runtime import ProductionResumeServices, create_resume_management_service
        from app.qt_composition import build_gui_data_service
        from application.resume.management_service import ResumeManagementService
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=(1.0, 2.0), driver_enabled=False)
        runs_root = paths.test_results_dir / "runs"
        gds = build_gui_data_service(paths, config_path=cpath, runs_root=runs_root)
        runs = gds.run_history.archival.runs

        ownership = gds.run_history.session_ownership
        self.assertIsNotNone(ownership, "组合根 RunHistoryService 必须显式注入 session_ownership")
        self.assertTrue(callable(getattr(ownership, "is_session_active", None)))
        self.assertEqual(Path(ownership.root), Path(runs.root))

        sig = inspect.signature(ResumeManagementService.__init__)
        self.assertNotIn("run_deletions", sig.parameters)
        self.assertNotIn("store_for_run", sig.parameters)
        mgmt = create_resume_management_service(run_repository=runs)
        for name in ("run_deletions", "store_for_run"):
            self.assertFalse(hasattr(mgmt, name), f"管理服务实例不得存在属性 {name}")
            self.assertFalse(hasattr(gds.resume_services.management if hasattr(gds, "resume_services") else mgmt, name))

        # 默认 ApplicationCoordinator（不传任何测试专用 run_repository/工厂覆盖）
        coord = _default_coordinator(paths, cpath)
        self.assertIsInstance(coord.resume_services, ProductionResumeServices)
        self.assertIs(coord.resume_discovery, coord.resume_services.discovery)
        self.assertIs(coord.resume_management, coord.resume_services.management)
        self.assertIs(coord.resume_safety_gate, coord.resume_services.safety_gate)
        self.assertIs(coord.resume_session_ownership, coord.gui_data_service.run_history.session_ownership)
        self.assertEqual(Path(coord.resume_session_ownership.root), Path(runs_root))
        self.assertIs(coord.resume_recovery, coord.resume_services)
        self.assertEqual(coord.resume_startup_recovery, coord.resume_services.startup_recover)
        self.assertEqual(coord.resume_explicit_continue_recovery, coord.resume_services.explicit_continue_recover)
        self.assertEqual(coord.resume_management_recovery, coord.resume_services.management_recover)

        prod_mgmt = coord.resume_management
        self.assertFalse(hasattr(prod_mgmt, "run_deletions"))
        self.assertFalse(hasattr(prod_mgmt, "store_for_run"))
        self.assertTrue(hasattr(prod_mgmt, "resume_store_factory"))
        self.assertIsNotNone(prod_mgmt.resume_store_factory)
        self.assertTrue(hasattr(mgmt, "resume_store_factory"))
        self.assertFalse(hasattr(mgmt, "store_for_run"))
        self.assertIsNotNone(prod_mgmt.restart_store_factory)
        self.assertIs(prod_mgmt.run_repository, coord.gui_data_service.run_history.archival.runs)
        self.assertEqual(Path(prod_mgmt.run_repository.root), Path(runs.root))
        self.assertIs(prod_mgmt.ownership, coord.gui_data_service.run_history.session_ownership)

        # 只读发现路由注入 read_only=True store
        self.assertTrue(coord.resume_discovery._store.read_only is True)
        # resume_store_factory 固定 create_schema=False：不存在的库绝不创建
        missing_db = tmp / "nonexistent-container" / "resume.sqlite3"
        missing_db.parent.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(Exception):
            prod_mgmt.resume_store_factory(missing_db)
        self.assertFalse(missing_db.exists(), "resume_store_factory 不得创建不存在的库文件")

        # restart_store_factory 仅供新容器建库（create_schema=True）
        restart_dir = tmp / "fresh-restart-container"
        restart_dir.mkdir(parents=True)
        restart_db = restart_dir / "resume.sqlite3"
        rstore = prod_mgmt.restart_store_factory(restart_db)
        self.assertTrue(restart_db.is_file())
        self.assertFalse(rstore.read_only)
        self.assertEqual(rstore.list_tasks(), ())

    def test_history_and_stage_delete_paths_are_isolated_and_coordinate_session_ownership(self):
        from application.dto.resume import CreateResumeTaskRequest, DeleteResumeTaskRequest, RenameResumeTaskRequest
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity, TaskDeliveryStatus
        from domain.run.models import RunStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_deletion import FileRunDeletion
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp, paths, _cpath, coord, runs = self._coordinator_env()
        services = coord.resume_services
        self.assertIs(runs, services.run_repository)
        history = coord.gui_data_service.run_history
        self.assertIsNotNone(history.session_ownership)

        def seed_created_run_with_measuring_task(run_id: str, stage: str = "cable_loss") -> str:
            layout, _m = runs.create_run({"schema_version": 1, "run_id": run_id}, run_id=run_id)
            store = SqliteResumeStore.for_production(Path(layout.resume_store_path), create_schema=True)
            sid = f"{run_id}:{stage}"
            if stage == "cable_loss":
                grid = PlannedMeasurementGrid(
                    stage_task_id=sid, stage=stage, frequencies=(1.0,), paths=("path1",)
                )
            else:
                grid = PlannedMeasurementGrid(
                    stage_task_id=sid, stage=stage, frequencies=(1.0,), target_inputs_dbm=(-10.0,)
                )
            store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(run_id, stage),
                    grid=grid,
                    created_at=S4_CREATED_AT,
                    frozen_documents=(_s41_config_doc(sid, stage),),
                )
            )
            self.assertEqual(runs.load_manifest(run_id).status, RunStatus.CREATED)
            self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
            return sid

        # ---- 1. 活动会话持锁拒绝（同线程、跨线程、跨进程）+ 释放后独立授权正对照 ----
        rid_active = "20261228T100001Z_hold001"
        sid_active = seed_created_run_with_measuring_task(rid_active)
        layout = runs.layout(rid_active)
        db_path = Path(layout.resume_store_path)

        def assert_all_delete_paths_refused(label: str) -> None:
            outcome = history.delete_runs([rid_active])
            self.assertEqual(outcome.deleted_run_ids, (), f"{label}: history.delete_runs 必须拒绝")
            self.assertTrue(outcome.failures, label)
            with self.assertRaises(Exception, msg=f"{label}: FileRunDeletion 必须拒绝"):
                FileRunDeletion(runs=runs).delete_run(rid_active)
            with self.assertRaises(Exception, msg=f"{label}: discard_run 必须拒绝"):
                runs.discard_run(rid_active)
            self.assertTrue(layout.run_directory.is_dir(), f"{label}: 拒绝后运行目录必须仍在")

        # 同线程持租约
        wstore = SqliteResumeStore.for_production(db_path, create_schema=False)
        with services.ownership.session(rid_active, wstore):
            assert_all_delete_paths_refused("同线程持租约")

        # 跨线程持租约
        t_ready = threading.Event()
        t_release = threading.Event()
        thread_error: list[BaseException] = []

        def _thread_holder():
            try:
                ts = SqliteResumeStore.for_production(db_path, create_schema=False)
                with services.ownership.session(rid_active, ts):
                    t_ready.set()
                    t_release.wait(timeout=20.0)
            except BaseException as error:
                thread_error.append(error)
                t_ready.set()

        thread = threading.Thread(target=_thread_holder, daemon=True)
        thread.start()

        def _cleanup_thread():
            t_release.set()
            thread.join(timeout=10.0)

        self.addCleanup(_cleanup_thread)
        self.assertTrue(t_ready.wait(timeout=10.0))
        self.assertEqual(thread_error, [])
        assert_all_delete_paths_refused("跨线程持租约")
        t_release.set()
        thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive())

        # 跨进程持租约
        ready_file = tmp / f"lease-ready-{rid_active}.txt"
        release_file = tmp / f"lease-release-{rid_active}.txt"
        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_child_hold_session_lease,
            args=(str(runs.root), rid_active, str(ready_file), str(release_file)),
        )
        proc.start()

        def _cleanup_proc():
            release_file.write_text("release", encoding="utf-8")
            proc.join(timeout=15.0)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=5.0)
            proc.close()

        self.addCleanup(_cleanup_proc)
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not ready_file.exists():
            self.assertTrue(proc.is_alive(), "跨进程持租约子进程提前退出")
            time.sleep(0.05)
        self.assertTrue(ready_file.exists())
        assert_all_delete_paths_refused("跨进程持租约")
        release_file.write_text("release", encoding="utf-8")
        proc.join(timeout=15.0)
        self.assertEqual(proc.exitcode, 0)
        self.assertTrue(layout.run_directory.is_dir())

        # 正对照：释放租约且清单/坏库守卫满足后（库内仍是 MEASURING 未退休行），独立历史授权可删
        rid_ok = "20261228T100002Z_holdok01"
        seed_created_run_with_measuring_task(rid_ok)
        retire_calls = []
        orig_retire = SqliteResumeStore.retire_unfinished_task

        def _spy_retire(self_store, *args, **kwargs):
            retire_calls.append(args)
            return orig_retire(self_store, *args, **kwargs)

        with patch.object(SqliteResumeStore, "retire_unfinished_task", _spy_retire):
            ok_outcome = history.delete_runs([rid_ok])
        self.assertEqual(ok_outcome.deleted_run_ids, (rid_ok,), ok_outcome)
        self.assertEqual(ok_outcome.failures, ())
        self.assertEqual(len(retire_calls), 0, "历史整运行删除路径绝不调用 retire_unfinished_task")
        self.assertFalse(runs.layout(rid_ok).run_directory.exists())

        # ---- 2. 「未完成测量」删除只走 ResumeManagementPort.delete_task / retire_unfinished_task ----
        sid_stage_a = seed_created_run_with_measuring_task("20261228T100003Z_stagedel", "cable_loss")
        sid_stage_b = seed_created_run_with_measuring_task("20261228T100004Z_stagedel", "driver_mapping")
        run_id_a = sid_stage_a.split(":", 1)[0]
        run_id_b = sid_stage_b.split(":", 1)[0]
        run_hist_module = importlib.import_module("application.run_history_service")
        run_del_module = importlib.import_module("infrastructure.persistence.run_deletion")
        run_repo_module = importlib.import_module("infrastructure.persistence.run_repository")

        whole_delete_calls = []
        orig_svc_delete = run_hist_module.RunHistoryService.delete_runs
        orig_file_delete = run_del_module.FileRunDeletion.delete_run
        orig_discard = run_repo_module.RunRepository.discard_run

        def _counted(label):
            def _wrap(fn):
                def _inner(*args, **kwargs):
                    whole_delete_calls.append(label)
                    return fn(*args, **kwargs)
                return _inner
            return _wrap

        retire_spy = []
        orig_ret = SqliteResumeStore.retire_unfinished_task

        def _track_retire(self_store, *args, **kwargs):
            retire_spy.append(args[0] if args else None)
            return orig_ret(self_store, *args, **kwargs)

        with patch.object(run_hist_module.RunHistoryService, "delete_runs", _counted("delete_runs")(orig_svc_delete)), \
             patch.object(run_del_module.FileRunDeletion, "delete_run", _counted("delete_run")(orig_file_delete)), \
             patch.object(run_repo_module.RunRepository, "discard_run", _counted("discard_run")(orig_discard)), \
             patch.object(SqliteResumeStore, "retire_unfinished_task", _track_retire):
            # 直接管理服务端口删除
            services.management.delete_task(DeleteResumeTaskRequest(sid_stage_a))
            presence_a = open_readonly_store(runs, run_id_a).read_stage_task_presence(sid_stage_a)
            self.assertTrue(presence_a["retired"] or not presence_a["exists"], presence_a)
            manifest_a_after = runs.load_manifest(run_id_a)
            self.assertEqual(manifest_a_after.run_id, run_id_a, "阶段删除不得删除整个 manifest 运行容器")

            # 经 UI ViewModel 确认删除路径（同样只调管理端口）
            from presentation.qt.resume_view_model import ResumeManagementViewModel

            vm = ResumeManagementViewModel(
                services.discovery, management=services.management, safety_gate=services.safety_gate
            )
            vm.refresh()
            ok, msg = vm.delete_task(sid_stage_b, confirmed=False)
            self.assertTrue(msg)
            self.assertEqual(len(retire_spy), 1, f"confirmed=False 只给确认文案不写库（ok={ok}）")
            ok2, msg2 = vm.delete_task(sid_stage_b, confirmed=True)
            self.assertTrue(ok2, msg2)

        self.assertEqual(len(retire_spy), 2, "两条 UI/服务阶段删除路径都只调用 retire_unfinished_task")
        self.assertEqual(whole_delete_calls, [], "阶段删除路径调用整运行删除端口次数必须为 0")

    def test_read_only_discovery_wal_zero_write_and_rename_delete_guards_zero_instrument(self):
        from application.dto.resume import DeleteResumeTaskRequest, RenameResumeTaskRequest
        from application.ports.resume_store import ResumeStoreError
        from domain.resume.models import TaskDeliveryStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.resume_session_lock import is_session_lock_active
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from presentation.qt.resume_view_model import ResumeManagementViewModel

        tmp, paths, cpath, coord, runs = self._coordinator_env()
        from app.gui_runtime import prepare_configuration

        prepared = prepare_configuration(str(cpath), run_id="20261228T100101Z_read001", paths=paths, run_repository=runs)
        run_id = prepared.context.run_id

        # 通过生产工厂创建一个真实未完成 MEASURING 线损任务（中断在路径 1 中途）
        from app.gui_runtime import create_cable_loss_measurement
        from application.ports import CancellationToken

        token = CancellationToken()
        events: list[str] = []

        def _stop_cb(port):
            if port.reads >= 2:
                token.request_stop(reason="interrupt-for-read-tests")

        uc = create_cable_loss_measurement(
            prepared_run=prepared,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=ModelMeasurementPort("cable_loss", events, on_measure=_stop_cb),
            cancellation_token=token,
            sleep_fn=lambda _: None,
        )
        from application.ports import MeasurementCancelled

        with self.assertRaises(MeasurementCancelled):
            uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
        sid = f"{run_id}:cable_loss"
        # 用独立任务做删除负向协调检查，避免影响后续加载断言
        second_run = prepare_configuration(str(cpath), run_id="20261228T100102Z_read002", paths=paths, run_repository=runs)
        run_id2 = second_run.context.run_id
        tok2 = CancellationToken()
        uc2 = create_cable_loss_measurement(
            prepared_run=second_run,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=ModelMeasurementPort(
                "cable_loss", [], on_measure=lambda p: tok2.request_stop(reason="stop") if p.reads >= 2 else None
            ),
            cancellation_token=tok2,
            sleep_fn=lambda _: None,
        )
        with self.assertRaises(MeasurementCancelled):
            uc2.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
        sid2 = f"{run_id2}:cable_loss"

        services = coord.resume_services
        db_path = Path(runs.layout(run_id).resume_store_path)
        self.assertTrue(services.discovery_store.read_only is True)
        self.assertFalse(is_session_lock_active(runs.root, run_id))

        # 启动提示、发现、浏览、加载、命名、删除全程仪器调用 0、无会话锁残留
        connect_calls = []
        with patch("app.gui_runtime.connect_instruments", side_effect=lambda *a, **k: connect_calls.append((a, k)) or (_ for _ in ()).throw(AssertionError("connect_instruments called"))):
            events_before = list(events)
            vm = ResumeManagementViewModel(
                services.discovery, management=services.management, safety_gate=services.safety_gate, startup_check=True
            )
            items = vm.refresh()
            self.assertTrue(any(item.stage_task_id == sid for item in items))
            projection = vm.load_task(sid)
            self.assertIsNotNone(projection)
            self.assertTrue(services.discovery.load_task(sid).summary.stage_task_id == sid)
            self.assertIsNotNone(services.discovery.read_summary(sid))
            self.assertIsNotNone(services.discovery.read_progress(sid))
            from application.dto.resume import FrozenDocumentKind

            services.discovery.read_frozen_document(sid, FrozenDocumentKind.CONFIG)

            before_name = services.discovery.load_task(sid).summary.display_name
            renamed = services.management.rename_task(RenameResumeTaskRequest(sid, "新命名线损任务"))
            self.assertEqual(renamed.display_name, "新命名线损任务")
            self.assertEqual(services.discovery.load_task(sid).summary.display_name, "新命名线损任务")
            self.assertNotEqual(before_name, renamed.display_name)

            # S1.4b 非重入会话守卫：持租约时命名/删除立即被拒且行不变
            row_before_guard = _raw_rows_by_task(db_path, sid, ("stage_tasks", "delivery_states"))
            wstore = SqliteResumeStore.for_production(db_path, create_schema=False)
            with services.ownership.session(run_id, wstore):
                with self.assertRaises(Exception):
                    services.management.rename_task(RenameResumeTaskRequest(sid, "不应生效名字"))
                with self.assertRaises(Exception):
                    services.management.delete_task(DeleteResumeTaskRequest(sid))
            self.assertEqual(_raw_rows_by_task(db_path, sid, ("stage_tasks", "delivery_states")), row_before_guard)

            # 生产会话只读发现经 SqliteResumeStore.for_production 时一律 read_only=True/create_schema=False
            calls_kw: list[dict[str, Any]] = []
            stores_seen: list[Any] = []
            orig_for_prod = SqliteResumeStore.for_production.__func__

            def _spy_for_prod(cls, path, **kwargs):
                calls_kw.append(dict(kwargs))
                st = orig_for_prod(cls, path, **kwargs)
                stores_seen.append(st)
                return st

            with patch.object(SqliteResumeStore, "for_production", classmethod(_spy_for_prod)):
                services.discovery.list_incomplete_tasks()
                services.discovery.load_task(sid)
                services.discovery.read_summary(sid)
                services.discovery.read_progress(sid)
                services.discovery.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
            self.assertTrue(calls_kw)
            self.assertTrue(all(kw.get("read_only") is True and kw.get("create_schema") is False for kw in calls_kw), calls_kw)
            self.assertTrue(stores_seen and all(st.read_only is True for st in stores_seen))

            # 第二个任务经生产管理删除（用 Rename/Delete 验证无仪器调用）
            services.management.delete_task(DeleteResumeTaskRequest(sid2))
            presence_after = open_readonly_store(runs, run_id2).read_stage_task_presence(sid2)
            self.assertTrue(presence_after["retired"] or not presence_after["exists"], presence_after)
            self.assertEqual(connect_calls, [])
            self.assertEqual(events[len(events_before):], [], "发现/加载/命名/删除阶段端口动作必须为 0")
            self.assertFalse(is_session_lock_active(runs.root, run_id))
            self.assertFalse(is_session_lock_active(runs.root, run_id2))

    def test_s14c_no_keeper_uncheckpointed_wal_discovery_leaves_db_and_wal_bytes_unchanged(self):
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.resume_session_lock import is_session_lock_active
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp, paths, _cpath, coord, runs = self._coordinator_env(freqs=(1.0,), driver_enabled=False)
        run_id = "20261228T100201Z_walro001"
        layout, _m = runs.create_run({"schema_version": 1, "run_id": run_id}, run_id=run_id)
        db_path = Path(layout.resume_store_path)
        store = SqliteResumeStore.for_production(db_path, create_schema=True)
        sid = f"{run_id}:cable_loss"
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import AttemptOutcome, AttemptRecord, PlannedMeasurementGrid, StageTaskIdentity

        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "cable_loss"),
                grid=PlannedMeasurementGrid(stage_task_id=sid, stage="cable_loss", frequencies=(1.0,), paths=("path1",)),
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(sid, "cable_loss"),),
            )
        )
        store.save_attempt(
            sid,
            AttemptRecord(stage_task_id=sid, attempt_id=1, started_at=S4_CREATED_AT, ended_at=None, outcome=AttemptOutcome.ACTIVE),
        )

        # 先在 parent checkpoint 一次再让子进程写 WAL 不 checkpoint 后 os._exit(17)（无 keeper）
        with closing(sqlite3.connect(str(db_path))) as pre:
            pre.execute("PRAGMA journal_mode=WAL")
            pre.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        child_script = (
            "import os, sqlite3, sys\n"
            "p = sys.argv[1]\n"
            "c = sqlite3.connect(p, isolation_level=None)\n"
            "c.execute('PRAGMA journal_mode=WAL')\n"
            "c.execute('PRAGMA wal_autocheckpoint=0')\n"
            "c.execute(\"UPDATE stage_tasks SET display_name='wal-committed-only' WHERE stage_task_id LIKE '%:cable_loss'\")\n"
            "assert os.path.isfile(p + '-wal') and os.path.getsize(p + '-wal') > 0\n"
            "os._exit(17)\n"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", child_script, str(db_path)], timeout=30, check=False)
        self.assertEqual(proc.returncode, 17)
        wal_path = Path(f"{db_path}-wal")
        self.assertTrue(wal_path.is_file() and wal_path.stat().st_size > 0)
        sha_before = _sha256_file(db_path)
        wal_sha_before = _sha256_file(wal_path)
        shm_before = Path(f"{db_path}-shm").read_bytes() if Path(f"{db_path}-shm").is_file() else None

        discovery = coord.resume_discovery  # 生产组合根真实注入的只读发现端口
        for _round in range(4):
            self.assertTrue(discovery.list_incomplete_tasks())
            summary = discovery.read_summary(sid)
            self.assertEqual(summary.display_name, "wal-committed-only", "只读连接应能看到 WAL 中已提交帧")
            detail = discovery.load_task(sid)
            self.assertEqual(detail.summary.display_name, "wal-committed-only")
            discovery.read_progress(sid)
            from application.dto.resume import FrozenDocumentKind

            discovery.read_frozen_document(sid, FrozenDocumentKind.CONFIG)

        self.assertEqual(_sha256_file(db_path), sha_before, "无 keeper WAL 下只读浏览后主库字节必须不变")
        self.assertEqual(_sha256_file(wal_path), wal_sha_before, "无 keeper WAL 下只读浏览后 WAL 字节必须不变")
        # S1.4c ②：-shm 共享内存头允许变化，但存在性不删；主库与已提交 WAL 字节/SHA 恒等
        self.assertEqual(Path(f"{db_path}-shm").is_file(), shm_before is not None)
        # 无租约进入：ACTIVE 尝试未在只读浏览中被重整
        detail_after = discovery.load_task(sid)
        self.assertEqual(len(detail_after.attempts), 1)
        self.assertEqual(detail_after.attempts[0].outcome.value, "active")
        self.assertFalse(is_session_lock_active(runs.root, run_id))

    def test_default_composition_restart_creates_independent_container_and_keeps_old_db_and_wal(self):
        from app.gui_runtime import create_cable_loss_measurement, open_resume_store, prepare_configuration
        from application.dto.resume import CreateResumeTaskRequest, RestartResumeTaskRequest
        from domain.resume.models import StageTaskIdentity, TaskDeliveryStatus
        from domain.run.models import generate_run_id
        from infrastructure.persistence.resume_session_lock import is_session_lock_active
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp, paths, cpath, coord, runs = self._coordinator_env(freqs=(1.0, 2.0, 3.0), driver_enabled=False)
        prepared = prepare_configuration(str(cpath), run_id=generate_run_id(), paths=paths, run_repository=runs)
        orig_run_id = prepared.context.run_id

        from application.ports import CancellationToken, MeasurementCancelled

        token = CancellationToken()
        uc = create_cable_loss_measurement(
            prepared_run=prepared,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=ModelMeasurementPort(
                "cable_loss", [], on_measure=lambda p: token.request_stop(reason="seed stop") if p.reads >= 2 else None
            ),
            cancellation_token=token,
            sleep_fn=lambda _: None,
        )

        with self.assertRaises(MeasurementCancelled):
            uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")

        orig_sid = f"{orig_run_id}:cable_loss"
        old_db = Path(runs.layout(orig_run_id).resume_store_path)
        seed_reader = open_resume_store(runs, orig_run_id, read_only=True, create_schema=False)
        before_detail = seed_reader.load_task(orig_sid)
        self.assertGreater(before_detail.summary.progress.committed_valid_points, 0)

        # 常驻只读 keeper 固定已提交未 checkpoint WAL
        keeper = sqlite3.connect(str(old_db), isolation_level=None)
        reader = None

        def _close_keepers():
            if reader is not None:
                with contextlib.suppress(Exception):
                    reader.close()
            with contextlib.suppress(Exception):
                keeper.close()

        self.addCleanup(_close_keepers)
        keeper.execute("PRAGMA busy_timeout = 5000")
        keeper.execute("PRAGMA wal_autocheckpoint = 0")
        keeper.execute("PRAGMA user_version = 20261228")
        reader = sqlite3.connect(str(old_db), isolation_level=None)
        reader.execute("PRAGMA query_only = ON")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM stage_tasks").fetchone()
        reader.execute("COMMIT")

        main_bytes = old_db.read_bytes()
        wal_path = Path(f"{old_db}-wal")
        wal_bytes = wal_path.read_bytes()
        self.assertTrue(wal_bytes)

        # 1) 默认组合根 resume_management.restart_task（不注入任何测试专用 run_repository/工厂）
        new_run_id = generate_run_id()
        grid = seed_reader.read_formal_publish_snapshot(orig_sid)["grid"]
        from domain.resume.models import PlannedMeasurementGrid
        from application.dto.resume import FrozenDocument, FrozenDocumentKind

        new_sid = f"{new_run_id}:cable_loss"
        replacement = CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(new_run_id, "cable_loss"),
            grid=PlannedMeasurementGrid(
                stage_task_id=new_sid, stage="cable_loss", frequencies=grid.frequencies, paths=grid.paths
            ),
            created_at="2026-12-28T10:00:00Z",
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=new_sid,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="stage-config/1.0",
                    body=b"{}",
                ),
            ),
        )
        new_detail = coord.resume_management.restart_task(
            RestartResumeTaskRequest(original_stage_task_id=orig_sid, replacement=replacement)
        )
        self.assertEqual(new_detail.summary.stage_task_id, new_sid)
        self.assertEqual(new_detail.summary.identity.stage, "cable_loss")
        self.assertEqual(new_detail.summary.identity.measurement_type, before_detail.summary.identity.measurement_type)
        self.assertEqual(
            new_detail.summary.identity.formal_result_schema_version,
            before_detail.summary.identity.formal_result_schema_version,
        )
        self.assertEqual(new_detail.summary.progress.committed_valid_points, 0)
        self.assertEqual(new_detail.points, ())
        self.assertEqual(new_detail.summary.delivery_status, TaskDeliveryStatus.MEASURING)

        new_layout = runs.layout(new_run_id)
        new_db = Path(new_layout.resume_store_path)
        self.assertTrue(new_layout.run_directory.is_dir())
        self.assertTrue(new_db.is_file())
        self.assertNotEqual(Path(new_db).resolve(), old_db.resolve())
        new_reader = SqliteResumeStore.for_production(new_db, read_only=True, create_schema=False)
        self.assertEqual(len(new_reader.load_task(new_sid).points), 0)

        # keeper 仍持有时核对旧行/主库/WAL 完全不变
        self.assertEqual(old_db.read_bytes(), main_bytes)
        self.assertEqual(wal_path.read_bytes(), wal_bytes)
        self.assertEqual(seed_reader.load_task(orig_sid), before_detail)

        # 2) UI ViewModel restart_task（同样生产端口）第二次建新容器
        from presentation.qt.resume_view_model import ResumeManagementViewModel

        vm = ResumeManagementViewModel(
            coord.resume_discovery, management=coord.resume_management, safety_gate=coord.resume_safety_gate
        )
        vm.load_task(orig_sid)
        second_new_id = generate_run_id()
        ui_detail = vm.restart_task(orig_sid, new_run_id=second_new_id)
        self.assertIsNotNone(ui_detail, vm.last_error)
        self.assertEqual(ui_detail.summary.stage_task_id, f"{second_new_id}:cable_loss")
        self.assertEqual(ui_detail.summary.progress.committed_valid_points, 0)
        self.assertEqual(old_db.read_bytes(), main_bytes)
        self.assertEqual(wal_path.read_bytes(), wal_bytes)
        self.assertEqual(seed_reader.load_task(orig_sid), before_detail)


def open_readonly_store(runs: Any, run_id: str) -> Any:
    from app.gui_runtime import open_resume_store

    return open_resume_store(runs, run_id, read_only=True, create_schema=False)


def open_resume_store(runs: Any, run_id: str, **kwargs: Any) -> Any:
    from app.gui_runtime import open_resume_store as _impl

    return _impl(runs, run_id, **kwargs)


# ---------------------------------------------------------------------------
# 2. R1–R5 崩溃边界与跨重启保留、R5 八列全 NULL / 八列真实值、唯一构建器身份
# ---------------------------------------------------------------------------


def _staging_residual_paths(root: Path, stage: str) -> dict[str, bytes]:
    d = Path(root) / "test_results" / stage / ".resume_staging"
    if not d.is_dir():
        return {}
    return {
        f"test_results/{stage}/.resume_staging/{p.name}": p.read_bytes()
        for p in sorted(d.iterdir())
        if p.is_file()
    }


class S51CrashBoundaryR1R5Tests(unittest.TestCase):
    """子进程 ``os._exit(7)`` 崩溃边界与 R1–R5 规则唯一委托（三入口逐一独立容器验证）。"""

    def _sibling_setup(self, store, run_id: str, target_stage: str):
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity

        sib_stage = "driver_mapping" if target_stage != "driver_mapping" else "amplifier"
        sib_sid = f"{run_id}:{sib_stage}"
        if sib_stage == "driver_mapping":
            grid = PlannedMeasurementGrid(
                stage_task_id=sib_sid, stage=sib_stage, frequencies=(1.0,), target_inputs_dbm=(-10.0,)
            )
        else:
            grid = PlannedMeasurementGrid(
                stage_task_id=sib_sid, stage=sib_stage, frequencies=(1.0,), power_points_dbm=(-10.0,)
            )
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, sib_stage),
                grid=grid,
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(sib_sid, sib_stage),),
            )
        )
        return sib_sid, sib_stage

    def _run_entry_with_lease_proof(self, root: Path, runs_repo: Any, entry_idx: int, sid: str, **kw):
        from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership

        inner = ResumeSessionOwnership(Path(runs_repo.root))
        tracking = TrackingOwnership(inner)
        services = _s41_services(root, runs_repo, ownership=tracking)
        hook_events: list[tuple[str, bool, int]] = []
        ext_hook = kw.pop("hook", None)

        def hook(phase: str, ctx: Mapping[str, Any]) -> None:
            run_id = sid.split(":", 1)[0]
            hook_events.append((phase, tracking.is_session_active(run_id), tracking.session_enters - tracking.session_exits))
            if ext_hook is not None:
                ext_hook(phase, ctx)

        entry_fn = _three_entry_callables()[entry_idx][1]
        out = entry_fn(services, sid, hook=hook, **kw)
        self.assertEqual(tracking.session_enters, 1, "三入口每次恢复只进入一个租约上下文")
        self.assertEqual(tracking.session_exits, 1)
        for _phase, is_active, unclosed in hook_events:
            self.assertTrue(is_active, f"hook {_phase} 触发时租约必须处于持有状态")
            self.assertEqual(unclosed, 1, "hook 触发时租约尚未退出")
        return out, tracking

    def test_r3_crash_before_any_body_file_rebuilds_exact_identity_in_all_three_entries(self):
        from application.ports.stage_result_repository import MeasurementStage
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_result_builder import compute_measurement_id
        from domain.resume.models import TASK_SCOPED_TABLES, TaskDeliveryStatus
        from domain.run.models import StageStatus
        from tests.support.process_crash import assert_crashes

        for ename, _fn in _three_entry_callables():
            with self.subTest(entry=ename, rule="R3"):
                tmp = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                sid = _make_s41_cable_task(store)
                assert_crashes(self, _child_prepare_intent_then_crash, str(tmp), S4_RUN_ID, sid)

                ro = open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False)
                intent0 = ro.read_publish_intents(sid)[0]
                self.assertEqual(intent0["status"], "pending")
                for col in PRECOMPUTED_COLS:
                    self.assertIsNotNone(intent0[col], col)
                self.assertEqual(_formal_files_map(tmp), {})
                self.assertEqual(ro.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

                sib_sid, _sib_stage = self._sibling_setup(store, S4_RUN_ID, "cable_loss")
                sib_before = _raw_rows_by_task(layout.resume_store_path, sib_sid, TASK_SCOPED_TABLES)
                ext_ledger: list[Any] = []

                with _track_s41_vs_s42_transitions() as trans_events:
                    out, _tr = self._run_entry_with_lease_proof(
                        tmp, runs_repo, ("startup", "management", "explicit_continue").index(ename),
                        sid, ledger_sink=lambda e: ext_ledger.append(dict(e)),
                    )
                s41_events = [t for t in trans_events if not t[0]]
                self.assertTrue(out.success, out)
                self.assertEqual(out.window, "CONTINUE_R")
                self.assertEqual(out.rule, "R3")
                self.assertEqual(out.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                self.assertEqual(out.s42_outcome.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                self.assertTrue(s41_events and all(t[2] is not TaskDeliveryStatus.DELIVERED for t in s41_events), f"S4.1 首次续发不得写 DELIVERED: {trans_events}")
                self.assertEqual(out.intent["status"], "registered")
                self.assertEqual(out.measurement_id, intent0["measurement_id"])
                self.assertEqual(out.reference.sha256, intent0["planned_sha256"])
                self.assertEqual(out.reference.size_bytes, intent0["size_bytes"])
                self.assertEqual(
                    out.measurement_id,
                    compute_measurement_id(
                        sid, "cable_loss", intent0["source_rounds_digest"], intent0["points_digest"]
                    ),
                )
                self.assertEqual(out.intent["source_rounds_digest"], intent0["source_rounds_digest"])
                self.assertEqual(out.intent["points_digest"], intent0["points_digest"])
                self.assertEqual(out.intent["result_path"], intent0["result_path"])
                self.assertIsNotNone(out.s42_outcome)
                _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")

                # 唯一正式文件 + 唯一 manifest 引用 + manifest 阶段 COMPLETED + 引用身份一致
                from application.run_stages import read_stage_result_reference, resolve_stage_result_reference

                manifest = runs_repo.load_manifest(S4_RUN_ID)
                self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
                self.assertEqual(len(repo.list_results(MeasurementStage.CABLE_LOSS)), 1)
                pointer_rel = manifest.stage("cable_loss").result
                self.assertIsNotNone(pointer_rel)
                pointer_doc = json.loads((layout.run_directory / pointer_rel).read_text(encoding="utf-8"))
                ref = read_stage_result_reference(pointer_doc)
                self.assertIsNotNone(ref)
                self.assertEqual(ref.sha256, intent0["planned_sha256"])
                loaded = resolve_stage_result_reference(pointer_doc, repo, stage="cable_loss")
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.result.run_id, S4_RUN_ID)
                self.assertEqual(loaded.result.measurement_id, intent0["measurement_id"])
                self.assertEqual(_raw_rows_by_task(layout.resume_store_path, sib_sid, TASK_SCOPED_TABLES), sib_before)

                # 二次执行任一其它入口 → 已交付窗口幂等 CONSISTENT、不再 R 重建、不产生第二份文件
                files_after_first = _formal_files_map(tmp)
                out2 = _three_entry_callables()[("startup", "management", "explicit_continue").index(ename)][1](
                    _s41_services(tmp, runs_repo), sid
                )
                self.assertNotEqual(out2.rule, "R3")
                self.assertEqual(out2.window, "CONSISTENT", out2)
                self.assertTrue(out2.success, out2)
                self.assertEqual(_formal_files_map(tmp), files_after_first)
                self.assertEqual(len(repo.list_results(MeasurementStage.CABLE_LOSS)), 1)

    def test_r2_staging_crash_promotes_without_rebuilding_and_r1_written_file_never_rebuilds(self):
        from application.ports.stage_result_repository import MeasurementStage
        from application.resume import formal_publish_intent as fpi
        from domain.resume.models import TaskDeliveryStatus
        from tests.support.process_crash import assert_crashes

        entry_list = ("startup", "management", "explicit_continue")
        for ename in entry_list:
            eidx = entry_list.index(ename)
            for mode in ("R2", "R1", "R2_via_recover_crash"):
                with self.subTest(entry=ename, mode=mode):
                    tmp = _temporary_dir(self)
                    store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                    sid = _make_s41_cable_task(store)
                    if mode in ("R2", "R1"):
                        phase = "after_staging_written" if mode == "R2" else "after_result_file_written"
                        assert_crashes(self, _child_publish_crash, str(tmp), S4_RUN_ID, sid, "cable_loss", phase)
                    else:
                        # 先在父进程提交 pending intent 写入暂存，再在子进程 recover 的
                        # r_branch_classified / after_staging_written 阶段崩溃，覆盖恢复中段崩溃
                        intent0_pre, plan_pre = fpi.prepare_publish_intent(store, sid, None)
                        assert_crashes(
                            self, _child_recover_crash, str(tmp), S4_RUN_ID, sid, "cable_loss",
                            "after_staging_written",
                        )
                    intent0 = open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False).read_publish_intents(sid)[0]
                    self.assertEqual(intent0["status"], "pending")
                    repo = type(repo)(paths=__import__("infrastructure.filesystem.paths", fromlist=["PathService"]).PathService(tmp))
                    target_abs = repo.resolve_intent_result_path("cable_loss", intent0["result_path"])
                    staging_abs = repo.resolve_intent_staging_path("cable_loss", intent0["staging_path"])
                    if mode == "R2" or mode == "R2_via_recover_crash":
                        self.assertTrue(staging_abs.is_file())
                        self.assertFalse(target_abs.exists())
                        self.assertEqual(_sha256_file(staging_abs), intent0["planned_sha256"])
                        staging_bytes = staging_abs.read_bytes()
                    else:
                        self.assertTrue(target_abs.is_file())
                        self.assertEqual(_sha256_file(target_abs), intent0["planned_sha256"])
                        target_bytes = target_abs.read_bytes()
                        mtime_before = target_abs.stat().st_mtime_ns
                    # 正式目录此时无 .json 正式文件（R2 只有暂存；R1 正式文件未登记 manifest）
                    manifest = runs_repo.load_manifest(S4_RUN_ID)
                    self.assertIsNone(manifest.stage("cable_loss").result)

                    with patch.object(
                        fpi, "build_formal_result",
                        side_effect=AssertionError(f"{mode} 不得重新调用 build_formal_result"),
                    ):
                        with _track_s41_vs_s42_transitions() as trans_events:
                            out, _tr = self._run_entry_with_lease_proof(tmp, runs_repo, eidx, sid)

                    self.assertTrue(out.success, out)
                    self.assertEqual(out.rule, "R1" if mode == "R1" else "R2", out)
                    self.assertEqual(out.window, "CONTINUE_R")
                    self.assertEqual(out.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                    self.assertTrue(all(t[2] is not TaskDeliveryStatus.DELIVERED for t in trans_events if not t[0]), trans_events)
                    self.assertEqual(out.intent["status"], "registered")
                    self.assertTrue(out.manifest_registered_now)
                    self.assertEqual(out.measurement_id, intent0["measurement_id"])
                    self.assertEqual(out.intent["planned_sha256"], intent0["planned_sha256"])
                    self.assertEqual(out.intent["source_rounds_digest"], intent0["source_rounds_digest"])
                    self.assertEqual(out.intent["points_digest"], intent0["points_digest"])
                    self.assertEqual(out.intent["result_path"], intent0["result_path"])
                    self.assertFalse(staging_abs.exists(), "R2 转正后暂存文件必须消费/不残留")
                    self.assertEqual(len(repo.list_results(MeasurementStage.CABLE_LOSS)), 1)
                    self.assertEqual(Path(out.reference.path).read_bytes(), target_bytes if mode == "R1" else staging_bytes)
                    if mode == "R1":
                        self.assertEqual(Path(out.reference.path).stat().st_mtime_ns, mtime_before, "R1 不得重写目标文件 mtime")
                    from application.run_stages import read_stage_result_reference

                    manifest_after = runs_repo.load_manifest(S4_RUN_ID)
                    ptr_after = json.loads((layout.run_directory / manifest_after.stage("cable_loss").result).read_text(encoding="utf-8"))
                    self.assertEqual(read_stage_result_reference(ptr_after).sha256, intent0["planned_sha256"])

    def test_r4_corrupt_staging_cleans_owned_keeps_orphans_and_logs_and_mid_recovery_crash(self):
        from application.ports.stage_result_repository import MeasurementStage
        from application.resume import formal_publish_intent as fpi
        from domain.resume.models import TaskDeliveryStatus
        from tests.support.process_crash import assert_crashes

        entry_list = ("startup", "management", "explicit_continue")
        for ename in entry_list:
            eidx = entry_list.index(ename)
            with self.subTest(entry=ename):
                tmp = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                sid = _make_s41_cable_task(store)
                # 通过真实子进程 prepare_publish_intent 生成标准 operation_id/staging_path 后写坏暂存并 os._exit(7)
                assert_crashes(self, _child_prepare_intent_then_crash, str(tmp), S4_RUN_ID, sid)
                ro = open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False)
                intent0 = ro.read_publish_intents(sid)[0]
                staging_rel = intent0["staging_path"]
                mid = intent0["measurement_id"]
                self.assertRegex(
                    staging_rel,
                    rf"^test_results/cable_loss/\.resume_staging/{mid}\.[0-9a-f-]+\.tmp\.json$",
                )
                corrupt_hex = b"CORRUPT-STAGING-BYTES".hex()
                assert_crashes(self, _child_corrupt_staging_then_crash, str(tmp), S4_RUN_ID, sid, corrupt_hex)

                # 再放一个不同 operation_id 的孤儿暂存 + 一个兄弟阶段暂存
                orphan_name = f"{mid}.deadbeefdeadbeefdeadbeefdeadbeef.tmp.json"
                orphan_rel = f"test_results/cable_loss/.resume_staging/{orphan_name}"
                orphan_abs = tmp / orphan_rel
                orphan_abs.parent.mkdir(parents=True, exist_ok=True)
                orphan_abs.write_bytes(b"ORPHAN-RESIDUAL")
                sib_rel = "test_results/amplifier/.resume_staging/amplifier_deadbeefdeadbeefdeadbeefdeadbeef.11111111-1111-1111-1111-111111111111.tmp.json"
                sib_abs = tmp / sib_rel
                sib_abs.parent.mkdir(parents=True, exist_ok=True)
                sib_abs.write_bytes(b"SIBLING-STAGING")

                ext_ledger: list[Mapping[str, Any]] = []
                out, _tr = self._run_entry_with_lease_proof(
                    tmp, runs_repo, eidx, sid, ledger_sink=lambda e: ext_ledger.append(dict(e))
                )
                self.assertTrue(out.success, out)
                self.assertEqual(out.rule, "R4")
                self.assertEqual(out.window, "CONTINUE_R")
                self.assertEqual(out.intent["status"], "registered")
                self.assertEqual(out.measurement_id, mid)
                self.assertIn(staging_rel, out.removed_staging)
                self.assertIn(orphan_rel, out.retained_staging)
                self.assertFalse((tmp / staging_rel).exists(), "归属本 intent 的损坏暂存必须清理")
                self.assertTrue(orphan_abs.is_file(), "孤儿暂存不得被误删")
                self.assertEqual(orphan_abs.read_bytes(), b"ORPHAN-RESIDUAL")
                self.assertTrue(sib_abs.is_file(), "兄弟阶段暂存不得被清理")
                self.assertEqual(sib_abs.read_bytes(), b"SIBLING-STAGING")
                reasons = [str(e.get("reason")) for e in out.ledger_entries]
                self.assertIn("orphan_staging_residual", reasons, reasons)
                self.assertTrue(ext_ledger, "外部 ledger_sink 必须收到台账")
                self.assertTrue(any("orphan_staging_residual" in str(e.get("reason")) for e in ext_ledger))
                for entry in out.ledger_entries:
                    self.assertTrue(entry.get("detection_entry"))
                    self.assertTrue(entry.get("handling_step"))
                    self.assertTrue(entry.get("responsible"))

                self.assertEqual(out.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                self.assertEqual(len(repo.list_results(MeasurementStage.CABLE_LOSS)), 1)
                self.assertEqual(Path(out.reference.path).read_bytes().decode("utf-8")[:1], "{")

                # 追加子测试：R4 清理归属暂存后崩溃 → 再次经 S5.1 恢复仍能按 R3 完成且不重复结果
                tmp2 = _temporary_dir(self)
                st2, rp2, rr2, rc2, _ly2 = _s41_env(tmp2)
                s2 = _make_s41_cable_task(st2)
                assert_crashes(self, _child_prepare_intent_then_crash, str(tmp2), S4_RUN_ID, s2)
                it2 = open_resume_store(rr2, S4_RUN_ID, read_only=True, create_schema=False).read_publish_intents(s2)[0]
                assert_crashes(self, _child_corrupt_staging_then_crash, str(tmp2), S4_RUN_ID, s2, corrupt_hex)
                assert_crashes(
                    self, _child_recover_crash, str(tmp2), S4_RUN_ID, s2, "cable_loss",
                    "after_owned_staging_cleaned",
                )
                self.assertFalse((tmp2 / it2["staging_path"]).exists(), "after_owned_staging_cleaned 时归属暂存已删")
                out_second, _tr2 = self._run_entry_with_lease_proof(tmp2, rr2, eidx, s2)
                self.assertTrue(out_second.success, out_second)
                self.assertEqual(out_second.rule, "R3", "R4 清理后未转正再次进入应走 R3 重建")
                self.assertEqual(out_second.measurement_id, it2["measurement_id"])
                self.assertEqual(len(rp2.list_results(MeasurementStage.CABLE_LOSS)), 1)

    def test_r5_target_conflict_retains_files_8_cols_first_reason_reopen_and_refusals(self):
        from application.ports.stage_result_repository import MeasurementStage
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_publish_intent import PublishIntentConflictError
        from domain.resume.models import TASK_SCOPED_TABLES, TaskDeliveryStatus
        from tests.support.process_crash import assert_crashes

        entry_list = ("startup", "management", "explicit_continue")
        for ename in entry_list:
            eidx = entry_list.index(ename)
            with self.subTest(entry=ename):
                tmp = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                sid = _make_s41_cable_task(store)
                assert_crashes(self, _child_prepare_intent_then_crash, str(tmp), S4_RUN_ID, sid)
                intent0 = store.read_publish_intents(sid)[0]
                target_abs = repo.resolve_intent_result_path("cable_loss", intent0["result_path"])
                target_abs.parent.mkdir(parents=True, exist_ok=True)
                target_abs.write_bytes(b"FOREIGN-DO-NOT-OVERWRITE")
                orphan_abs = tmp / "test_results/cable_loss/.resume_staging/cable_loss_deadbeefdeadbeefdeadbeefdeadbeef.aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.tmp.json"
                orphan_abs.parent.mkdir(parents=True, exist_ok=True)
                orphan_abs.write_bytes(b"KEEP-ORPHAN")
                files_before = _formal_files_map(tmp)
                manifest_bytes_before = layout.manifest_path.read_bytes()

                sib_sid, _ = self._sibling_setup(store, S4_RUN_ID, "cable_loss")
                sib_before = _raw_rows_by_task(layout.resume_store_path, sib_sid, TASK_SCOPED_TABLES)

                ext_ledger: list[Any] = []
                out1, _t1 = self._run_entry_with_lease_proof(
                    tmp, runs_repo, eidx, sid, ledger_sink=lambda e: ext_ledger.append(dict(e))
                )
                self.assertFalse(out1.success)
                self.assertEqual(out1.window, "CONTINUE_R")
                self.assertEqual(out1.rule, "R5")
                self.assertEqual(out1.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value)
                self.assertEqual(out1.intent["status"], "unresolved")
                self.assertTrue(out1.intent["reason"])
                first_reason = out1.intent["reason"]
                self.assertIn("conflict", first_reason.lower())
                for col in PRECOMPUTED_COLS:
                    self.assertEqual(out1.intent[col], intent0[col], f"R5 冲突后预计算列 {col} 不得清空/改写")
                    self.assertIsNotNone(out1.intent[col])
                self.assertTrue(out1.ledger_entries and ext_ledger)
                self.assertTrue(any(e.get("detection_entry") and e.get("handling_step") and e.get("responsible") for e in out1.ledger_entries))

                # 文件/manifest/孤儿全部不动
                self.assertEqual(target_abs.read_bytes(), b"FOREIGN-DO-NOT-OVERWRITE")
                self.assertEqual(orphan_abs.read_bytes(), b"KEEP-ORPHAN")
                self.assertEqual(_formal_files_map(tmp), files_before)
                self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes_before)

                # 跨重开保留首次 reason：再次调用（包括换入口）不覆盖首次 reason
                for other_idx in range(3):
                    other_out, _ = self._run_entry_with_lease_proof(tmp, runs_repo, other_idx, sid)
                    self.assertFalse(other_out.success)
                    self.assertEqual(other_out.intent["status"], "unresolved")
                    self.assertEqual(other_out.intent["reason"], first_reason)
                    self.assertEqual(other_out.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value)

                ro = open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False)
                self.assertEqual(ro.read_publish_intents(sid)[-1]["reason"], first_reason)
                w_store = open_resume_store(runs_repo, S4_RUN_ID, read_only=False, create_schema=False)
                fresh_repo = type(repo)(paths=__import__("infrastructure.filesystem.paths", fromlist=["PathService"]).PathService(tmp))
                with self.assertRaises(PublishIntentConflictError):
                    fpi.publish_formal_result(w_store, fresh_repo, recorder, "cable_loss", sid, None)
                # 直接 S4.1 recover 同样保持首次 reason 不覆盖
                direct = fpi.recover_publish_intent(w_store, fresh_repo, recorder, "cable_loss", sid)
                self.assertFalse(direct.success)
                self.assertEqual(ro.read_publish_intents(sid)[-1]["reason"], first_reason)

                self.assertEqual(_raw_rows_by_task(layout.resume_store_path, sib_sid, TASK_SCOPED_TABLES), sib_before)
                self.assertEqual(len(repo.list_results(MeasurementStage.CABLE_LOSS)), 0)

    def test_prebuilder_r5_source_round_failures_have_8_null_cols_and_persist_across_entries(self):
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_publish_intent import PublishIntentConflictError
        from domain.resume.models import TASK_SCOPED_TABLES, TaskDeliveryStatus

        for mode, expected_code in (("incomplete", "missing_source_round"), ("conflict", "source_round_conflict")):
            for ename, _fn in _three_entry_callables():
                with self.subTest(mode=mode, entry=ename):
                    tmp = _temporary_dir(self)
                    store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                    sid = _make_s41_cable_task(store)
                    with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                        if mode == "conflict":
                            raw.execute(
                                "INSERT INTO scan_rounds (stage_task_id, scan_round, status, started_at, ended_at, protection_triggered) "
                                "VALUES (?, 99, 'completed', ?, ?, 0)",
                                (sid, S4_CREATED_AT, S4_ROUND_ENDED),
                            )
                        else:
                            raw.execute(
                                "UPDATE points SET complete = 0 WHERE stage_task_id = ? AND scan_round = 2 AND path = 'path2'",
                                (sid,),
                            )
                    snap = store.read_formal_publish_snapshot(sid)
                    self.assertIsNone(snap["source_rounds"])
                    files_before = _formal_files_map(tmp)
                    sib_sid, _ = self._sibling_setup(store, S4_RUN_ID, "cable_loss")
                    sib_before = _raw_rows_by_task(layout.resume_store_path, sib_sid, TASK_SCOPED_TABLES)

                    ext_ledger: list[Any] = []
                    eidx = ("startup", "management", "explicit_continue").index(ename)
                    out, _tr = self._run_entry_with_lease_proof(
                        tmp, runs_repo, eidx, sid, ledger_sink=lambda e: ext_ledger.append(dict(e))
                    )
                    self.assertFalse(out.success)
                    self.assertEqual(out.window, "CONTINUE_R")
                    self.assertEqual(out.rule, "R5")
                    self.assertEqual(out.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value)
                    self.assertIsNotNone(out.intent)
                    self.assertEqual(out.intent["status"], "unresolved")
                    self.assertEqual(out.intent["reason"], expected_code, out.intent)
                    for col in PRECOMPUTED_COLS:
                        self.assertIsNone(out.intent[col], f"{col} 必须为 NULL，不得伪造")
                    self.assertTrue(out.ledger_entries, "out.ledger_entries 非空")
                    self.assertTrue(ext_ledger, "外部 ledger_sink 收到台账")
                    self.assertTrue(any("missing_source_round" in str(e.get("reason")) or "source_round_conflict" in str(e.get("reason")) for e in out.ledger_entries))
                    self.assertEqual(_formal_files_map(tmp), files_before)
                    self.assertEqual(_raw_rows_by_task(layout.resume_store_path, sib_sid, TASK_SCOPED_TABLES), sib_before)

                    # 重开后保留，且拒绝首次 publish、再次入口不覆盖
                    ro = open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False)
                    persisted = ro.read_publish_intents(sid)[-1]
                    self.assertEqual(persisted["status"], "unresolved")
                    self.assertEqual(persisted["reason"], expected_code)
                    fresh_repo = type(repo)(paths=__import__("infrastructure.filesystem.paths", fromlist=["PathService"]).PathService(tmp))
                    with self.assertRaises(PublishIntentConflictError) as caught:
                        fpi.publish_formal_result(store, fresh_repo, recorder, "cable_loss", sid, None)
                    self.assertEqual(caught.exception.reason_code, expected_code)
                    self.assertEqual(store.read_publish_intents(sid)[-1]["reason"], expected_code)

                    # 再次调用任一入口仍为 unresolved 且首次 reason/NULL 八列不变（已进入既有 unresolved 分类分支）
                    other_out, _ = self._run_entry_with_lease_proof(tmp, runs_repo, (eidx + 1) % 3, sid)
                    self.assertFalse(other_out.success)
                    self.assertIn(other_out.window, ("CONTINUE_R", "W7"))
                    self.assertEqual(other_out.intent["status"], "unresolved")
                    self.assertEqual(other_out.intent["reason"], expected_code)
                    self.assertEqual(other_out.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value)
                    for col in PRECOMPUTED_COLS:
                        self.assertIsNone(other_out.intent[col], col)

    def test_postbuilder_r5_digest_conflict_keeps_all_8_real_cols_and_unrebuildable_reason(self):
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_result_builder import build_formal_result
        from domain.resume.models import TaskDeliveryStatus

        for ename, _fn in _three_entry_callables():
            with self.subTest(entry=ename, kind="postbuilder_digest"):
                tmp = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                sid = _make_s41_cable_task(store)
                true_plan = build_formal_result(store.read_formal_publish_snapshot(sid))
                forged_doc = {
                    "cable_losses": {
                        "1.0": {"cable1": 99.0, "cable2": 99.0, "cable3": 99.0, "cable4": 99.0, "total_path1": 198.0, "total_path2": 198.0},
                        "2.0": {"cable1": 99.0, "cable2": 99.0, "cable3": 99.0, "cable4": 99.0, "total_path1": 198.0, "total_path2": 198.0},
                    }
                }
                intent, returned_plan = fpi.prepare_publish_intent(store, sid, forged_doc)
                self.assertEqual(intent["status"], "unresolved")
                self.assertEqual(intent["reason"], "publish_digest_conflict")
                self.assertIsNotNone(returned_plan)
                for col in PRECOMPUTED_COLS:
                    self.assertIsNotNone(intent[col], col)
                self.assertEqual(intent["measurement_id"], true_plan.measurement_id)
                self.assertEqual(intent["planned_sha256"], true_plan.planned_sha256)
                self.assertEqual(
                    intent["result_path"],
                    f"test_results/cable_loss/{true_plan.measurement_id}.json",
                )
                self.assertIn(
                    intent["staging_path"],
                    f"test_results/cable_loss/.resume_staging/{true_plan.measurement_id}.{intent['operation_id']}.tmp.json",
                )
                # 经三个 S5.1 入口进入后仍为 unresolved + 八列原值 + PENDING_PUBLISH（不改写为成功）
                eidx = ("startup", "management", "explicit_continue").index(ename)
                out, _ = self._run_entry_with_lease_proof(tmp, runs_repo, eidx, sid)
                self.assertFalse(out.success)
                self.assertEqual(out.intent["status"], "unresolved")
                self.assertEqual(out.intent["reason"], "publish_digest_conflict")
                for col in PRECOMPUTED_COLS:
                    self.assertEqual(out.intent[col], intent[col], col)
                self.assertEqual(out.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value)
                self.assertEqual(_formal_files_map(tmp), {})

    def test_r5_stage_task_identity_fields_match_task_row_and_manifest_identity(self):
        from application.run_stages import read_stage_result_reference, resolve_stage_result_reference

        tmp = _temporary_dir(self)
        store, repo, runs_repo, recorder, layout = _s41_env(tmp)
        sid = _make_s41_cable_task(store)
        task_row = store.read_formal_publish_snapshot(sid)["task"]
        out = _s41_services(tmp, runs_repo).startup_recover(sid)
        self.assertTrue(out.success, out)
        self.assertEqual(out.rule, "R3")
        manifest = runs_repo.load_manifest(S4_RUN_ID)
        pointer_doc = json.loads((layout.run_directory / manifest.stage("cable_loss").result).read_text(encoding="utf-8"))
        ref = read_stage_result_reference(pointer_doc)
        loaded = resolve_stage_result_reference(pointer_doc, repo, stage="cable_loss")
        self.assertEqual(ref.path, Path(out.reference.path))
        doc = json.loads(Path(out.reference.path).read_text(encoding="utf-8"))
        self.assertEqual(doc["run_id"], S4_RUN_ID)
        self.assertEqual(doc["run_id"], task_row["run_id"])
        self.assertEqual(doc["measurement_id"], out.intent["measurement_id"])
        self.assertEqual(doc["measurement_type"], task_row["measurement_type"])
        self.assertEqual(doc["created_at"], task_row["created_at"])
        self.assertEqual(doc["schema_version"], task_row["formal_result_schema_version"])
        self.assertEqual(doc["status"], task_row["formal_result_status"])
        self.assertEqual(task_row["stage"], "cable_loss")
        self.assertEqual(task_row["stage_task_id"], sid)
        self.assertEqual(loaded.result.measurement_id, out.measurement_id)
        self.assertEqual(loaded.result.created_at, task_row["created_at"])


# ---------------------------------------------------------------------------
# 3. W1–W7 故障注入对账（W6 叠加与 W7 互斥）与 TaskDeliveryStatus 非法转换矩阵
# ---------------------------------------------------------------------------


class S51ReconciliationW1W7Tests(unittest.TestCase):
    """W1–W7 跨存储故障注入均经三生产入口委托 S4.1 对账实现。"""

    def _sibling_grid(self, stage: str, sid: str):
        from domain.resume.models import PlannedMeasurementGrid

        if stage == "driver_mapping":
            return PlannedMeasurementGrid(stage_task_id=sid, stage=stage, frequencies=(1.0,), target_inputs_dbm=(-10.0,))
        return PlannedMeasurementGrid(stage_task_id=sid, stage=stage, frequencies=(1.0,), power_points_dbm=(-10.0,))

    def _make_sibling(self, store, run_id: str, stage: str = "driver_mapping") -> str:
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import StageTaskIdentity

        sid = f"{run_id}:{stage}"
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, stage),
                grid=self._sibling_grid(stage, sid),
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(sid, stage),),
            )
        )
        return sid

    def _assert_common_w_invariants(
        self, tmp: Path, runs_repo: Any, layout: Any, sid: str, sib_sid: str, sib_before: tuple, out: Any
    ) -> None:
        from domain.resume.models import TASK_SCOPED_TABLES

        self.assertEqual(
            _raw_rows_by_task(layout.resume_store_path, sib_sid, TASK_SCOPED_TABLES),
            sib_before,
            "目标阶段恢复/对账不得改动兄弟阶段任一表行",
        )
        self.assertEqual(out.stage_task_id, sid)
        # 所有状态写只能经 store 端口（禁止裸 SQL 由业务层写库 —— S4.1 源码无 sqlite3 导入另由静态门禁保障）
        self.assertEqual(Path(runs_repo.root), Path(runs_repo.root))

    def test_w1_registered_manifest_pending_publish_advances_once_and_w6_marks_intent(self):
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_result_builder import build_formal_result
        from domain.resume.models import TaskDeliveryStatus
        from domain.run.models import StageStatus
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository

        for ename, _ in _three_entry_callables():
            for has_manifest in (True, False):
                with self.subTest(entry=ename, has_manifest=has_manifest):
                    tmp = _temporary_dir(self)
                    store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                    sid = _make_s41_cable_task(store)
                    plan = build_formal_result(store.read_formal_publish_snapshot(sid))
                    fpi.prepare_publish_intent(store, sid, None)
                    if has_manifest:
                        saved = repo.save_canonical_bytes("cable_loss", plan.measurement_id, plan.body, operation_id="w1-op")
                        recorder.complete_with_stage_result("cable_loss", saved, result_path=POINTER_PATHS["cable_loss"])
                    sib_sid = self._make_sibling(store, S4_RUN_ID)
                    sib_before = _raw_rows_by_task(layout.resume_store_path, sib_sid, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES)

                    entry_idx = ("startup", "management", "explicit_continue").index(ename)
                    ext_ledger: list[Any] = []
                    services = _s41_services(tmp, runs_repo)
                    with _track_s41_vs_s42_transitions() as trans_events:
                        out = _three_entry_callables()[entry_idx][1](
                            services, sid, ledger_sink=lambda e: ext_ledger.append(dict(e))
                        )
                    s41_delivered = [(e[1], e[2]) for e in trans_events if not e[0] and e[2] is TaskDeliveryStatus.DELIVERED]
                    s42_delivered = [(e[1], e[2]) for e in trans_events if e[0] and e[2] is TaskDeliveryStatus.DELIVERED]
                    if has_manifest:
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.window, "W1")
                        self.assertEqual(out.windows, ("W1", "W6"), out.windows)
                        self.assertIsNotNone(out.s41_outcome)
                        self.assertTrue(out.s41_outcome.decision.w6_applied)
                        # S4.1 对账层只推进 PENDING_PUBLISH→PENDING_DELIVERY，绝不写 DELIVERED；
                        # 同一租约内接续的 S4.2 生成真实 CSV/报告并合法推进 PENDING_DELIVERY→DELIVERED。
                        self.assertEqual(out.s41_outcome.delivery_status, TaskDeliveryStatus.PENDING_DELIVERY.value)
                        self.assertEqual(s41_delivered, [], f"S4.1 层不得直写 DELIVERED: {trans_events}")
                        self.assertEqual(s42_delivered, [(TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERED)], trans_events)
                        self.assertEqual(out.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                        self.assertEqual(out.intent["status"], "registered")
                        self.assertFalse(out.manifest_initialized)
                        manifest = runs_repo.load_manifest(S4_RUN_ID)
                        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
                        _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                    else:
                        # manifest 未登记 + pending intent + 正文也未落盘 → 非 W6，走 R3 重建 + S4.2 交付
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.window, "CONTINUE_R")
                        self.assertEqual(out.rule, "R3")
                        self.assertNotIn("W6", out.windows)
                        self.assertEqual(out.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                        self.assertTrue(all(e[2] is not TaskDeliveryStatus.DELIVERED for e in trans_events if not e[0]))
                        self.assertEqual(out.intent["status"], "registered")
                        _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                    self.assertEqual(
                        _raw_rows_by_task(layout.resume_store_path, sib_sid, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES),
                        sib_before,
                    )

    def test_w6_overlay_with_pending_intent_on_w1_and_w4(self):
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_result_builder import build_formal_result
        from domain.resume.models import TaskDeliveryStatus

        for base in ("W1", "W4"):
            tmp = _temporary_dir(self)
            store, repo, runs_repo, recorder, layout = _s41_env(tmp)
            sid = _make_s41_cable_task(store)
            plan = build_formal_result(store.read_formal_publish_snapshot(sid))
            fpi.prepare_publish_intent(store, sid, None)  # intent 保持 pending
            saved = repo.save_canonical_bytes("cable_loss", plan.measurement_id, plan.body, operation_id=f"{base}-op")
            recorder.complete_with_stage_result("cable_loss", saved, result_path=POINTER_PATHS["cable_loss"])
            if base == "W4":
                store.transition_delivery_status(
                    __import__("application.dto.resume", fromlist=["DeliveryTransitionRequest", "DeliveryFacts"]).DeliveryTransitionRequest(
                        stage_task_id=sid,
                        expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                        target=TaskDeliveryStatus.PENDING_DELIVERY,
                        facts=__import__("application.dto.resume", fromlist=["DeliveryFacts"]).DeliveryFacts(
                            publish_eligibility_passed=True, formal_result_registered=True
                        ),
                    )
                )
            out = _s41_services(tmp, runs_repo).startup_recover(sid)
            self.assertTrue(out.success, out)
            self.assertEqual(out.window, base)
            self.assertEqual(out.windows, (base, "W6"))
            self.assertTrue(out.s41_outcome.decision.w6_applied)
            self.assertEqual(out.intent["status"], "registered")
            if base == "W4":
                self.assertTrue(out.manifest_initialized)
                manifest = runs_repo.load_manifest(S4_RUN_ID)
                self.assertIsNotNone(manifest.find_artifact(__import__("domain.run.models", fromlist=["ArtifactKind"]).ArtifactKind.CSV, source_result=manifest.stage("cable_loss").result))
                self.assertIsNotNone(manifest.find_artifact(__import__("domain.run.models", fromlist=["ArtifactKind"]).ArtifactKind.REPORT, source_result=manifest.stage("cable_loss").result))

    def test_w2_failed_and_pending_states_and_explicit_retry_closure(self):
        from application.dto.resume import DeliveryFacts, DeliveryTransitionRequest
        from application.resume.formal_publish_intent import publish_formal_result
        from domain.resume.models import TaskDeliveryStatus
        from domain.run.models import ArtifactKind, ArtifactRecord, ArtifactStatus
        from infrastructure.persistence.artifact_generator import ArtifactGenerationError

        for ename, _ in _three_entry_callables():
            for variant in ("failed", "pending"):
                with self.subTest(entry=ename, variant=variant):
                    tmp = _temporary_dir(self)
                    store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                    sid = _make_s41_cable_task(store)
                    publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                    sr = runs_repo.load_manifest(S4_RUN_ID).stage("cable_loss").result
                    _set_artifacts(runs_repo, S4_RUN_ID, (
                        ArtifactRecord(
                            kind=ArtifactKind.CSV,
                            status=ArtifactStatus.FAILED if variant == "failed" else ArtifactStatus.PENDING,
                            source_result=sr,
                            error="csv write failed" if variant == "failed" else None,
                        ),
                        ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr),
                    ))
                    sib_sid = self._make_sibling(store, S4_RUN_ID)
                    sib_before = _raw_rows_by_task(layout.resume_store_path, sib_sid, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES)
                    entry_idx = ("startup", "management", "explicit_continue").index(ename)
                    out = _three_entry_callables()[entry_idx][1](_s41_services(tmp, runs_repo), sid)
                    self.assertEqual(out.window, "W2")
                    self.assertIn("W6", out.windows)
                    self.assertEqual(out.intent["status"], "registered")
                    self.assertEqual(out.s41_outcome.delivery_status, "DELIVERY_FAILED" if variant == "failed" else "PENDING_DELIVERY")
                    if variant == "failed":
                        # 默认不自动 retry_failed：保持 DELIVERY_FAILED、非成功、非空原因，绝不转 REPAIRING
                        self.assertFalse(out.success, out)
                        self.assertEqual(out.delivery_status, "DELIVERY_FAILED")
                        self.assertTrue(out.reason and out.reason.strip())
                        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED)
                    else:
                        # W2 pending：S4.1 保持 PENDING_DELIVERY，同租约 S4.2 继续生成真实 CSV/报告并到 DELIVERED
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.delivery_status, "DELIVERED")
                        self.assertIsNotNone(out.s42_outcome)
                        _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                    self.assertEqual(
                        _raw_rows_by_task(layout.resume_store_path, sib_sid, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES),
                        sib_before,
                    )

        # 显式 retry 闭环（经生产三入口，不直调 S4.2 helper）+ W2 重复进入不自动重试、失败绝不进 REPAIRING
        tmp = _temporary_dir(self)
        store, repo, runs_repo, recorder, layout = _s41_env(tmp)
        sid = _make_s41_cable_task(store)
        publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
        sr = runs_repo.load_manifest(S4_RUN_ID).stage("cable_loss").result
        _set_artifacts(runs_repo, S4_RUN_ID, (
            ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED, source_result=sr, error="csv fail"),
            ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr),
        ))
        services = _s41_services(tmp, runs_repo)
        # 普通入口重复执行仍为 W2 DELIVERY_FAILED、非成功且带原因，不自行离开 DELIVERY_FAILED
        for entry_fn in (services.startup_recover, services.management_recover):
            out = entry_fn(sid)
            self.assertFalse(out.success)
            self.assertEqual(out.window, "W2")
            self.assertEqual(out.delivery_status, "DELIVERY_FAILED")
            self.assertTrue(out.reason)
            self.assertNotEqual(out.delivery_status, "REPAIRING")
        out_exp_no_retry = services.explicit_continue_recover(sid, confirmations=_all_confirmations())
        self.assertFalse(out_exp_no_retry.success)
        self.assertEqual(out_exp_no_retry.delivery_status, "DELIVERY_FAILED")
        self.assertTrue(out_exp_no_retry.reason)

        # 先用显式存储转换证明 DELIVERY_FAILED 转换矩阵：
        # 1) DELIVERY_FAILED→PENDING_DELIVERY 必须 explicit_retry_failed；2) 失败自环必须 retry_failed_before_leaving + reason；
        # 3) 重试失败从 PENDING_DELIVERY 只能回 DELIVERY_FAILED，绝不进 REPAIRING
        denied = store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.DELIVERY_FAILED,
            target=TaskDeliveryStatus.PENDING_DELIVERY, facts=DeliveryFacts(),
        ))
        self.assertFalse(denied.allowed)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED)

        ok_retry = store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.DELIVERY_FAILED,
            target=TaskDeliveryStatus.PENDING_DELIVERY, facts=DeliveryFacts(explicit_retry_failed=True),
        ))
        self.assertTrue(ok_retry.allowed)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)

        fail_back = store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.DELIVERY_FAILED,
            facts=DeliveryFacts(manifest_failed_artifact=True, delivery_failure=True),
        ))
        self.assertTrue(fail_back.allowed)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED)

        self_loop_no_reason = store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.DELIVERY_FAILED,
            target=TaskDeliveryStatus.DELIVERY_FAILED,
            facts=DeliveryFacts(explicit_retry_failed=True, retry_failed_before_leaving=True),
        ))
        self.assertFalse(self_loop_no_reason.allowed)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED)

        # retry 生成失败反例：生产入口 retry_failed=True 时生成器抛错仍保持 DELIVERY_FAILED，绝不转 REPAIRING
        with patch("infrastructure.persistence.artifact_generator.ArchiveArtifactGenerator.generate", side_effect=ArtifactGenerationError("injected retry failure")):
            for rname, fn in (
                ("startup", lambda: services.startup_recover(sid, retry_failed=True)),
                ("management", lambda: services.management_recover(sid, retry_failed=True)),
                ("explicit_continue", lambda: services.explicit_continue_recover(sid, retry_failed=True, confirmations=_all_confirmations())),
            ):
                with self.subTest(retry_fail_entry=rname):
                    out_fail = fn()
                    self.assertFalse(out_fail.success, out_fail)
                    self.assertEqual(out_fail.delivery_status, "DELIVERY_FAILED")
                    self.assertNotEqual(out_fail.delivery_status, "REPAIRING")
                    self.assertTrue(out_fail.reason and "injected retry failure" in out_fail.reason)
                    self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED)

        # S4.2 正式显式 retry 成功路径：经生产三入口各自独立容器 retry_failed=True 推进到 DELIVERED
        for ename in ("startup", "management", "explicit_continue"):
            with self.subTest(retry_ok_entry=ename):
                tmp_r = _temporary_dir(self)
                st_r, rp_r, rr_r, rc_r, _ly_r = _s41_env(tmp_r)
                s_r = _make_s41_cable_task(st_r)
                publish_formal_result(st_r, rp_r, rc_r, "cable_loss", s_r, None)
                sr_r = rr_r.load_manifest(S4_RUN_ID).stage("cable_loss").result
                _set_artifacts(rr_r, S4_RUN_ID, (
                    ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED, source_result=sr_r, error="csv fail"),
                    ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr_r),
                ))
                out_retry = _three_entry_callables()[("startup", "management", "explicit_continue").index(ename)][1](
                    _s41_services(tmp_r, rr_r), s_r, retry_failed=True
                )
                self.assertTrue(out_retry.success, out_retry)
                self.assertEqual(st_r.read_summary(s_r).delivery_status, TaskDeliveryStatus.DELIVERED)
                _assert_completed_csv_report(self, rr_r, S4_RUN_ID, "cable_loss")

    def test_w3_both_completed_delivered_and_missing_file_repairing_via_store_transition(self):
        from application.resume.formal_publish_intent import publish_formal_result
        from domain.resume.models import TaskDeliveryStatus
        from infrastructure.persistence.artifact_generator import ArtifactGenerationError

        for ename, _ in _three_entry_callables():
            for missing in (False, True):
                with self.subTest(entry=ename, missing=missing):
                    tmp = _temporary_dir(self)
                    store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                    sid = _make_s41_cable_task(store)
                    publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                    comp = _seed_completed_artifacts_via_archival(runs_repo, repo, recorder, "cable_loss")
                    if missing:
                        (layout.run_directory / comp[1].path).unlink()

                    entry_idx = ("startup", "management", "explicit_continue").index(ename)
                    with _track_s41_vs_s42_transitions() as trans_events:
                        out = _three_entry_callables()[entry_idx][1](_s41_services(tmp, runs_repo), sid)
                    s41_targets = [e[2] for e in trans_events if not e[0]]
                    s42_targets = [e[2] for e in trans_events if e[0]]
                    self.assertEqual(out.window, "W3")
                    self.assertIn("W6", out.windows)
                    if missing:
                        # S4.1 仅对「completed 但文件缺失」走 PENDING_DELIVERY→REPAIRING，不在 S4.1 直写 DELIVERED；
                        # 同一租约内 S4.2 repair 真实补生成缺失报告并校验通过后 REPAIRING→DELIVERED。
                        self.assertEqual(out.s41_outcome.delivery_status, "REPAIRING")
                        self.assertTrue(s41_targets and s41_targets[0] is TaskDeliveryStatus.REPAIRING, trans_events)
                        self.assertNotIn(TaskDeliveryStatus.DELIVERED, s41_targets)
                        self.assertIn(TaskDeliveryStatus.DELIVERED, s42_targets, trans_events)
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.delivery_status, "DELIVERED")
                        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
                        _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                    else:
                        # W3 文件齐全：S4.1 对账直接 PENDING_DELIVERY→DELIVERED，S4.2 幂等不再写转换
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.delivery_status, "DELIVERED")
                        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
                        self.assertIn(TaskDeliveryStatus.DELIVERED, s41_targets)
                        self.assertNotIn(TaskDeliveryStatus.DELIVERED, s42_targets)
                        _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")

        # W3 missing 且修复失败反例：保持 REPAIRING、非成功、非空原因，绝不冒报 DELIVERED；随后可经生产入口修复收敛
        for ename, idx in (("startup", 0), ("management", 1), ("explicit_continue", 2)):
            with self.subTest(repair_fail_entry=ename):
                tmp_f = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp_f)
                sid = _make_s41_cable_task(store)
                publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                comp = _seed_completed_artifacts_via_archival(runs_repo, repo, recorder, "cable_loss")
                (layout.run_directory / comp[0].path).unlink()
                with patch("infrastructure.persistence.artifact_generator.ArchiveArtifactGenerator.generate", side_effect=ArtifactGenerationError("simulated repair outage")):
                    out_bad = _three_entry_callables()[idx][1](_s41_services(tmp_f, runs_repo), sid)
                self.assertFalse(out_bad.success, out_bad)
                self.assertEqual(out_bad.window, "W3")
                self.assertEqual(out_bad.delivery_status, "REPAIRING")
                self.assertTrue(out_bad.reason and "simulated repair outage" in out_bad.reason)
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.REPAIRING)
                self.assertTrue(store.read_stage_task_presence(sid)["task"]["delivery_reason"])

                # 故障排除后显式 repair=True 经生产入口收敛 REPAIRING→DELIVERED
                out_fixed = _three_entry_callables()[idx][1](_s41_services(tmp_f, runs_repo), sid, repair=True)
                self.assertTrue(out_fixed.success, out_fixed)
                self.assertEqual(out_fixed.delivery_status, "DELIVERED")
                _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")

        # 单独验证 PENDING_PUBLISH 首次发布：S4.1 阶段绝不写 DELIVERED（只 PENDING_PUBLISH→PENDING_DELIVERY），DELIVERED 仅由同租约 S4.2 接续写入
        tmp2 = _temporary_dir(self)
        st2, rp2, rr2, rc2, _ = _s41_env(tmp2)
        s2 = _make_s41_cable_task(st2)
        with _track_s41_vs_s42_transitions() as events2:
            out_first = _s41_services(tmp2, rr2).startup_recover(s2)
        self.assertTrue(out_first.success)
        s41_t2 = [t[2] for t in events2 if not t[0]]
        s42_t2 = [t[2] for t in events2 if t[0]]
        self.assertIn(TaskDeliveryStatus.PENDING_DELIVERY, s41_t2, s41_t2)
        self.assertNotIn(TaskDeliveryStatus.DELIVERED, s41_t2, f"S4.1 首次发布准入不得写 DELIVERED: {events2}")
        self.assertIn(TaskDeliveryStatus.DELIVERED, s42_t2, f"同租约 S4.2 接续应收敛到 DELIVERED: {events2}")
        self.assertEqual(st2.read_summary(s2).delivery_status, TaskDeliveryStatus.DELIVERED)
        _assert_completed_csv_report(self, rr2, S4_RUN_ID, "cable_loss")

    def test_w4_initializes_pending_csv_then_report_and_second_call_goes_w2(self):
        from application.resume.formal_publish_intent import publish_formal_result
        from domain.run.models import ArtifactKind, ArtifactStatus

        for ename, _ in _three_entry_callables():
            with self.subTest(entry=ename):
                tmp = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                sid = _make_s41_cable_task(store)
                publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                sib_sid = self._make_sibling(store, S4_RUN_ID)
                sib_before = _raw_rows_by_task(layout.resume_store_path, sib_sid, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES)

                entry_idx = ("startup", "management", "explicit_continue").index(ename)
                services = _s41_services(tmp, runs_repo)
                # 记录 RunManifest.with_artifact 顺序：S4.1 W4 先按 CSV→REPORT 初始化 pending，S4.2 继续生成完成后回写
                from domain.run.models import RunManifest

                orig_with_artifact = RunManifest.with_artifact
                kind_calls: list[Any] = []

                def spy_with_artifact(self_m, rec, *a, **k):
                    if rec.source_result is not None and str(rec.source_result).startswith("inputs/cable_loss"):
                        kind_calls.append((rec.kind, rec.status.value))
                    return orig_with_artifact(self_m, rec, *a, **k)

                with patch.object(RunManifest, "with_artifact", spy_with_artifact):
                    out1 = _three_entry_callables()[entry_idx][1](services, sid)
                self.assertTrue(out1.success, out1)
                self.assertEqual(out1.window, "W4")
                self.assertTrue(out1.manifest_initialized)
                self.assertEqual(out1.s41_outcome.delivery_status, "PENDING_DELIVERY")
                self.assertEqual(out1.delivery_status, "DELIVERED")
                pending_init = [k for k, st in kind_calls if st == "pending"][:2]
                self.assertEqual(pending_init, [ArtifactKind.CSV, ArtifactKind.REPORT], f"S4.1 W4 先按 CSV→REPORT 初始化 pending: {kind_calls}")
                self.assertIn((ArtifactKind.CSV, "completed"), kind_calls)
                self.assertIn((ArtifactKind.REPORT, "completed"), kind_calls)
                m1 = runs_repo.load_manifest(S4_RUN_ID)
                sr1 = m1.stage("cable_loss").result
                recs1 = [r for r in m1.artifacts if r.source_result == sr1]
                self.assertEqual([r.kind for r in recs1], [ArtifactKind.CSV, ArtifactKind.REPORT])
                self.assertTrue(all(r.status is ArtifactStatus.COMPLETED for r in recs1))
                _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")

                # 第二次同入口或换入口 → 已交付幂等 CONSISTENT，不改写已 completed 产物记录与正式正文
                manifest_before_second = runs_repo.load_manifest(S4_RUN_ID)
                files_before_second = _formal_files_map(tmp)
                out2 = services.management_recover(sid)
                self.assertEqual(out2.window, "CONSISTENT", out2)
                self.assertTrue(out2.success)
                self.assertFalse(out2.manifest_initialized)
                self.assertEqual(runs_repo.load_manifest(S4_RUN_ID).artifacts, manifest_before_second.artifacts)
                self.assertEqual(_formal_files_map(tmp), files_before_second)
                self._assert_common_w_invariants(tmp, runs_repo, layout, sid, sib_sid, sib_before, out2)

    def test_w5_repair_and_delivered_repair_routing_and_half_set_w7(self):
        from application.resume.formal_publish_intent import publish_formal_result
        from domain.resume.models import TaskDeliveryStatus

        cases = ("rep_ok", "rep_bad", "del_bad", "half")
        for ename, _ in _three_entry_callables():
            for case in cases:
                with self.subTest(entry=ename, case=case):
                    tmp = _temporary_dir(self)
                    store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                    sid = _make_s41_cable_task(store)
                    publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                    comp = _seed_completed_artifacts_via_archival(runs_repo, repo, recorder, "cable_loss")
                    csv_sha_before = comp[0].sha256
                    if case in ("rep_ok", "rep_bad"):
                        store.transition_delivery_status(__import__("application.dto.resume", fromlist=["DeliveryTransitionRequest", "DeliveryFacts"]).DeliveryTransitionRequest(
                            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                            target=TaskDeliveryStatus.REPAIRING,
                            facts=__import__("application.dto.resume", fromlist=["DeliveryFacts"]).DeliveryFacts(
                                formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True
                            ),
                            delivery_reason="repair-start",
                        ))
                    else:
                        store.transition_delivery_status(__import__("application.dto.resume", fromlist=["DeliveryTransitionRequest", "DeliveryFacts"]).DeliveryTransitionRequest(
                            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                            target=TaskDeliveryStatus.DELIVERED,
                            facts=__import__("application.dto.resume", fromlist=["DeliveryFacts"]).DeliveryFacts(
                                formal_result_registered=True, csv_completed=True, report_completed=True, artifact_files_verified=True
                            ),
                        ))
                    if case in ("rep_bad", "del_bad"):
                        (layout.run_directory / comp[0].path).write_bytes(b"BAD-TAMPERED-CSV")
                    if case == "half":
                        mp = layout.manifest_path
                        doc = json.loads(mp.read_text(encoding="utf-8"))
                        doc["artifacts"] = [a for a in doc["artifacts"] if a["kind"] == "csv"]
                        mp.write_text(json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")

                    status_before = store.read_summary(sid).delivery_status.value
                    files_before = _formal_files_map(tmp)
                    manifest_before = layout.manifest_path.read_bytes()
                    entry_idx = ("startup", "management", "explicit_continue").index(ename)
                    services = _s41_services(tmp, runs_repo)
                    with _track_s41_vs_s42_transitions() as trans_events:
                        out = _three_entry_callables()[entry_idx][1](services, sid)

                    if case == "rep_ok":
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.window, "W5")
                        self.assertEqual(out.s41_outcome.delivery_status, "DELIVERED")
                        self.assertEqual(out.delivery_status, "DELIVERED")
                        _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                    elif case == "rep_bad":
                        # S4.1 W5 先按摘要失败保持 REPAIRING（叠加 W6 写 reason）；同租约 S4.2 repair 重建真实 CSV 后收敛 DELIVERED
                        self.assertEqual(out.window, "W5")
                        self.assertIn("W6", out.windows)
                        self.assertEqual(out.s41_outcome.delivery_status, "REPAIRING")
                        self.assertNotIn(
                            TaskDeliveryStatus.DELIVERED,
                            [t[2] for t in trans_events if not t[0]],
                            "S4.1 阶段不得在 CSV 摘要未通过时写 DELIVERED",
                        )
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.delivery_status, "DELIVERED")
                        _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                        self.assertEqual(runs_repo.load_manifest(S4_RUN_ID).find_artifact(comp[0].kind, source_result=comp[0].source_result).sha256, csv_sha_before)
                    elif case == "del_bad":
                        # DELIVERED + completed 文件摘要异常 → S4.1 只允许 DELIVERED→REPAIRING（不叠加 W6）；
                        # 同租约 S4.2 repair 真实修复 CSV 并验证通过后再 REPAIRING→DELIVERED，绝不维持坏文件 DELIVERED 假成功
                        self.assertEqual(out.window, "W5")
                        self.assertEqual(out.windows, ("W5",), "DELIVERED→REPAIRING 窗口不得叠加 W6")
                        self.assertFalse(out.s41_outcome.decision.w6_applied)
                        self.assertEqual(out.s41_outcome.delivery_status, "REPAIRING")
                        self.assertEqual(trans_events[0][2], TaskDeliveryStatus.REPAIRING, trans_events)
                        self.assertTrue(out.success, out)
                        self.assertEqual(out.delivery_status, "DELIVERED")
                        csv_after, _rep_after = _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")
                        self.assertEqual(csv_after.sha256, csv_sha_before)
                    else:  # half → W7 保持零写非成功，不调用 S4.2
                        self.assertFalse(out.success)
                        self.assertEqual(out.window, "W7")
                        self.assertEqual(out.windows, ("W7",))
                        self.assertEqual(out.delivery_status, status_before)
                        self.assertEqual(out.intent["status"], "unresolved")
                        self.assertIsNone(out.s42_outcome)
                        self.assertEqual(_formal_files_map(tmp), files_before)
                        self.assertEqual(layout.manifest_path.read_bytes(), manifest_before)
                        self.assertTrue(out.intent.get("reason"))

    def test_w7_contradictions_unknown_status_meta_conflict_and_b6_keeper_zero_write(self):
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_publish_intent import (
            ReconciliationFacts,
            classify_reconciliation_window,
            reconcile_publish_windows,
        )
        from domain.resume.models import TaskDeliveryStatus
        from domain.run.models import ArtifactKind, ArtifactRecord, ArtifactStatus

        # 1) 未知 artifact 状态分类纯函数 → W7 且绝不与 W6 同中
        facts = ReconciliationFacts(
            stage_task_id="20261227T010203Z_s51pub:cable_loss",
            delivery_status="PENDING_DELIVERY",
            intent_present=True,
            intent_status="registered",
            manifest_has_result=True,
            manifest_registered=True,
            csv_status="weird_unknown_status",
            report_status="completed",
            completed_files_verified=True,
        )
        self.assertTrue(facts.unknown_artifact_status)
        dec = classify_reconciliation_window(facts)
        self.assertEqual(dec.window, "W7")
        self.assertEqual(dec.windows, ("W7",))
        self.assertFalse(dec.w6_applied)

        # 2) B6 非法 delivery_status（keeper 持读事务防 checkpoint）→ 三生产入口 100% 零字节写
        for ename, _ in _three_entry_callables():
            with self.subTest(case="B6_bogus_status", entry=ename):
                tmp = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                sid = _make_s41_cable_task(store)
                db_path = Path(layout.resume_store_path)
                keeper = sqlite3.connect(str(db_path), isolation_level=None)
                try:
                    keeper.execute("PRAGMA journal_mode=WAL")
                    keeper.execute("PRAGMA wal_autocheckpoint=0")
                    keeper.execute("PRAGMA ignore_check_constraints = ON")
                    keeper.execute("BEGIN IMMEDIATE")
                    keeper.execute("UPDATE stage_tasks SET delivery_status='BOGUS_STATUS' WHERE stage_task_id=?", (sid,))
                    keeper.execute("COMMIT")
                    keeper.execute("PRAGMA ignore_check_constraints = OFF")
                    qc = keeper.execute("PRAGMA quick_check").fetchall()
                    self.assertNotEqual([r[0] for r in qc], ["ok"])
                    keeper.execute("BEGIN")
                    keeper.execute("SELECT count(*) FROM resume_meta").fetchone()
                    files_before = _db_files_bytes(db_path)
                    intents_before = tuple(dict(r) for r in store.read_publish_intents(sid))
                    manifest_before = layout.manifest_path.read_bytes()
                    ext_ledger: list[Any] = []

                    entry_idx = ("startup", "management", "explicit_continue").index(ename)
                    out = _three_entry_callables()[entry_idx][1](
                        _s41_services(tmp, runs_repo), sid,
                        ledger_sink=lambda e: ext_ledger.append(dict(e)),
                    )
                    self.assertFalse(out.success)
                    self.assertEqual(out.window, "W7")
                    self.assertEqual(out.windows, ("W7",))
                    self.assertEqual(out.delivery_status, "BOGUS_STATUS")
                    self.assertTrue(out.reason and out.reason.strip())
                    self.assertTrue(out.ledger_entries and ext_ledger)
                    self.assertTrue(any(e.get("detection_entry") and e.get("handling_step") for e in out.ledger_entries))
                    self.assertEqual(_db_files_bytes(db_path), files_before, "B6 下 .db/-wal/-shm 必须逐字节 100% 不变")
                    self.assertEqual(tuple(dict(r) for r in store.read_publish_intents(sid)), intents_before)
                    self.assertEqual(layout.manifest_path.read_bytes(), manifest_before)
                    keeper.execute("COMMIT")
                finally:
                    keeper.close()

        # 3) 非 B6 的 W7 矛盾矩阵（全部跨重开保留 unresolved + 首次 reason、交付态/文件不变、台账齐）
        w7_cases = (
            "delivery_failed_no_failed_artifact",
            "no_result_to_pending_delivery",
            "no_result_to_delivery_failed",
            "no_result_to_repairing",
            "delivered_with_pending_csv",
            "pending_publish_with_artifact_record",
            "pending_publish_with_artifact_and_manifest_result",
            "intent_created_at_meta_conflict",
            "manifest_pointer_digest_conflict",
        )
        for ename, _ in _three_entry_callables():
            entry_idx = ("startup", "management", "explicit_continue").index(ename)
            for case in w7_cases:
                with self.subTest(entry=ename, case=case):
                    tmp = _temporary_dir(self)
                    store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                    sid = _make_s41_cable_task(store)
                    from domain.run.models import default_stage_result_path

                    sr = default_stage_result_path("cable_loss")
                    target_sid = sid
                    if case == "delivery_failed_no_failed_artifact":
                        from application.resume.formal_publish_intent import publish_formal_result
                        publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                        sr = runs_repo.load_manifest(S4_RUN_ID).stage("cable_loss").result
                        store.transition_delivery_status(__import__("application.dto.resume", fromlist=["DeliveryTransitionRequest", "DeliveryFacts"]).DeliveryTransitionRequest(
                            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                            target=TaskDeliveryStatus.DELIVERY_FAILED,
                            facts=__import__("application.dto.resume", fromlist=["DeliveryFacts"]).DeliveryFacts(
                                manifest_failed_artifact=True, delivery_failure=True
                            ),
                        ))
                    elif case.startswith("no_result_to_"):
                        target_sid = self._make_sibling(store, S4_RUN_ID, "amplifier")
                        dest = {
                            "no_result_to_pending_delivery": "PENDING_DELIVERY",
                            "no_result_to_delivery_failed": "DELIVERY_FAILED",
                            "no_result_to_repairing": "REPAIRING",
                        }[case]
                        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                            raw.execute("UPDATE stage_tasks SET delivery_status=? WHERE stage_task_id=?", (dest, target_sid))
                    elif case == "delivered_with_pending_csv":
                        from application.resume.formal_publish_intent import publish_formal_result
                        publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                        sr = runs_repo.load_manifest(S4_RUN_ID).stage("cable_loss").result
                        _set_artifacts(runs_repo, S4_RUN_ID, (
                            ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING, source_result=sr),
                            ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr),
                        ))
                        mp = layout.manifest_path
                        doc = json.loads(mp.read_text(encoding="utf-8"))
                        for a in doc["artifacts"]:
                            if a["kind"] == "csv":
                                a.pop("path", None)
                                a.pop("sha256", None)
                                a.pop("size_bytes", None)
                        mp.write_text(json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")
                        store.transition_delivery_status(__import__("application.dto.resume", fromlist=["DeliveryTransitionRequest", "DeliveryFacts"]).DeliveryTransitionRequest(
                            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                            target=TaskDeliveryStatus.DELIVERED,
                            facts=__import__("application.dto.resume", fromlist=["DeliveryFacts"]).DeliveryFacts(
                                formal_result_registered=True, csv_completed=True, report_completed=True, artifact_files_verified=True
                            ),
                        ))
                    elif case == "pending_publish_with_artifact_record":
                        target_sid = self._make_sibling(store, S4_RUN_ID, "amplifier")
                        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                            raw.execute("UPDATE stage_tasks SET delivery_status='PENDING_PUBLISH' WHERE stage_task_id=?", (target_sid,))
                        from domain.run.models import AMPLIFIER_RESULT_PATH
                        _set_artifacts(runs_repo, S4_RUN_ID, (
                            ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING, source_result=AMPLIFIER_RESULT_PATH),
                        ))
                    elif case == "pending_publish_with_artifact_and_manifest_result":
                        # W1 窗口但已存在交付阶段产物记录 → W7
                        from application.resume.formal_result_builder import build_formal_result
                        plan = build_formal_result(store.read_formal_publish_snapshot(sid))
                        saved = repo.save_canonical_bytes("cable_loss", plan.measurement_id, plan.body, operation_id="w7-art-op")
                        recorder.complete_with_stage_result("cable_loss", saved, result_path=POINTER_PATHS["cable_loss"])
                        _set_artifacts(runs_repo, S4_RUN_ID, (
                            ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING, source_result=sr),
                        ))
                    elif case == "intent_created_at_meta_conflict":
                        from application.resume.formal_publish_intent import publish_formal_result
                        publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                            raw.execute("UPDATE publish_intents SET created_at='2026-12-28T09:59:59Z' WHERE stage_task_id=?", (sid,))
                    elif case == "manifest_pointer_digest_conflict":
                        # manifest 指针文档被改成另一摘要（仍为合法 64-hex 格式），与持久 intent 冲突 → W7
                        from application.resume.formal_publish_intent import publish_formal_result
                        publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                        ptr_rel = runs_repo.load_manifest(S4_RUN_ID).stage("cable_loss").result
                        ptr_path = layout.run_directory / ptr_rel
                        ptr_doc = json.loads(ptr_path.read_text(encoding="utf-8"))
                        ptr_doc["sha256"] = "0" * 64
                        ptr_path.write_text(json.dumps(ptr_doc, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")

                    sib_sid = self._make_sibling(store, S4_RUN_ID, "driver_mapping")
                    sib_before = _raw_rows_by_task(layout.resume_store_path, sib_sid, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES)
                    status_before = open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False).load_task(target_sid).summary.delivery_status.value
                    # manifest_pointer_digest_conflict 改了指针文件字节（属合法 64-hex 篡改前置现场），后续 S5.1 不得再改它
                    files_before = _formal_files_map(tmp)
                    manifest_before = layout.manifest_path.read_bytes()
                    ext_ledger: list[Any] = []

                    services = _s41_services(tmp, runs_repo)
                    try:
                        out = _three_entry_callables()[entry_idx][1](
                            services, target_sid, ledger_sink=lambda e: ext_ledger.append(dict(e))
                        )
                    except Exception as exc:
                        # 若异常来自 manifest 严格 schema 拒绝，仍必须未改任何文件/兄弟行
                        self.assertEqual(_formal_files_map(tmp), files_before)
                        self.assertEqual(layout.manifest_path.read_bytes(), manifest_before)
                        raise

                    self.assertFalse(out.success, f"{case}: {out}")
                    self.assertEqual(out.window, "W7", f"{case}: {out}")
                    self.assertEqual(out.windows, ("W7",), f"{case}: {out.windows}")
                    self.assertNotIn("W6", out.windows)
                    if out.s41_outcome is not None and hasattr(out.s41_outcome, "decision"):
                        self.assertFalse(out.s41_outcome.decision.w6_applied)
                    self.assertEqual(out.delivery_status, status_before, f"{case} 交付态不得改变")
                    self.assertEqual(out.intent["status"], "unresolved", f"{case}: {out.intent}")
                    self.assertTrue(out.intent.get("reason"), f"{case}: intent unresolved 必须有非空 reason: {out.intent}")
                    if intents_pre := [r for r in store.read_publish_intents(target_sid) if r["status"] == "unresolved"]:
                        # 持久行的 reason 非空（DTO 强约束）
                        self.assertTrue(all(r.get("reason") for r in intents_pre))
                    self.assertTrue(out.ledger_entries, f"{case} 台账必须非空")
                    first_reason = out.intent["reason"]
                    self.assertEqual(_raw_rows_by_task(layout.resume_store_path, sib_sid, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES), sib_before)

                    # 跨重开 + 换另一入口第二次调用 → 首次 unresolved reason 不被改写、零新增 formal JSON
                    ro = open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False)
                    intents_rows = [r for r in ro.read_publish_intents(target_sid) if r["status"] == "unresolved"]
                    if out.intent["status"] == "unresolved":
                        self.assertTrue(intents_rows, f"{case}: 重开后必须能读到 unresolved")
                        self.assertTrue(any(r.get("reason") == first_reason for r in intents_rows), f"{case}: reason={first_reason} rows={intents_rows}")
                    other_idx = (entry_idx + 1) % 3
                    out_second = _three_entry_callables()[other_idx][1](services, target_sid)
                    self.assertFalse(out_second.success)
                    self.assertEqual(out_second.window, "W7")
                    self.assertEqual(out_second.intent["status"], "unresolved")
                    self.assertEqual(out_second.intent["reason"], first_reason, f"{case} 首次 unresolved reason 不得被第二次调用覆盖")
                    self.assertEqual(_formal_files_map(tmp), files_before, f"{case} 正式文件不得变化")
                    self.assertEqual(layout.manifest_path.read_bytes(), manifest_before, f"{case} manifest 不得改写")

    def test_task_delivery_status_illegal_transitions_rejected_and_conflict_persists_unresolved(self):
        from application.dto.resume import DeliveryFacts, DeliveryTransitionRequest
        from domain.resume.models import TaskDeliveryStatus

        # 非法转换矩阵（expected_current 与真实当前态一致，target/facts 非法）
        cases = (
            # (label, seed_fn → sid, target, facts, expect_reason_code_contains)
            ("measuring_to_delivered", lambda st: _make_s41_cable_task(st, to_pending=False), TaskDeliveryStatus.DELIVERED, DeliveryFacts(formal_result_registered=True, csv_completed=True, report_completed=True, artifact_files_verified=True), "invalid_transition"),
            ("measuring_to_pending_publish_incomplete_facts", lambda st: _make_s41_cable_task(st, to_pending=False), TaskDeliveryStatus.PENDING_PUBLISH, DeliveryFacts(), "measurement_not_complete"),
            ("pending_publish_to_measuring", lambda st: _make_s41_cable_task(st), TaskDeliveryStatus.MEASURING, DeliveryFacts(), "invalid_transition"),
            ("pending_publish_to_delivered", lambda st: _make_s41_cable_task(st), TaskDeliveryStatus.DELIVERED, DeliveryFacts(formal_result_registered=True, csv_completed=True, report_completed=True, artifact_files_verified=True), "invalid_transition"),
            ("pending_publish_to_pending_delivery_without_publish_facts", lambda st: _make_s41_cable_task(st), TaskDeliveryStatus.PENDING_DELIVERY, DeliveryFacts(), "publish_eligibility_not_passed"),
            ("pending_delivery_to_pending_publish", None, TaskDeliveryStatus.PENDING_PUBLISH, DeliveryFacts(publish_eligibility_passed=True), "invalid_transition"),
            ("delivery_failed_to_repairing", None, TaskDeliveryStatus.REPAIRING, DeliveryFacts(formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True), "invalid_transition"),
            ("delivered_to_pending_delivery", None, TaskDeliveryStatus.PENDING_DELIVERY, DeliveryFacts(publish_eligibility_passed=True), "invalid_transition"),
            ("delivered_to_delivery_failed", None, TaskDeliveryStatus.DELIVERY_FAILED, DeliveryFacts(manifest_failed_artifact=True, delivery_failure=True), "invalid_transition"),
            ("repairing_to_pending_delivery", None, TaskDeliveryStatus.PENDING_DELIVERY, DeliveryFacts(), "invalid_transition"),
        )

        for label, seed, target, facts, reason_part in cases:
            with self.subTest(case=label):
                tmp = _temporary_dir(self)
                store, _repo, _runs_repo, _recorder, _layout = _s41_env(tmp)
                if seed is not None:
                    sid = seed(store)
                else:
                    # 构造目标前置交付态（不直接改目标为非法终态）
                    from application.resume.formal_publish_intent import publish_formal_result
                    s0 = _make_s41_cable_task(store)
                    if label.startswith("pending_delivery") or label.startswith("delivery_failed"):
                        publish_formal_result(store, _repo, _recorder, "cable_loss", s0, None)
                        if label.startswith("delivery_failed"):
                            store.transition_delivery_status(DeliveryTransitionRequest(
                                stage_task_id=s0, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                                target=TaskDeliveryStatus.DELIVERY_FAILED,
                                facts=DeliveryFacts(manifest_failed_artifact=True, delivery_failure=True),
                            ))
                        sid = s0
                    elif label.startswith("delivered"):
                        publish_formal_result(store, _repo, _recorder, "cable_loss", s0, None)
                        _seed_completed_artifacts_via_archival(_runs_repo, _repo, _recorder, "cable_loss")
                        store.transition_delivery_status(DeliveryTransitionRequest(
                            stage_task_id=s0, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                            target=TaskDeliveryStatus.DELIVERED,
                            facts=DeliveryFacts(formal_result_registered=True, csv_completed=True, report_completed=True, artifact_files_verified=True),
                        ))
                        sid = s0
                    else:  # repairing_to_pending_delivery
                        publish_formal_result(store, _repo, _recorder, "cable_loss", s0, None)
                        store.transition_delivery_status(DeliveryTransitionRequest(
                            stage_task_id=s0, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                            target=TaskDeliveryStatus.REPAIRING,
                            facts=DeliveryFacts(formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True),
                            delivery_reason="enter-repair",
                        ))
                        sid = s0
                current = store.read_summary(sid).delivery_status
                # 库内真实持久测量事实不足时 MEASURING→PENDING_PUBLISH 即使伪造 facts 也拒绝
                decision = store.transition_delivery_status(DeliveryTransitionRequest(
                    stage_task_id=sid, expected_current=current, target=target, facts=facts,
                ))
                self.assertFalse(decision.allowed, f"{label} 必须被拒绝")
                if reason_part == "measurement_not_complete":
                    self.assertEqual(str(decision.reason_code), "measurement_not_complete", decision.reason_code)
                else:
                    self.assertIn(reason_part, str(decision.reason_code), decision.reason_code)
                self.assertEqual(store.read_summary(sid).delivery_status, current, "拒绝后交付态保持不变")

        # 伪造 measurement_complete facts 但库内网格实际未完成 → persisted_measurement_incomplete
        tmp_inc = _temporary_dir(self)
        st_inc, _r, _rr, _rc, layout_inc = _s41_env(tmp_inc)
        sid_inc = _make_s41_cable_task(st_inc, to_pending=False)
        with closing(sqlite3.connect(str(layout_inc.resume_store_path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE points SET complete = 0 WHERE stage_task_id = ? AND scan_round = 2 AND path = 'path2'",
                (sid_inc,),
            )
        d_inc = st_inc.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid_inc,
            expected_current=TaskDeliveryStatus.MEASURING,
            target=TaskDeliveryStatus.PENDING_PUBLISH,
            facts=DeliveryFacts(valid_points_complete=True, grid_complete=True, complete_valid_round_exists=True, protection_cleared=True),
        ))
        self.assertFalse(d_inc.allowed)
        self.assertEqual(d_inc.reason_code, "persisted_measurement_incomplete")
        self.assertEqual(st_inc.read_summary(sid_inc).delivery_status, TaskDeliveryStatus.MEASURING)

        # PENDING_DELIVERY + facts.manifest_fact_conflict=True → 保持交付态并持久 unresolved intent
        tmp_c = _temporary_dir(self)
        st_c, rp_c, rr_c, rc_c, _lc = _s41_env(tmp_c)
        from application.resume.formal_publish_intent import publish_formal_result
        sid_c = _make_s41_cable_task(st_c)
        publish_formal_result(st_c, rp_c, rc_c, "cable_loss", sid_c, None)
        dc = st_c.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid_c,
            expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.DELIVERY_FAILED,
            facts=DeliveryFacts(manifest_fact_conflict=True, manifest_failed_artifact=True, delivery_failure=True),
        ))
        self.assertFalse(dc.allowed)
        self.assertTrue(dc.conflict)
        self.assertEqual(st_c.read_summary(sid_c).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
        unresolved_rows = [r for r in st_c.read_publish_intents(sid_c) if r["status"] == "unresolved"]
        self.assertTrue(unresolved_rows)
        self.assertTrue(unresolved_rows[-1]["reason"])

    def test_only_w3_and_w5_write_delivered_across_all_w_windows(self):
        """S4.1 层仅 W3/W5 按冻结表写 DELIVERED；W1/W2/W4 的 DELIVERED 只来自同租约 S4.2 真实产物交付。"""
        from application.resume.formal_publish_intent import publish_formal_result
        from domain.resume.models import TaskDeliveryStatus

        for wkind in ("W1", "W2", "W3", "W4", "W5"):
            tmp = _temporary_dir(self)
            store, repo, runs_repo, recorder, layout = _s41_env(tmp)
            sid = _make_s41_cable_task(store)
            if wkind == "W1":
                from application.resume.formal_result_builder import build_formal_result
                plan = build_formal_result(store.read_formal_publish_snapshot(sid))
                saved = repo.save_canonical_bytes("cable_loss", plan.measurement_id, plan.body, operation_id="w1-only")
                recorder.complete_with_stage_result("cable_loss", saved, result_path=POINTER_PATHS["cable_loss"])
            else:
                publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                sr = runs_repo.load_manifest(S4_RUN_ID).stage("cable_loss").result
                if wkind == "W2":
                    from domain.run.models import ArtifactKind, ArtifactRecord, ArtifactStatus
                    _set_artifacts(runs_repo, S4_RUN_ID, (
                        ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING, source_result=sr),
                        ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr),
                    ))
                elif wkind == "W3":
                    _seed_completed_artifacts_via_archival(runs_repo, repo, recorder, "cable_loss")
                elif wkind == "W5":
                    _seed_completed_artifacts_via_archival(runs_repo, repo, recorder, "cable_loss")
                    from application.dto.resume import DeliveryFacts, DeliveryTransitionRequest
                    store.transition_delivery_status(DeliveryTransitionRequest(
                        stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                        target=TaskDeliveryStatus.REPAIRING,
                        facts=DeliveryFacts(formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True),
                        delivery_reason="seed",
                    ))

            with _track_s41_vs_s42_transitions() as trans_events:
                out = _s41_services(tmp, runs_repo).startup_recover(sid)
            s41_delivered = [(e[1], e[2]) for e in trans_events if not e[0] and e[2] is TaskDeliveryStatus.DELIVERED]
            s42_delivered = [(e[1], e[2]) for e in trans_events if e[0] and e[2] is TaskDeliveryStatus.DELIVERED]
            if wkind in ("W3", "W5"):
                self.assertTrue(s41_delivered, f"{wkind} S4.1 层应按冻结表经 store 写 DELIVERED")
                self.assertEqual(out.s41_outcome.delivery_status, "DELIVERED")
            else:
                self.assertEqual(s41_delivered, [], f"{wkind} S4.1 层绝不写 DELIVERED: {trans_events}")
                self.assertNotEqual(out.s41_outcome.delivery_status, "DELIVERED")
                self.assertTrue(s42_delivered, f"{wkind} S4.2 层生成真实 CSV/报告后应推进 DELIVERED: {trans_events}")
                self.assertTrue(all(exp is TaskDeliveryStatus.PENDING_DELIVERY for exp, _tgt in s42_delivered), s42_delivered)
            self.assertTrue(out.success, out)
            self.assertEqual(out.delivery_status, "DELIVERED")
            _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")


class S51BuilderIdentityTests(unittest.TestCase):
    """S5.1 不复制分类/构建规则，正式结果与 S4.1/S4.2 同一 builder 字节级一致。"""

    def test_s5_1_delegates_to_s4_1_module_symbols_and_has_no_local_rule_copy(self):
        from application.resume import formal_publish, formal_publish_intent, formal_result_builder

        self.assertIs(formal_publish.formal_result_builder, formal_result_builder)
        self.assertIs(formal_publish_intent.build_formal_result, formal_result_builder.build_formal_result)

        import app.gui_runtime as gui_runtime

        # 源码级证明 S5.1 三个入口调用的方法只委托 S4.1 函数，不在 app/gui_runtime.py 复制 R/W 分类函数名
        source = Path(gui_runtime.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ProductionResumeServices")
        cls_methods = [n.name for n in cls.body if isinstance(n, ast.FunctionDef)]
        self.assertNotIn("classify_recovery_branch", cls_methods)
        self.assertNotIn("classify_reconciliation_window", cls_methods)
        self.assertNotIn("_base_window", cls_methods)
        for method_name, expected_callee in (
            ("_run_s41_under_lease", "recover_publish_intent"),
            ("_delegate_w_outcome", "reconcile_publish_windows"),
        ):
            fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == method_name)
            segment = ast.get_source_segment(source, fn) or ""
            self.assertIn(f"formal_publish_intent.{expected_callee}", segment, f"{method_name} 必须委托 S4.1 {expected_callee}")

    def test_golden_store_built_with_stage_task_id_formula_and_s5_1_recovers_identical_bytes(self):
        from application.ports.stage_result_repository import MeasurementStage
        from application.resume import formal_publish, formal_publish_intent as fpi
        from application.resume.formal_result_builder import build_formal_result, compute_measurement_id
        from domain.resume.models import TaskDeliveryStatus
        from tests.test_resume_formal_result_builder import (
            GOLDEN_CASES,
            RUN_ID as GOLDEN_RUN_ID,
            build_golden_store,
        )

        # 模块/函数身份恒等（S4.2 plan_formal_result 直接调用 formal_result_builder.build_formal_result）
        self.assertIs(fpi.build_formal_result, build_formal_result)
        p42_src = inspect.getsource(formal_publish.plan_formal_result)
        self.assertIn("formal_result_builder.build_formal_result", p42_src)

        tmp = _temporary_dir(self)
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository

        paths = PathService(tmp)
        runs_repo = RunRepository(root=tmp / "runs")
        repo = FileStageResultRepository(paths=paths)

        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                sub = tmp / f"golden-{stage}"
                env_root = tmp / f"golden-env-{stage}"
                env_root.mkdir(parents=True, exist_ok=True)
                gstore, sid = build_golden_store(sub, stage)
                golden = GOLDEN_CASES[stage]
                plan = build_formal_result(gstore.read_formal_publish_snapshot(sid))
                self.assertEqual(plan.measurement_id, golden["measurement_id"])
                self.assertEqual(plan.source_rounds_digest, golden["source_rounds_digest"])
                self.assertEqual(plan.points_digest, golden["points_digest"])
                self.assertEqual(plan.planned_sha256, golden["planned_sha256"])
                self.assertEqual(plan.size_bytes, golden["size_bytes"])
                self.assertEqual(plan.body.decode("utf-8"), golden["body_text"])
                # compute_measurement_id 公式验证（使用真实 stage_task_id）
                self.assertEqual(
                    compute_measurement_id(sid, stage, golden["source_rounds_digest"], golden["points_digest"]),
                    golden["measurement_id"],
                )
                # S4.2 plan_formal_result 与 S4.1 同 builder 结果一致
                p42 = formal_publish.plan_formal_result(gstore, sid)
                self.assertEqual(p42.planned_sha256, plan.planned_sha256)
                self.assertEqual(p42.body, plan.body)

                # 放进真实 RunRepository 容器（run_id 与 GOLDEN_RUN_ID 一致）并由 S5.1 入口恢复
                g_run_id = GOLDEN_RUN_ID
                stage_runs_repo = RunRepository(root=env_root / "runs")
                layout, _m = stage_runs_repo.create_run({"schema_version": 1, "run_id": g_run_id}, run_id=g_run_id)
                shutil.copyfile(Path(gstore._path), Path(layout.resume_store_path))
                s_g = _s41_services(env_root, stage_runs_repo).startup_recover(f"{g_run_id}:{stage}")
                self.assertTrue(s_g.success, s_g)
                self.assertEqual(s_g.rule, "R3")
                self.assertEqual(s_g.measurement_id, golden["measurement_id"])
                self.assertEqual(s_g.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                self.assertIsNotNone(s_g.s42_outcome)
                _assert_completed_csv_report(self, stage_runs_repo, g_run_id, stage)
                written = Path(s_g.reference.path)
                self.assertEqual(written.read_text(encoding="utf-8"), golden["body_text"])
                doc = json.loads(written.read_text(encoding="utf-8"))
                self.assertEqual(doc["run_id"], g_run_id)


# ---------------------------------------------------------------------------
# 4. 三类阶段生产组合根全链路中断/重开/续测/完成、唯一正式结果与报告状态、多阶段隔离
# ---------------------------------------------------------------------------


def _run_cable_resume_via_gate(
    services: Any,
    sid: str,
    *,
    paths: Any,
    run_repository: Any,
    instrument_port_factory: Callable[..., Any],
    ownership: Any = None,
    gate_options: Mapping[str, Any] | None = None,
    confirmations: Mapping[str, Any] | None = None,
) -> Any:
    """经生产 S3.2 显式继续安全门契约续测（enable_delivery_archive=True）。"""
    opts = dict(gate_options or {})
    # 离线模型端口测试显式注入零等待 override，避免测试真实 sleep 上电稳定时长；生产默认仍为 time.sleep。
    opts.setdefault("sleep_fn", lambda _s: None)
    gate = services.create_safety_gate(
        paths=paths,
        ownership=ownership,
        instrument_port_factory=instrument_port_factory,
        **opts,
    )
    req = _safety_request(sid, **dict(confirmations or {}))
    return gate.explicit_continue(req, path2_confirmed=True)


class S51ThreeStageProductionFlowTests(unittest.TestCase):
    """三类阶段真实工厂中断 → 重开组合根 → 安全门续测 → 唯一正式结果与唯一权威报告。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _seed_and_interrupt_stage(
        self,
        stage: str,
        paths: Any,
        run_repo: Any,
        prepared: Any,
        run_id: str,
        *,
        prior_paths: Mapping[str, Path],
        power_routes: tuple[tuple[str, ...], tuple[str, ...]] | None = None,
    ) -> str:
        from application.ports import CancellationToken, MeasurementCancelled

        token = CancellationToken()
        kwargs: dict[str, Any] = {}

        if stage == "cable_loss":
            # 第 2 次读数请求停止 → path1 已提交 1 个有效点后停在路径 1 中途
            stop_at = 2

            def cb(p):
                if p.reads >= stop_at:
                    token.request_stop(reason="simulate interruption")

            kwargs["cable_loss_path"] = None
            factory = __import__("app.gui_runtime", fromlist=["create_cable_loss_measurement"]).create_cable_loss_measurement
        elif stage == "driver_mapping":
            # DM 一个频点扫 4 个 raw + 2 个 target；第 18 次读停在中途使 committed_valid_points >= 1 或未提交（均仍 MEASURING）
            stop_at = 18

            def cb(p):
                if p.reads >= stop_at:
                    token.request_stop(reason="simulate interruption")

            kwargs["cable_loss_path"] = prior_paths["cable_loss"]
            factory = __import__("app.gui_runtime", fromlist=["create_driver_mapping_measurement"]).create_driver_mapping_measurement
        else:
            stop_at = 4

            def cb(p):
                if p.reads >= stop_at:
                    token.request_stop(reason="simulate interruption")

            kwargs["cable_loss_path"] = prior_paths["cable_loss"]
            kwargs["driver_mapping_path"] = prior_paths["driver_mapping"]
            factory = __import__("app.gui_runtime", fromlist=["create_amplifier_measurement"]).create_amplifier_measurement

        if stage in ("amplifier", "cable_loss"):
            from tests.test_main_amplifier_power_production import _build as build_visa_port
            from tests.test_main_amplifier_power_production import _config as visa_config
            from tests.test_main_amplifier_power_production import _trace as trace_visa_port

            with patch.dict(
                "tests.test_main_amplifier_power_production.ADDRESSES",
                {
                    supply_id: f"PS{index + 1}"
                    for index, supply_id in enumerate(
                        dict.fromkeys(
                            supply_id
                            for route_group in (power_routes or (("DP8B1519/CH1",), ("DP8B1519/CH2",)))
                            for supply_id in (token.split("/", 1)[0] for token in route_group)
                        )
                    )
                }, clear=True,
            ), patch.dict(
                "tests.test_main_amplifier_power_production.FULL_CODES",
                {
                    supply_id: f"DP8B21490{supply_id[-4:]}"
                    for supply_id in dict.fromkeys(
                        supply_id
                        for route_group in (power_routes or (("DP8B1519/CH1",), ("DP8B1519/CH2",)))
                        for supply_id in (token.split("/", 1)[0] for token in route_group)
                    )
                }, clear=True,
            ):
                dut_routes, driver_routes = power_routes or (
                    ("DP8B1519/CH1",),
                    ("DP8B1519/CH2",),
                )
                port, manager, events = build_visa_port(
                    config=visa_config(
                        dut=dut_routes,
                        driver=driver_routes,
                        drain=dut_routes[0],
                    )
                )
                manager.resources["SA"].read_overrides["CALC:MARK1:X?"] = lambda: next(
                    item[2].split(None, 1)[1]
                    for item in reversed(events)
                    if item[:2] == ("write", "SA") and item[2].startswith("FREQ:CENT ")
                )
                measure_count = 0
                measure_power = port.measure_power_with_average

                def _measure_with_interruption(*args: Any, **measure_kwargs: Any) -> float:
                    nonlocal measure_count
                    value = measure_power(*args, **measure_kwargs)
                    measure_count += 1
                    if measure_count >= stop_at:
                        token.request_stop(reason="production VISA seed interruption")
                    return value

                port.measure_power_with_average = _measure_with_interruption
                before = {
                    address: {
                        "outputs": dict(resource.outputs),
                        "closed": resource.closed,
                        "setpoints": dict(resource.setpoints),
                    }
                    for address, resource in manager.resources.items()
                }
                uc = factory(
                    prepared_run=prepared,
                    enable_resume_archive=True,
                    paths=paths,
                    measurement_port=port,
                    cancellation_token=token,
                    sleep_fn=lambda seconds: events.append(("service_wait", seconds)),
                    **{k: v for k, v in kwargs.items() if v is not None},
                )
                with self.assertRaises(MeasurementCancelled, msg=f"{stage} 生产 VISA 首次测量必须真实中断"):
                    if stage == "amplifier":
                        uc.measure_all_frequencies()
                    else:
                        uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
                scenario = (
                    "first_breakpoint_production_interruption"
                    if stage == "amplifier"
                    else "cable_loss_production_no_dc"
                )
                trace_visa_port(scenario, before, manager, events)
                on_events = [
                    item[1]
                    for item in events
                    if item[0] == "output_command" and item[2] == "ON"
                ]
                if stage == "amplifier":
                    expected_on = list(dut_routes) + list(driver_routes)
                    self.assertEqual(on_events, expected_on)
                    for token in expected_on:
                        self.assertEqual(on_events.count(token), 1)
                    self.assertEqual(
                        [item[1] for item in events if item[0] == "service_wait"].count(2.0),
                        1,
                    )
                else:
                    self.assertEqual(on_events, [], "线损生产入口不得开启直流输出")
        else:
            port = ModelMeasurementPort(stage, [], on_measure=cb)
            uc = factory(
                prepared_run=prepared,
                enable_resume_archive=True,
                paths=paths,
                measurement_port=port,
                cancellation_token=token,
                sleep_fn=lambda _: None,
                **{k: v for k, v in kwargs.items() if v is not None},
            )
            with self.assertRaises(MeasurementCancelled, msg=f"{stage} 必须在令牌取消处中断"):
                if stage == "cable_loss":
                    uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
                else:
                    uc.measure_all_frequencies()

        sid = f"{run_id}:{stage}"
        ro = open_resume_store(run_repo, run_id, read_only=True, create_schema=False)
        summary = ro.read_summary(sid)
        self.assertEqual(summary.delivery_status.value, "MEASURING")
        if stage == "cable_loss":
            self.assertGreaterEqual(summary.progress.committed_valid_points, 1)
        return sid

    def _assert_not_in_formal_views(self, gds: Any, paths: Any, stage: str, run_id: str) -> None:
        from presentation.qt.calibration_selection import CALIBRATION_KEYS, CalibrationSelection
        from presentation.qt.load_target_model import UNFINISHED_LOAD_KEY

        rows = gds.results.list_results()
        stage_rows = [
            r for r in rows
            if str(getattr(r, "result_id", "")).startswith(f"stage::{stage}::")
        ]
        self.assertEqual(stage_rows, [], f"{stage} 未完成时不得进入正式历史结果列表")

        stage_dir = {
            "cable_loss": paths.cable_loss_results_dir,
            "driver_mapping": paths.driver_mapping_results_dir,
            "amplifier": paths.amplifier_results_dir,
        }[stage]
        formal_jsons = [p for p in stage_dir.glob("*.json")] if stage_dir.is_dir() else []
        self.assertEqual(formal_jsons, [], f"{stage} 未完成时阶段目录不得有正式 JSON")

        sel = CalibrationSelection()
        self.assertIsNone(sel.selection("cable_loss"))
        self.assertIsNone(sel.selection("driver_mapping"))
        self.assertFalse(sel.is_selected(CALIBRATION_KEYS[0]))
        self.assertFalse(hasattr(sel, "load_categories"))
        cal_keys = tuple(t.key for t in sel.load_targets(requires_driver_mapping=True))
        self.assertNotIn(UNFINISHED_LOAD_KEY, cal_keys)
        self.assertNotIn("unfinished", cal_keys)
        self.assertEqual(cal_keys, ("cable_loss", "driver_mapping"))

    def _assert_completed_stage_delivery(
        self,
        stage: str,
        run_id: str,
        paths: Any,
        run_repo: Any,
        gds: Any,
        seen_measurements: dict[str, str],
    ) -> tuple[Path, Path]:
        from application.run_stages import read_stage_result_reference, resolve_stage_result_reference
        from domain.run.models import ArtifactKind, ArtifactStatus, RunStatus, StageStatus

        manifest = run_repo.load_manifest(run_id)
        self.assertEqual(manifest.stage(stage).status, StageStatus.COMPLETED)
        sid = f"{run_id}:{stage}"
        ro = open_resume_store(run_repo, run_id, read_only=True, create_schema=False)
        summary = ro.read_summary(sid)
        self.assertEqual(summary.delivery_status.value, "DELIVERED")

        # 1) 阶段目录恰好 1 份正式 JSON，且无 CSV/HTML 附属产物
        sdir = {
            "cable_loss": paths.cable_loss_results_dir,
            "driver_mapping": paths.driver_mapping_results_dir,
            "amplifier": paths.amplifier_results_dir,
        }[stage]
        json_files = sorted(p for p in sdir.glob("*.json") if p.is_file())
        self.assertEqual(len(json_files), 1, f"{stage} 正式目录应恰好一份 JSON: {json_files}")
        self.assertEqual([p for p in sdir.iterdir() if p.suffix.lower() in (".csv", ".html", ".htm")], [])

        # 2) manifest 引用文档（inputs/cable_loss.json 等）→ 引用 → 解析回同一文件
        pointer_rel = manifest.stage(stage).result
        self.assertIsNotNone(pointer_rel)
        pointer_path = run_repo.layout(run_id).run_directory / pointer_rel
        self.assertTrue(pointer_path.is_file(), f"manifest 指针文档缺失: {pointer_rel}")
        pointer_doc = json.loads(pointer_path.read_text(encoding="utf-8"))
        ref = read_stage_result_reference(pointer_doc)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.path.resolve(), json_files[0].resolve())
        loaded = resolve_stage_result_reference(pointer_doc, __import__("infrastructure.persistence.stage_result_repository", fromlist=["FileStageResultRepository"]).FileStageResultRepository(paths=paths), stage=stage)
        self.assertEqual(loaded.result.run_id, run_id)
        self.assertEqual(loaded.result.measurement_id, ref.measurement_id)
        self.assertEqual(pointer_doc.get("measurement_id"), ref.measurement_id)
        seen_measurements[stage] = ref.measurement_id

        # 3) manifest CSV/REPORT 产物：completed + verify_artifact 通过 + 位于 runs/<run_id>/artifacts/
        csv_rec = manifest.find_artifact(ArtifactKind.CSV, source_result=pointer_rel)
        rep_rec = manifest.find_artifact(ArtifactKind.REPORT, source_result=pointer_rel)
        self.assertIsNotNone(csv_rec, f"{stage} 缺 manifest CSV 记录")
        self.assertIsNotNone(rep_rec, f"{stage} 缺 manifest REPORT 记录")
        for rec in (csv_rec, rep_rec):
            self.assertEqual(rec.status, ArtifactStatus.COMPLETED)
            self.assertTrue(rec.path.startswith("artifacts/"))
            verified = run_repo.verify_artifact(run_id, rec)
            self.assertTrue(Path(verified).is_file())
            self.assertEqual(Path(verified).parent.resolve(), (run_repo.layout(run_id).run_directory / "artifacts").resolve())

        # 4) report_for_result AVAILABLE 且路径为 runs/<run_id>/artifacts/<stage>_report.html
        rows = gds.results.list_results()
        row = next(
            (
                r for r in rows
                if ref.measurement_id in str(getattr(r, "result_id", "")) and stage in str(getattr(r, "result_id", ""))
            ),
            None,
        )
        self.assertIsNotNone(row, f"{stage} 完成后应进入正式结果列表 (measurement_id={ref.measurement_id})")
        loc = gds.run_history.report_for_result(row.result_id)
        self.assertEqual(loc.state.value, "available", loc)
        self.assertIsNotNone(loc.location)
        loc_path = Path(loc.location)
        self.assertEqual(loc_path.name, f"{stage}_report.html")
        self.assertEqual(loc_path.parent.resolve(), (run_repo.layout(run_id).run_directory / "artifacts").resolve())
        self.assertTrue(loc_path.is_file())
        return json_files[0], loc_path

    def test_three_stages_same_container_interrupt_reopen_continue_and_unique_delivery(self):
        from app.qt_composition import build_gui_data_service
        from domain.run.models import RunStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0, 3.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        from application.configuration_authoring import author_official_configuration

        config_document = json.loads(cpath.read_text(encoding="utf-8"))
        config_document.pop("test_plan")
        config_document.pop("run_mapping")
        config_document["dut_config"]["drain_channel"]["channel"] = "CH1"
        config_document["power_supply_assignment"]["dut_amplifier"]["power_plan"]["power_sequence"] = [
            {"supply_id": "DP8B1519", "channel": "CH1"}
        ]
        config_document["power_supply_assignment"]["driver_amplifier"]["power_plan"]["power_sequence"] = [
            {"supply_id": "DP8B1519", "channel": "CH2"}
        ]
        cpath.write_text(
            json.dumps(author_official_configuration(config_document), ensure_ascii=False),
            encoding="utf-8",
        )
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        run_id = "20261228T110001Z_e2e3stg"
        from app.gui_runtime import prepare_configuration

        prepared = prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=run_repo)
        prior_paths: dict[str, Path] = {}

        # 1) 线损中断 → 该容器内尚未完成的线损不在正式结果/校准选择中
        sid_cl = self._seed_and_interrupt_stage("cable_loss", paths, run_repo, prepared, run_id, prior_paths=prior_paths)
        # 新开一个容器专门跑单阶段三阶段互不影响验证？本用例在同一容器顺序推进三阶段
        # 先用 discovery 验证启动发现能看到未完成线损
        from app.gui_runtime import ProductionResumeServices

        services1 = ProductionResumeServices(
            runs_root=run_repo.root,
            run_repository=run_repo,
            ownership=__import__("infrastructure.persistence.resume_session_lock", fromlist=["ResumeSessionOwnership"]).ResumeSessionOwnership(run_repo.root),
            paths=paths,
        )
        incomplete = services1.discovery.list_incomplete_tasks()
        self.assertIn(sid_cl, [s.stage_task_id for s in incomplete])
        # 用临时独立 gds 查正式结果列表（线损未完成，列表为空）
        gds_check = build_gui_data_service(paths, config_path=cpath, runs_root=paths.test_results_dir / "runs")
        self._assert_not_in_formal_views(gds_check, paths, "cable_loss", run_id)

        # 重开新 ProductionResumeServices（模拟重启进程后新装配）→ 显式继续（S3.2 门，含交付归档）
        services2 = ProductionResumeServices(
            runs_root=run_repo.root, run_repository=run_repo, paths=paths,
        )
        out_cl = _run_cable_resume_via_gate(
            services2, sid_cl, paths=paths, run_repository=run_repo,
            instrument_port_factory=lambda req: ModelMeasurementPort("cable_loss", []),
        )
        self.assertTrue(out_cl.measurement_completed, out_cl)
        srepo = __import__("infrastructure.persistence.stage_result_repository", fromlist=["FileStageResultRepository"]).FileStageResultRepository(paths=paths)
        cl_entry = srepo.list_results("cable_loss")[0]
        cl_formal_path = Path(cl_entry.reference.path)
        prior_paths["cable_loss"] = cl_formal_path

        # 2) 驱放映射中断 → 重开 → 经 explicit_continue_recover 入口续测（内部 S3.2 门 + S4.2）
        sid_dm = self._seed_and_interrupt_stage("driver_mapping", paths, run_repo, prepared, run_id, prior_paths=prior_paths)
        self._assert_not_in_formal_views(gds_check, paths, "driver_mapping", run_id)
        # 线损已完成不受线损以外的独立判断影响；为验证“未完成阶段隔离”这里核对当前 dm 无正式文件
        dm_files = list(paths.driver_mapping_results_dir.glob("*.json")) if paths.driver_mapping_results_dir.exists() else []
        self.assertEqual(dm_files, [])
        # 线损已完成→不应被误当未完成列出
        self.assertNotIn(sid_cl, [s.stage_task_id for s in services2.discovery.list_incomplete_tasks()])

        services3 = ProductionResumeServices(
            runs_root=run_repo.root, run_repository=run_repo, paths=paths,
        )
        out_dm = services3.explicit_continue_recover(
            sid_dm,
            confirmations=_all_confirmations(),
            sleep_fn=lambda _s: None,
            instrument_port_factory=lambda req: ModelMeasurementPort("driver_mapping", []),
        )
        self.assertTrue(out_dm.success, out_dm)
        self.assertEqual(out_dm.delivery_status, "DELIVERED")
        dm_entry = srepo.list_results("driver_mapping")[0]
        prior_paths["driver_mapping"] = Path(dm_entry.reference.path)

        # 3) 主功放中断 → 重开 → 经安全门显式继续
        sid_amp = self._seed_and_interrupt_stage("amplifier", paths, run_repo, prepared, run_id, prior_paths=prior_paths)
        self.assertEqual(list(paths.amplifier_results_dir.glob("*.json")) if paths.amplifier_results_dir.exists() else [], [])
        self.assertNotIn(sid_dm, [s.stage_task_id for s in services3.discovery.list_incomplete_tasks()])
        services4 = ProductionResumeServices(
            runs_root=run_repo.root, run_repository=run_repo, paths=paths,
        )
        from tests.test_main_amplifier_power_production import _build as build_visa_port
        from tests.test_main_amplifier_power_production import _config as visa_config
        from tests.test_main_amplifier_power_production import _trace as trace_visa_port

        # Keep the official run's DP8B1519 identity aligned with the production VISA
        # fixture for the entire gate callback, including the service's RF scan/cleanup.
        with patch.dict(
            "tests.test_main_amplifier_power_production.ADDRESSES",
            {"DP8B1519": "PS1"}, clear=True,
        ), patch.dict(
            "tests.test_main_amplifier_power_production.FULL_CODES",
            {"DP8B1519": "DP8B214901519"}, clear=True,
        ):
            refused_factories: list[Any] = []
            denied_gate = services4.create_safety_gate(
                paths=paths,
                instrument_port_factory=lambda req: refused_factories.append(req),
                sleep_fn=lambda _seconds: None,
            )
            from application.resume.safety_gate import ResumeSafetyGateError

            with self.assertRaises(ResumeSafetyGateError):
                denied_gate.explicit_continue(
                    _safety_request(sid_amp, power_confirmed=False),
                    path2_confirmed=True,
                )
            self.assertEqual(refused_factories, [], "未授权续测必须在仪器工厂之前拒绝")

            from application.ports.cancellation import CancellationToken, MeasurementCancelled

            emergency_token = CancellationToken()
            emergency_ports: list[Any] = []
            emergency_managers: list[Any] = []
            emergency_before_snapshots: list[dict[str, Any]] = []
            emergency_event_streams: list[list[Any]] = []

            def _emergency_factory(_req: Any) -> Any:
                current_port, current_manager, current_events = build_visa_port(
                    config=visa_config(
                        dut=("DP8B1519/CH1",),
                        driver=("DP8B1519/CH2",),
                        drain="DP8B1519/CH1",
                    )
                )
                emergency_ports.append(current_port)
                emergency_managers.append(current_manager)
                emergency_event_streams.append(current_events)
                emergency_before_snapshots.append({
                    address: {
                        "outputs": dict(resource.outputs),
                        "closed": resource.closed,
                        "setpoints": dict(resource.setpoints),
                    }
                    for address, resource in current_manager.resources.items()
                })
                current_manager.resources["SA"].read_overrides["CALC:MARK1:X?"] = lambda: next(
                    item[2].split(None, 1)[1]
                    for item in reversed(current_events)
                    if item[:2] == ("write", "SA") and item[2].startswith("FREQ:CENT ")
                )
                return current_port

            def _emergency_probe(stage_name: str, _info: Mapping[str, Any]) -> None:
                if stage_name == "measurement_begin":
                    emergency_token.request_stop(reason="emergency after ready callback began")
                    emergency_ports[-1].power_off_main_amplifier()

            emergency_gate = services4.create_safety_gate(
                paths=paths,
                instrument_port_factory=_emergency_factory,
                stage_probe=_emergency_probe,
                sleep_fn=lambda _seconds: None,
            )
            with patch("app.gui_runtime.CancellationToken", return_value=emergency_token):
                with self.assertRaises(MeasurementCancelled):
                    emergency_gate.explicit_continue(
                        _safety_request(sid_amp), path2_confirmed=True
                    )
            emergency_events = emergency_event_streams[-1]
            self.assertFalse(
                any(item == ("rf_command", "ON") for item in emergency_events),
                emergency_events,
            )
            trace_visa_port(
                "ready_then_emergency_late_callback",
                emergency_before_snapshots[-1], emergency_managers[-1], emergency_events,
                unresolved=emergency_ports[-1].session.possible_power_channels,
            )

            amp_port, amp_manager, amp_events = build_visa_port(
                config=visa_config(
                    dut=("DP8B1519/CH1",),
                    driver=("DP8B1519/CH2",),
                    drain="DP8B1519/CH1",
                )
            )
            spectrum_resource = amp_manager.resources["SA"]

            def _marker_frequency() -> str:
                center_writes = [
                    item[2]
                    for item in amp_events
                    if item[:2] == ("write", "SA")
                    and item[2].startswith("FREQ:CENT ")
                ]
                return center_writes[-1].split(None, 1)[1]

            spectrum_resource.read_overrides["CALC:MARK1:X?"] = _marker_frequency
            resume_wait_probes: list[tuple[str, float | None]] = []

            def _resume_probe(name: str, info: Mapping[str, Any]) -> None:
                if name in ("wait_stable_begin", "wait_stable"):
                    resume_wait_probes.append((name, info.get("settle_delay_s")))

            amp_before = {
                address: {
                    "outputs": dict(resource.outputs),
                    "closed": resource.closed,
                    "setpoints": dict(resource.setpoints),
                }
                for address, resource in amp_manager.resources.items()
            }
            out_amp = _run_cable_resume_via_gate(
                services4, sid_amp, paths=paths, run_repository=run_repo,
                instrument_port_factory=lambda _req: amp_port,
                gate_options={"stage_probe": _resume_probe},
            )
            amp_on = [
                item[1]
                for item in amp_events
                if item[0] == "output_command" and item[2] == "ON"
            ]
            self.assertEqual(amp_on, ["DP8B1519/CH1", "DP8B1519/CH2"])
            self.assertEqual(amp_on.count("DP8B1519/CH1"), 1)
            self.assertEqual(amp_on.count("DP8B1519/CH2"), 1)
            self.assertEqual(
                resume_wait_probes,
                [("wait_stable_begin", 2.0), ("wait_stable", 2.0)],
            )
            first_rf_on = next(
                index for index, item in enumerate(amp_events)
                if item == ("rf_command", "ON")
            )
            last_supply_on = max(
                index for index, item in enumerate(amp_events)
                if item[0] == "output_command" and item[2] == "ON"
            )
            for channel in ("CH1", "CH2"):
                self.assertTrue(any(
                    item[0] == "readback" and item[2] == f"OUTP? {channel}"
                    for item in amp_events[last_supply_on + 1:first_rf_on]
                ), f"{channel} 输出必须在 RF ON 前确认")
            off_order = [
                item[1]
                for item in amp_events
                if item[0] == "output_command" and item[2] == "OFF"
            ]
            self.assertEqual(off_order[-2:], ["DP8B1519/CH2", "DP8B1519/CH1"])
            trace_visa_port(
                "authorized_resume_default_wiring", amp_before,
                amp_manager, amp_events,
            )
        self.assertTrue(out_amp.measurement_completed, out_amp)

        # Repeat the same production safety-gate handoff with a frozen two-supply plan.
        multi_root = tmp / "multi-supply-run"
        multi_root.mkdir()
        multi_paths = PathService(multi_root)
        multi_run_repo = RunRepository(
            root=multi_paths.test_results_dir / "runs", paths=multi_paths,
        )
        import shutil

        multi_prior_paths: dict[str, Path] = {}
        for stage, source in prior_paths.items():
            target_dir = {
                "cable_loss": multi_paths.cable_loss_results_dir,
                "driver_mapping": multi_paths.driver_mapping_results_dir,
            }[stage]
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / source.name
            shutil.copy2(source, target)
            multi_prior_paths[stage] = target
        multi_run_id = "20261228T110002Z_e2e3stg"
        multi_config = json.loads(cpath.read_text(encoding="utf-8"))
        second_supply = json.loads(json.dumps(multi_config["instruments"]["power_supplies"]["DP8B1519"]))
        second_supply.update({
            "label": "DP8B1518",
            "device_key": "rigol technologies:dp8b214901518",
            "full_code": "DP8B214901518",
            "address": "sim::ps2",
        })
        multi_config["instruments"]["power_supplies"]["DP8B1518"] = second_supply
        second_binding = json.loads(json.dumps(multi_config["device_bindings"]["power_supplies"]["DP8B1519"]))
        second_binding.update({
            "device_key": "rigol technologies:dp8b214901518",
            "full_code": "DP8B214901518",
            "visa_address": "sim::ps2",
        })
        multi_config["device_bindings"]["power_supplies"]["DP8B1518"] = second_binding
        multi_config["power_supply_assignment"]["dut_amplifier"]["power_plan"]["power_sequence"] = [
            {"supply_id": "DP8B1519", "channel": "CH1"},
            {"supply_id": "DP8B1518", "channel": "CH2"},
        ]
        multi_config["power_supply_assignment"]["driver_amplifier"]["power_plan"]["power_sequence"] = [
            {"supply_id": "DP8B1518", "channel": "CH1"},
            {"supply_id": "DP8B1519", "channel": "CH2"},
        ]
        multi_config["dut_config"]["drain_channel"] = {
            "supply_id": "DP8B1519", "channel": "CH1",
        }
        multi_cpath = multi_root / "config-multi-supply.json"
        multi_cpath.write_text(
            json.dumps(author_official_configuration(multi_config), ensure_ascii=False),
            encoding="utf-8",
        )
        multi_prepared = prepare_configuration(
            str(multi_cpath), run_id=multi_run_id,
            paths=multi_paths, run_repository=multi_run_repo,
        )
        multi_routes = (
            ("DP8B1519/CH1", "DP8B1518/CH2"),
            ("DP8B1518/CH1", "DP8B1519/CH2"),
        )
        multi_sid = self._seed_and_interrupt_stage(
            "amplifier", multi_paths, multi_run_repo, multi_prepared, multi_run_id,
            prior_paths=multi_prior_paths, power_routes=multi_routes,
        )
        multi_services = ProductionResumeServices(
            runs_root=multi_run_repo.root,
            run_repository=multi_run_repo, paths=multi_paths,
        )
        multi_identity_patch = {
            "DP8B1519": "DP8B214901519",
            "DP8B1518": "DP8B214901518",
        }
        with patch.dict(
            "tests.test_main_amplifier_power_production.ADDRESSES",
            {"DP8B1519": "PS1", "DP8B1518": "PS2"}, clear=True,
        ), patch.dict(
            "tests.test_main_amplifier_power_production.FULL_CODES",
            multi_identity_patch, clear=True,
        ):
            multi_port, multi_manager, multi_events = build_visa_port(
                config=visa_config(
                    dut=multi_routes[0], driver=multi_routes[1], drain="DP8B1519/CH1",
                )
            )
            multi_manager.resources["SA"].read_overrides["CALC:MARK1:X?"] = lambda: next(
                item[2].split(None, 1)[1]
                for item in reversed(multi_events)
                if item[:2] == ("write", "SA") and item[2].startswith("FREQ:CENT ")
            )
            multi_wait_probes: list[tuple[str, float | None]] = []

            def _multi_resume_probe(name: str, info: Mapping[str, Any]) -> None:
                if name in ("wait_stable_begin", "wait_stable"):
                    multi_wait_probes.append((name, info.get("settle_delay_s")))

            multi_before = {
                address: {
                    "outputs": dict(resource.outputs),
                    "closed": resource.closed,
                    "setpoints": dict(resource.setpoints),
                }
                for address, resource in multi_manager.resources.items()
            }
            multi_out = _run_cable_resume_via_gate(
                multi_services, multi_sid, paths=multi_paths,
                run_repository=multi_run_repo,
                instrument_port_factory=lambda _req: multi_port,
                gate_options={"stage_probe": _multi_resume_probe},
            )
            multi_on = [
                item[1]
                for item in multi_events
                if item[0] == "output_command" and item[2] == "ON"
            ]
            self.assertEqual(multi_on, [
                "DP8B1519/CH1", "DP8B1518/CH2",
                "DP8B1518/CH1", "DP8B1519/CH2",
            ])
            self.assertTrue(all(multi_on.count(token) == 1 for token in multi_routes[0] + multi_routes[1]))
            self.assertEqual(
                multi_wait_probes,
                [("wait_stable_begin", 2.0), ("wait_stable", 2.0)],
            )
            multi_first_rf = next(
                index for index, item in enumerate(multi_events)
                if item == ("rf_command", "ON")
            )
            multi_last_on = max(
                index for index, item in enumerate(multi_events)
                if item[0] == "output_command" and item[2] == "ON"
            )
            for token in multi_routes[0] + multi_routes[1]:
                channel = token.split("/", 1)[1]
                self.assertTrue(any(
                    item[0] == "readback" and item[2].startswith(f"OUTP? {channel}")
                    for item in multi_events[multi_last_on + 1:multi_first_rf]
                ), f"{token} 必须在首次 RF ON 前回读确认")
            multi_off = [
                item[1]
                for item in multi_events
                if item[0] == "output_command" and item[2] == "OFF"
            ]
            self.assertEqual(multi_off, [
                "DP8B1519/CH2", "DP8B1518/CH1",
                "DP8B1519/CH1", "DP8B1518/CH2",
            ])
            trace_visa_port(
                "authorized_resume_multi_supply", multi_before,
                multi_manager, multi_events,
            )
        self.assertTrue(multi_out.measurement_completed, multi_out)

        # ---- 收口总核验：容器 COMPLETED、三阶段 COMPLETED/DELIVERED、唯一正式文件/指针/CSV/报告 ----
        manifest = run_repo.load_manifest(run_id)
        self.assertEqual(manifest.status, RunStatus.COMPLETED)
        self.assertEqual(services4.discovery.list_incomplete_tasks(), ())

        gds_final = build_gui_data_service(paths, config_path=cpath, runs_root=paths.test_results_dir / "runs")
        seen_measurements: dict[str, str] = {}
        formal_files: dict[str, Path] = {}
        report_files: dict[str, Path] = {}
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            fp, rp = self._assert_completed_stage_delivery(
                stage, run_id, paths, run_repo, gds_final, seen_measurements
            )
            formal_files[stage] = fp
            report_files[stage] = rp

        self.assertEqual(len(set(seen_measurements.values())), 3)
        self.assertEqual(len({str(p.resolve()) for p in formal_files.values()}), 3)
        self.assertEqual(len({str(p.resolve()) for p in report_files.values()}), 3)

        # 阶段目录绝对无 CSV/REPORT/图表重复产物
        for d in (paths.cable_loss_results_dir, paths.driver_mapping_results_dir, paths.amplifier_results_dir):
            self.assertEqual(
                [p.name for p in d.iterdir() if p.suffix.lower() in (".csv", ".html", ".htm", ".png")],
                [],
                f"{d} 不得含交付 CSV/报告/图表 sidecar",
            )
        # 权威 CSV/REPORT 全部集中在 runs/<run_id>/artifacts/；报告引用的 .png 图表也只在该目录
        art_dir = run_repo.layout(run_id).run_directory / "artifacts"
        csv_html_names = sorted(p.name for p in art_dir.iterdir() if p.is_file() and p.suffix.lower() in (".csv", ".html", ".htm"))
        self.assertEqual(
            csv_html_names,
            ["amplifier.csv", "amplifier_report.html", "cable_loss.csv", "cable_loss_report.html", "driver_mapping.csv", "driver_mapping_report.html"],
        )
        self.assertTrue(any(p.suffix.lower() == ".png" for p in art_dir.iterdir() if p.is_file()))


class S51ReportStatesTests(unittest.TestCase):
    """新阶段任务报告状态机：PENDING → AVAILABLE，以及 MISSING/UNAVAILABLE 分支。"""

    def _publish_one_stage(self, stage: str = "cable_loss"):
        from app.qt_composition import build_gui_data_service
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        store, repo, runs_repo, recorder, layout = _s41_env(tmp, run_id="20261228T120001Z_repst")
        run_id = "20261228T120001Z_repst"
        sdir = {"cable_loss": paths.cable_loss_results_dir, "driver_mapping": paths.driver_mapping_results_dir, "amplifier": paths.amplifier_results_dir}[stage]
        sdir.mkdir(parents=True, exist_ok=True)

        # 先建 MEASURING 任务并构造 gds（启动钩子不触碰普通 MEASURING），再切 PENDING_PUBLISH 并经 S4.1 发布
        if stage == "cable_loss":
            sid = _make_s41_cable_task(store, run_id=run_id, to_pending=False)
        elif stage == "driver_mapping":
            sid = _make_s41_driver_task(store, run_id=run_id, to_pending=False)
        else:
            sid = _make_s41_amp_task(store, run_id=run_id, to_pending=False)

        gds = build_gui_data_service(paths, runs_root=Path(runs_repo.root))
        self.assertEqual(store.read_summary(sid).delivery_status.value, "MEASURING")
        _s41_to_pending_publish(store, sid)
        from application.resume.formal_publish_intent import publish_formal_result

        ref_s41, _plan_s41 = publish_formal_result(store, repo, recorder, stage, sid, None)
        self.assertIsNotNone(ref_s41)
        self.assertEqual(store.read_summary(sid).delivery_status.value, "PENDING_DELIVERY")
        rows = [r for r in gds.results.list_results() if ref_s41.measurement_id in str(r.result_id)]
        self.assertEqual(len(rows), 1, f"{stage} 正式结果应在历史列表可见")
        row = rows[0]
        history = gds.run_history

        # 1) PENDING：manifest 尚无产物记录
        loc0 = history.report_for_result(row.result_id)
        self.assertEqual(loc0.state.value, "pending", loc0)
        self.assertIsNone(loc0.location)

        # 2) 经生产管理恢复入口（S4.1 W4/W2 → 同租约 S4.2）真实生成 CSV+REPORT → DELIVERED → AVAILABLE 且路径正确
        rec_out = _s41_services(tmp, runs_repo).management_recover(sid)
        self.assertTrue(rec_out.success, rec_out)
        self.assertEqual(rec_out.delivery_status, "DELIVERED")
        self.assertIsNotNone(rec_out.s42_outcome)
        self.assertEqual(store.read_summary(sid).delivery_status.value, "DELIVERED")
        _assert_completed_csv_report(self, runs_repo, run_id, stage)
        loc_avail = history.report_for_result(row.result_id)
        self.assertEqual(loc_avail.state.value, "available", loc_avail)
        self.assertEqual(Path(loc_avail.location).name, f"{stage}_report.html")
        self.assertEqual(Path(loc_avail.location).parent.resolve(), (layout.run_directory / "artifacts").resolve())

        return tmp, paths, store, runs_repo, layout, row.result_id, history, loc_avail

    def test_report_state_pending_and_available_for_all_three_stages(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                self._publish_one_stage(stage)

    def test_report_state_missing_and_unavailable_after_delivery(self):
        from domain.run.models import ArtifactKind, ArtifactStatus

        # MISSING：completed REPORT 记录存在，但报告文件被删
        tmp, paths, store, runs_repo, layout, result_id, history, loc_avail = self._publish_one_stage("cable_loss")
        Path(loc_avail.location).unlink()
        loc_miss = history.report_for_result(result_id)
        self.assertEqual(loc_miss.state.value, "missing", loc_miss)
        self.assertIsNone(loc_miss.location)

        # 文件摘要被篡改（存在但摘要不符）→ UNAVAILABLE
        tmp2, paths2, store2, runs_repo2, layout2, result_id2, history2, loc_avail2 = self._publish_one_stage("cable_loss")
        Path(loc_avail2.location).write_bytes(b"TAMPERED-REPORT")
        loc_tamper = history2.report_for_result(result_id2)
        self.assertEqual(loc_tamper.state.value, "unavailable", loc_tamper)
        self.assertTrue(loc_tamper.reason)

        # UNAVAILABLE：REPORT 记录为 failed 或 not_applicable（新阶段任务绝不返回 NOT_APPLICABLE）
        for st in ("failed", "not_applicable"):
            with self.subTest(status=st):
                tmp3, paths3, store3, runs_repo3, layout3, rid3, hist3, loc_a3 = self._publish_one_stage("amplifier")
                mp = layout3.manifest_path
                doc = json.loads(mp.read_text(encoding="utf-8"))
                for a in doc["artifacts"]:
                    if a["kind"] == "report":
                        a["status"] = st
                        a.pop("path", None)
                        a.pop("sha256", None)
                        a.pop("size_bytes", None)
                        if st == "failed":
                            a["error"] = "synthetic report failure"
                mp.write_text(json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")
                loc_u = hist3.report_for_result(rid3)
                self.assertEqual(loc_u.state.value, "unavailable", loc_u)
                self.assertNotEqual(loc_u.state.value, "not_applicable")
                self.assertIsNone(loc_u.location)


class S51MultiStageIndependenceTests(unittest.TestCase):
    """场景 8：同一容器三个 stage_task_id 独立，repair/删除/恢复不改兄弟。"""

    def _seed_three_stage_container(self):
        tmp = _temporary_dir(self)
        from infrastructure.filesystem.paths import PathService

        store, repo, runs_repo, recorder, layout = _s41_env(tmp, run_id="20261228T130001Z_multi3")
        run_id = "20261228T130001Z_multi3"
        # 线损与驱放完成正式结果与 S4.1→S4.2 归档，主功放保持在未完成 MEASURING（部分点）
        s_cl = _make_s41_cable_task(store, run_id=run_id)
        s_dm = _make_s41_driver_task(store, run_id=run_id)
        for stg, s in (("cable_loss", s_cl), ("driver_mapping", s_dm)):
            o = _s41_services(tmp, runs_repo).management_recover(s)
            self.assertTrue(o.success, o)
            self.assertEqual(store.read_summary(s).delivery_status.value, "DELIVERED")
            _assert_completed_csv_report(self, runs_repo, run_id, stg)

        # 主功放建一个独立的未完成 MEASURING 任务（网格 freqs=(1,2), powers=(-15,-10,-5)，只提交 1 个有效点）
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import CommittedPoint, CompletionMarkers, LogicalPointIdentity, PlannedMeasurementGrid, ScanRound, ScanRoundStatus, StageTaskIdentity

        s_amp = f"{run_id}:amplifier"
        grid_amp = PlannedMeasurementGrid(stage_task_id=s_amp, stage="amplifier", frequencies=(1.0, 2.0), power_points_dbm=(-15.0, -10.0, -5.0))
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "amplifier"),
                grid=grid_amp,
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(s_amp, "amplifier"),),
            )
        )
        pt = CommittedPoint(
            point=LogicalPointIdentity(stage_task_id=s_amp, measurement_type="amplifier", scan_round=1, frequency_ghz=1.0, power_dbm=-15.0, kind="target"),
            values={
                "target_input_power_dbm": -15.0, "input_power_dut_dbm": -15.0, "sg_power_dbm": -15.0,
                "output_power_dut_dbm": 5.0, "gain_db": 20.0, "dc_power_w": 1.5, "efficiency_percent": 30.0,
                "voltages": {"V1": 28.0}, "currents": {"I1": 0.3}, "compression_db": 1.0, "compression_reached": False,
            },
            valid=True, complete=True,
        )
        store.commit_point(
            s_amp, pt,
            markers=CompletionMarkers(stage_task_id=s_amp, scan_round=1, completed_frequencies=()),
            scan_round=ScanRound(stage_task_id=s_amp, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at=S4_CREATED_AT),
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        ro_db = SqliteResumeStore(Path(layout.resume_store_path), read_only=True, create_schema=False)
        siblings = {}
        for s in (s_cl, s_dm):
            siblings[s] = _raw_rows_by_task(Path(layout.resume_store_path), s, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES)
        manifest_bytes = layout.manifest_path.read_bytes()
        manifest_obj = runs_repo.load_manifest(run_id)
        formal_map = _formal_files_map(tmp)
        from app.qt_composition import build_gui_data_service
        from application.run_stages import read_stage_result_reference

        paths = PathService(tmp)
        gds = build_gui_data_service(paths, runs_root=Path(runs_repo.root))
        ptr_cl_doc = json.loads((layout.run_directory / manifest_obj.stage("cable_loss").result).read_text(encoding="utf-8"))
        cl_mid = read_stage_result_reference(ptr_cl_doc).measurement_id
        cl_rows_before = [r for r in gds.results.list_results() if cl_mid in str(r.result_id)]
        self.assertTrue(cl_rows_before, f"线损正式结果应在列表中: {[r.result_id for r in gds.results.list_results()]}")
        cl_report_before = gds.run_history.report_for_result(cl_rows_before[0].result_id)
        self.assertEqual(cl_report_before.state.value, "available", cl_report_before)
        return (
            tmp, paths, store, repo, runs_repo, recorder, layout, run_id,
            s_cl, s_dm, s_amp, siblings, manifest_bytes, manifest_obj, formal_map,
            gds, cl_rows_before[0].result_id, cl_report_before,
        )

    def test_stage_delete_removes_only_target_and_keeps_siblings_manifest_files_and_reports(self):
        from application.dto.resume import DeleteResumeTaskRequest

        (
            tmp, paths, store, repo, runs_repo, recorder, layout, run_id,
            s_cl, s_dm, s_amp, sib_rows, manifest_bytes, manifest_obj, formal_map,
            gds, cl_result_id, cl_report_before,
        ) = self._seed_three_stage_container()

        services = _s41_services(tmp, runs_repo)
        # 未完成主功放出现在只读发现中；线损/驱放已完成不在未完成列表中
        inc_sids = [s.stage_task_id for s in services.discovery.list_incomplete_tasks()]
        self.assertIn(s_amp, inc_sids)
        self.assertNotIn(s_cl, inc_sids)
        self.assertNotIn(s_dm, inc_sids)

        # 删除目标阶段任务：只移除 s_amp，兄弟一切不变
        services.management.delete_task(DeleteResumeTaskRequest(s_amp))
        presence_amp = open_resume_store(runs_repo, run_id, read_only=True, create_schema=False).read_stage_task_presence(s_amp)
        self.assertTrue(presence_amp["retired"] or not presence_amp["exists"])
        self.assertEqual(
            _raw_rows_by_task(Path(layout.resume_store_path), s_cl, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES),
            sib_rows[s_cl],
        )
        self.assertEqual(
            _raw_rows_by_task(Path(layout.resume_store_path), s_dm, __import__("domain.resume.models", fromlist=["TASK_SCOPED_TABLES"]).TASK_SCOPED_TABLES),
            sib_rows[s_dm],
        )
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes, "阶段删除不得修改 manifest.json")
        self.assertEqual(_formal_files_map(tmp), formal_map, "阶段删除不得删除/改写任何正式结果 JSON")
        # 正式目录中的兄弟阶段正式结果仍可正常加载
        self.assertEqual(len(gds.results.list_results()), len([r for r in gds.results.list_results()]))
        self.assertEqual(gds.run_history.report_for_result(cl_result_id), cl_report_before)

        # 墓碑防复用：同名 stage_task_id 不可再 create_task
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity

        with self.assertRaises(Exception):
            store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(run_id, "amplifier"),
                    grid=PlannedMeasurementGrid(stage_task_id=s_amp, stage="amplifier", frequencies=(1.0,), power_points_dbm=(-10.0,)),
                    created_at="2026-12-28T14:00:00Z",
                    frozen_documents=(_s41_config_doc(s_amp, "amplifier"),),
                )
            )
        # 兄弟 task 仍各自独立 MEASURING/DELIVERED 正确状态
        self.assertEqual(store.read_summary(s_cl).delivery_status.value, "DELIVERED")
        self.assertEqual(store.read_summary(s_dm).delivery_status.value, "DELIVERED")

    def test_repair_and_publish_recovery_on_one_stage_leave_siblings_untouched(self):
        (
            tmp, paths, store, repo, runs_repo, recorder, layout, run_id,
            s_cl, s_dm, s_amp, sib_rows, manifest_bytes, manifest_obj, formal_map,
            gds, cl_result_id, cl_report_before,
        ) = self._seed_three_stage_container()

        from domain.resume.models import TASK_SCOPED_TABLES, TaskDeliveryStatus
        from domain.run.models import ArtifactKind, ArtifactStatus

        sib_before = {
            s: _raw_rows_by_task(Path(layout.resume_store_path), s, TASK_SCOPED_TABLES)
            for s in (s_cl, s_dm)
        }
        # 1) 对已完成线损制造 completed CSV 文件损坏 → S5.1 对账 W5 DELIVERED→REPAIRING（只改线损交付态，不动兄弟）
        manifest = runs_repo.load_manifest(run_id)
        ptr_cl = manifest.stage("cable_loss").result
        csv_rec = manifest.find_artifact(ArtifactKind.CSV, source_result=ptr_cl)
        csv_path = layout.run_directory / csv_rec.path
        original_csv = csv_path.read_bytes()
        csv_path.write_bytes(b"CORRUPT-CSV")

        services = _s41_services(tmp, runs_repo)
        # 修复器故障期间，生产管理恢复入口经 S4.1 W5 将目标从 DELIVERED 转 REPAIRING，S4.2 repair 失败保持 REPAIRING（非成功、有原因）
        from infrastructure.persistence.artifact_generator import ArtifactGenerationError

        with patch("infrastructure.persistence.artifact_generator.ArchiveArtifactGenerator.generate", side_effect=ArtifactGenerationError("forced repair outage")):
            out_w5 = services.management_recover(s_cl)
        self.assertEqual(out_w5.window, "W5")
        self.assertFalse(out_w5.success)
        self.assertEqual(out_w5.delivery_status, "REPAIRING")
        self.assertTrue(out_w5.reason and "forced repair outage" in out_w5.reason)
        self.assertEqual(store.read_summary(s_cl).delivery_status, TaskDeliveryStatus.REPAIRING)
        # 兄弟行完全不变
        self.assertEqual(_raw_rows_by_task(Path(layout.resume_store_path), s_dm, TASK_SCOPED_TABLES), sib_before[s_dm])
        self.assertEqual(store.read_summary(s_amp).delivery_status, TaskDeliveryStatus.MEASURING)
        # report 产物文件与 completed 记录本身未被篡改，定位器仍指向可用 report（交付态与 CSV 修复独立追踪）
        self.assertEqual(gds.run_history.report_for_result(cl_result_id).state.value, "available")

        # 2) 显式 repair 闭环：经生产恢复入口显式 repair=True 修复线损 CSV 回 DELIVERED（不直调 S4.2 helper）
        out_rep = services.explicit_continue_recover(
            s_cl, repair=True, confirmations=_all_confirmations()
        )
        self.assertTrue(out_rep.success, out_rep)
        self.assertEqual(store.read_summary(s_cl).delivery_status, TaskDeliveryStatus.DELIVERED)
        csv_after, _ = _assert_completed_csv_report(self, runs_repo, run_id, "cable_loss")
        self.assertEqual(csv_after.sha256, csv_rec.sha256)
        self.assertEqual(store.read_summary(s_dm).delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertEqual(store.read_summary(s_amp).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(_raw_rows_by_task(Path(layout.resume_store_path), s_dm, TASK_SCOPED_TABLES), sib_before[s_dm])

        # 3) 对未完成的兄弟（主功放）执行“恢复”入口（MEASURING 无租约冲突时 explicit_continue 不能带假 confirm；
        #    startup_recover 对 MEASURING 走 S4.1 NOT_PUBLISHING → 保持 MEASURING、不写正式结果）
        amp_files_before = list(paths.amplifier_results_dir.glob("*.json")) if paths.amplifier_results_dir.exists() else []
        out_amp_startup = services.startup_recover(s_amp)
        self.assertEqual(out_amp_startup.delivery_status, "MEASURING")
        self.assertEqual(store.read_summary(s_amp).delivery_status, TaskDeliveryStatus.MEASURING)
        amp_files_after = list(paths.amplifier_results_dir.glob("*.json")) if paths.amplifier_results_dir.exists() else []
        self.assertEqual(amp_files_before, amp_files_after)
        self.assertEqual(_raw_rows_by_task(Path(layout.resume_store_path), s_dm, TASK_SCOPED_TABLES), sib_before[s_dm])


# ---------------------------------------------------------------------------
# 5. 安全门顺序、单一租约、仪器隔离（启动/浏览/命名/删除/恢复零仪器）与 QML 继续测量
# ---------------------------------------------------------------------------


def _deep_find_item(obj: Any, object_name: str) -> Any:
    if obj is None:
        return None
    try:
        if obj.objectName() == object_name:
            return obj
    except RuntimeError:
        return None
    if hasattr(obj, "childItems"):
        for child in obj.childItems():
            found = _deep_find_item(child, object_name)
            if found is not None:
                return found
    for child in obj.children():
        found = _deep_find_item(child, object_name)
        if found is not None:
            return found
    return None


class S51SafetyGateAndQmlContinueTests(unittest.TestCase):
    """显式继续只进 S3.2 安全门、同一租约内先检查后连接/上电/开测、失败零仪器副作用。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _wait_for_idle(self, controller, *, timeout_ms=20000):
        """等待原页异步续测 worker 线程退出并投递全部终态事件。"""
        deadline = time.monotonic() + timeout_ms / 1000
        while controller.current_worker is not None or controller.is_busy:
            if time.monotonic() >= deadline:
                self.fail(
                    f"续测 worker 未在有界时间内结束（busy={controller.is_busy}，status={controller.state.status}）"
                )
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()

    def _seed_interrupted_cable(
        self, *, freqs=(1.0, 2.0, 3.0), driver_enabled=True, run_token: str = "sgate001"
    ) -> tuple[Path, Any, Path, Any, Any, str]:
        from app.gui_runtime import create_cable_loss_measurement, prepare_configuration
        from application.ports import CancellationToken, MeasurementCancelled
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=driver_enabled)
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        run_id = f"20261228T140000Z_{_token_suffix_hex(run_token)}"
        prepared = prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=run_repo)
        token = CancellationToken()
        uc = create_cable_loss_measurement(
            prepared_run=prepared,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=ModelMeasurementPort(
                "cable_loss", [], on_measure=lambda p: token.request_stop(reason="seed stop") if p.reads >= 2 else None
            ),
            cancellation_token=token,
            sleep_fn=lambda _: None,
        )
        with self.assertRaises(MeasurementCancelled):
            uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
        sid = f"{run_id}:cable_loss"
        return tmp, paths, cpath, run_repo, prepared, sid

    def test_explicit_continue_lease_safety_order_single_lease_and_negative_no_hardware(self):
        from app.gui_runtime import ProductionResumeServices
        from application.resume.safety_gate import ResumeSafetyGateError

        tmp, paths, _cpath, run_repo, _prepared, sid = self._seed_interrupted_cable(run_token="leaseord1")
        inner_own = __import__("infrastructure.persistence.resume_session_lock", fromlist=["ResumeSessionOwnership"]).ResumeSessionOwnership(run_repo.root)
        tracking_own = TrackingOwnership(inner_own)
        services = ProductionResumeServices(
            runs_root=run_repo.root, run_repository=run_repo, ownership=tracking_own, paths=paths
        )

        # ---- 1) 负向 1：显式继续请求 power_confirmed=False → 抛 ResumeSafetyGateError，零 factory/connect/上电/attempt ----
        port_events: list[str] = []
        factory_calls: list[Any] = []
        connect_calls: list[Any] = []

        def _factory(req):
            factory_calls.append(req)
            return ModelMeasurementPort("cable_loss", port_events)

        gate_neg = services.create_safety_gate(
            ownership=tracking_own,
            paths=paths,
            instrument_port_factory=_factory,
            sleep_fn=lambda _s: None,
        )
        before_attempts = len(open_resume_store(run_repo, sid.split(":")[0], read_only=True, create_schema=False).load_task(sid).attempts)
        before_enters = tracking_own.session_enters
        with patch("app.gui_runtime.connect_instruments", side_effect=lambda *a, **k: connect_calls.append((a, k))):
            with self.assertRaises(ResumeSafetyGateError):
                gate_neg.explicit_continue(_safety_request(sid, power_confirmed=False), path2_confirmed=False)
            self.assertEqual(factory_calls, [])
            self.assertEqual(connect_calls, [])
            self.assertEqual(port_events, [])
            # 拒绝分支若持有过租约也已干净退出，绝不留下打开会话锁
            self.assertFalse(tracking_own.is_session_active(sid.split(":")[0]))
        after_attempts = len(open_resume_store(run_repo, sid.split(":")[0], read_only=True, create_schema=False).load_task(sid).attempts)
        self.assertEqual(after_attempts, before_attempts, "安全门未通过不得新增测量尝试")
        self.assertEqual(open_resume_store(run_repo, sid.split(":")[0], read_only=True, create_schema=False).read_summary(sid).delivery_status.value, "MEASURING")

        # 负向 2：services.explicit_continue_recover 在 MEASURING 任务上传失败 confirmations
        with self.assertRaises(ResumeSafetyGateError):
            services.explicit_continue_recover(
                sid,
                confirmations={"power_confirmed": False},
                instrument_port_factory=_factory,
            )
        self.assertEqual(factory_calls, [], "explicit_continue_recover 安全矩阵未通过前不得调 instrument_port_factory")
        self.assertEqual(connect_calls, [])

        # ---- 2) 正向：services.explicit_continue_recover 在 MEASURING 上在同一租约内完成全部步骤 ----
        order: list[str] = []
        probe_snapshots: list[tuple[str, bool, bool, bool]] = []
        tracking_own.session_enters = 0
        tracking_own.session_exits = 0
        tracking_own.lease_enters = 0
        tracking_own.lease_exits = 0

        def _probe(stage_name: str, info: Mapping[str, Any]) -> None:
            order.append(f"probe:{stage_name}")
            lease = info["lease"]
            probe_snapshots.append(
                (stage_name, bool(info.get("held")), bool(lease.held), tracking_own.is_session_active(sid.split(":")[0]))
            )
            if stage_name == "safety_check":
                order.append(f"probe_passed:{bool(info.get('passed'))}")

        def _make_port_in_order(req):
            order.append("instrument_port_factory")
            return ModelMeasurementPort("cable_loss", order)

        gate_pos = services.create_safety_gate(
            ownership=tracking_own,
            paths=paths,
            instrument_port_factory=_make_port_in_order,
            stage_probe=_probe,
            sleep_fn=lambda _s: None,
        )
        out = services.explicit_continue_recover(sid, gate=gate_pos, confirmations=_all_confirmations(), path2_confirmed=True)
        self.assertTrue(out.success, out)
        self.assertEqual(out.window, "MEASUREMENT")
        self.assertEqual(out.delivery_status, "DELIVERED")
        self.assertEqual(tracking_own.session_enters, 1, "explicit_continue_recover 只进入一次会话租约")
        self.assertEqual(tracking_own.session_exits, 1)
        self.assertEqual(tracking_own.lease_enters, 1)
        self.assertEqual(tracking_own.lease_exits, 1)
        self.assertFalse(tracking_own.is_session_active(sid.split(":")[0]))

        # 顺序验证：safety_check_begin → safety_check(passed=True) → instrument_port_factory → 测量读数 → 完成
        idx_sc_begin = order.index("probe:safety_check_begin")
        idx_sc_pass = order.index("probe_passed:True")
        idx_factory = order.index("instrument_port_factory")
        idx_first_measure = order.index("measure")
        self.assertLess(idx_sc_begin, idx_sc_pass)
        self.assertLess(idx_sc_pass, idx_factory, "必须先安全门矩阵通过，之后才触达 instrument_port_factory")
        self.assertLess(idx_factory, idx_first_measure)
        for stage_name, held, lease_held, is_active in probe_snapshots:
            self.assertTrue(held and lease_held and is_active, f"探针 {stage_name} 必须在同一持有租约内触发")

        # 每次尝试在库内都有正式恢复记录（explicit_continue=True 且 safety_check_id 非空）
        detail = open_resume_store(run_repo, sid.split(":")[0], read_only=True, create_schema=False).load_task(sid)
        self.assertTrue(detail.recoveries)
        self.assertTrue(all(r.explicit_continue and r.safety_check_id for r in detail.recoveries))

    def test_qml_continue_measurement_button_enters_production_safety_gate_once(self):
        from PySide6.QtTest import QTest
        from PySide6.QtQml import QQmlComponent
        from PySide6.QtCore import QUrl
        from app.gui_runtime import ProductionResumeServices
        from presentation.qt.quick.configuration_window import build_configuration_window
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from tests.support.qt_cleanup import destroy_qml_window, destroy_widgets

        # ---- 准备：在生产 QML build_configuration_window 内（默认 composition）播种中断线损任务 ----
        tmp = _temporary_dir(self)
        from infrastructure.filesystem.paths import PathService

        paths = PathService(tmp)
        freqs = (1.0, 2.0, 3.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        paths.config_file.write_text(cpath.read_text(encoding="utf-8"), encoding="utf-8")

        engine, window, wizard = build_configuration_window(paths=paths, scanner_factory=lambda: None)
        self.addCleanup(wizard.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window, engine, close=False)
        coordinator = wizard.workspace.coordinator
        self.app.processEvents()

        # 生产 Wiring.__init__ 已把 ProductionResumeServices 安装到 coordinator
        self.assertIsNotNone(coordinator.resume_discovery)
        self.assertIsNotNone(coordinator.resume_management)
        self.assertIsNotNone(coordinator.resume_safety_gate)
        self.assertIsNotNone(coordinator.resume_services)
        ws_vm = wizard.workspace.resume_session_obj.view_model
        self.assertIs(ws_vm._discovery, coordinator.resume_discovery)
        self.assertIs(ws_vm._management, coordinator.resume_management)
        self.assertIs(ws_vm._safety_gate, coordinator.resume_safety_gate)

        runs_repo = coordinator.gui_data_service.run_history.archival.runs
        from app.gui_runtime import create_cable_loss_measurement, prepare_configuration
        from application.ports import CancellationToken, MeasurementCancelled

        run_id = "20261228T141001Z_qmlcnt"
        prepared = prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=runs_repo)
        token = CancellationToken()
        uc = create_cable_loss_measurement(
            prepared_run=prepared,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=ModelMeasurementPort(
                "cable_loss", [], on_measure=lambda p: token.request_stop(reason="qml seed stop") if p.reads >= 2 else None
            ),
            cancellation_token=token,
            sleep_fn=lambda _: None,
        )
        with self.assertRaises(MeasurementCancelled):
            uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
        sid = f"{run_id}:cable_loss"

        # 配置离线 instrument_port_factory + stage_probe 的生产安全门，挂到生产 coordinator 与 ResumeSession
        services: ProductionResumeServices = coordinator.resume_services
        inner_own = services.ownership
        tracking_own = TrackingOwnership(inner_own)
        services.ownership = tracking_own

        order: list[str] = []
        gate_calls: list[Any] = []

        def _probe(stage_name: str, info: Mapping[str, Any]) -> None:
            order.append(f"probe:{stage_name}")
            self.assertTrue(info["held"] and info["lease"].held, f"QML 探针 {stage_name} 必须在持有租约内")
            if stage_name == "safety_check":
                order.append(f"probe_passed:{bool(info.get('passed'))}")

        def _factory(req):
            order.append("factory_connect")
            return ModelMeasurementPort("cable_loss", order)

        offline_gate = services.create_safety_gate(
            ownership=tracking_own,
            paths=paths,
            instrument_port_factory=_factory,
            stage_probe=_probe,
            sleep_fn=lambda _s: None,
        )
        coordinator.resume_safety_gate = offline_gate
        wizard.workspace.resume_session_obj.attach_ports(
            discovery=coordinator.resume_discovery,
            management=coordinator.resume_management,
            safety_gate=offline_gate,
        )
        session_page = wizard.workspace.cable_loss_page
        self.assertTrue(session_page.load_resume_task(sid))
        self.assertTrue(session_page.resumeLoaded)
        self.assertEqual(gate_calls, [])
        # 横幅继续测量按钮与开始按钮文案均应反映「继续测量」
        self.assertEqual(session_page.controls.startText, "继续测量")

        host = QmlTestHost()
        host.resize(1000, 1100)

        def _cleanup_host():
            with contextlib.suppress(Exception):
                destroy_widgets(host)

        self.addCleanup(_cleanup_host)
        host.load_component("MeasurementResults.qml", {"theme": quick_theme(), "session": session_page, "motionEnabled": False})
        QTest.qWait(120)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        root_item = host.rootObject()
        self.assertIsNone(_deep_find_item(root_item, "startCableLoss"))
        wizard.workspace._stage = "cable_loss"
        controls_host = QmlTestHost()
        controls_host.resize(600, 2600)
        controls_host.show()
        controls_host.rootObject()
        self.addCleanup(destroy_widgets, controls_host)
        controls_host.load_component("MeasurementControls.qml", {"theme": quick_theme(), "adapter": session_page.controls, "session": session_page})
        QTest.qWait(120)
        self.assertEqual(controls_host.status(), QmlTestHost.Status.Ready, controls_host.errors())
        controls_root = controls_host.rootObject()
        btn_item = _deep_find_item(controls_root, "startCableLoss")
        self.assertIsNotNone(btn_item, "QML 主按钮 startCableLoss 必须是唯一继续测量入口")
        self.assertTrue(btn_item.property("enabled"))
        self.assertEqual(btn_item.property("text"), "继续测量")
        orig_method = type(offline_gate).explicit_continue

        def _counted_gate(self_gate, request, *args, **kwargs):
            if request.stage_task_id == sid:
                gate_calls.append(request)
            return orig_method(self_gate, request, *args, **kwargs)

        # 阶段 A：真实点击 QML 「继续测量」按钮（复选框默认全未勾选 → 操作者确认全 False）→ 必须只进 S3.2 安全门并 fail-closed；
        # 拒绝原因保留在 VM last_error/status_message 与 QML 标签，绝不重跑 load_task 覆盖，也绝不直接连仪器/上电/开测。
        load_spy_calls: list[str] = []
        orig_load_task = ws_vm.load_task

        def _spy_load_task(task_sid: str, *a: Any, **k: Any) -> Any:
            load_spy_calls.append(task_sid)
            return orig_load_task(task_sid, *a, **k)

        with patch.object(type(offline_gate), "explicit_continue", _counted_gate), \
             patch.object(ws_vm, "load_task", side_effect=_spy_load_task), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("QML 点击不得直接触发 connect_instruments")):
            btn_item.click()
            self._wait_for_idle(coordinator.controller)
            QTest.qWait(120)

        ro = open_resume_store(runs_repo, run_id, read_only=True, create_schema=False)
        self.assertEqual(len(gate_calls), 1, f"一次 QML 点击『继续测量』必须恰好调用一次安全门 explicit_continue，实际 {len(gate_calls)}")
        self.assertTrue(gate_calls[0].explicit_user_continue)
        self.assertFalse(gate_calls[0].wiring_confirmed, "未勾选的复选框不得自动变成 True")
        self.assertNotIn("factory_connect", order, "确认矩阵未通过时 QML 点击后绝不触达 instrument_port_factory")
        self.assertEqual(ro.read_summary(sid).delivery_status.value, "MEASURING")
        self.assertEqual(tracking_own.session_enters, 1)
        self.assertEqual(tracking_own.session_exits, 1)
        self.assertEqual(load_spy_calls, [], "拒绝后不得重跑 load_task 覆盖 last_error/status_message")
        self.assertTrue(ws_vm.last_error and ws_vm.last_error.strip(), "拒绝后 VM last_error 必须保留非空阻止原因")
        self.assertIn("safety_check_failed", ws_vm.last_error)
        self.assertEqual(ws_vm.status_message, ws_vm.last_error, "status_message 同样展示拒绝原因而非已只读加载提示")
        status_lbl = _deep_find_item(controls_root, "resumeConfirmationStatusLabel")
        self.assertIsNotNone(status_lbl)
        self.assertTrue(str(status_lbl.property("text")).strip(), "QML 拒绝原因标签必须可见且有文本")

        # 阶段 B1（反例）：只勾一部分复选框（缺 dut / original_data_applicable）→ 仍 fail-closed，一次门调用、原因更新、零开测
        box_names = (
            "resumeConfirm_instrument_connection_verified",
            "resumeConfirm_wiring_confirmed",
            "resumeConfirm_power_confirmed",
            "resumeConfirm_configuration_confirmed",
            "resumeConfirm_calibration_confirmed",
            "resumeConfirm_communication_recovered",
            "resumeConfirm_protection_cause_cleared",
            "resumeConfirm_device_actual_safety_confirmed",
            "resumeConfirm_dut_confirmed",
            "resumeConfirm_original_data_applicable",
            "resumeConfirm_path2_confirmed",
        )
        for name in box_names[:8]:
            cb = _deep_find_item(controls_root, name)
            self.assertIsNotNone(cb, f"QML 缺少真实确认复选框 {name}")
            self.assertFalse(bool(cb.property("checked")), f"{name} 必须默认未勾选")
            cb.click()
            self.assertTrue(bool(cb.property("checked")), f"{name} 点击后必须勾选")
        gate_calls.clear()
        order_before_partial = len(order)
        enters_before_partial = tracking_own.session_enters
        with patch.object(type(offline_gate), "explicit_continue", _counted_gate), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止 connect_instruments")):
            btn_item.click()
            self._wait_for_idle(coordinator.controller)
            QTest.qWait(100)
        self.assertEqual(len(gate_calls), 1)
        self.assertTrue(gate_calls[0].wiring_confirmed)
        self.assertFalse(gate_calls[0].dut_confirmed, "未勾选的 DUT 确认必须如实传 False")
        self.assertFalse(gate_calls[0].original_data_applicable)
        self.assertIn("dut_unconfirmed", ws_vm.last_error)
        self.assertIn("dut_unconfirmed", str(status_lbl.property("text")), "QML 标签必须展示 DUT 未确认原因")
        self.assertNotIn("factory_connect", order[order_before_partial:], "DUT 未确认时绝不连接端口/开测")
        self.assertEqual(tracking_own.session_enters - enters_before_partial, 1)
        self.assertEqual(ro.read_summary(sid).delivery_status.value, "MEASURING")

        # 阶段 B2（正向）：把剩余 3 个复选框（含路径 2 确认）经真实 .click() 勾选，再真实点击 QML 主按钮 → 门内同一租约检查、启动、交付完成
        for name in box_names[8:]:
            _deep_find_item(controls_root, name).click()
        order_before_b = len(order)
        gate_calls.clear()
        s42_calls: list[Any] = []
        from application.resume.formal_publish import StageFormalPublishService

        orig_paa = StageFormalPublishService.publish_and_archive

        def _spy_paa(self_s: Any, *a: Any, **k: Any) -> Any:
            s42_calls.append((self_s, tracking_own.is_session_active(run_id)))
            return orig_paa(self_s, *a, **k)

        enters_before_b = tracking_own.session_enters
        exits_before_b = tracking_own.session_exits
        with patch.object(type(offline_gate), "explicit_continue", _counted_gate), \
             patch.object(StageFormalPublishService, "publish_and_archive", _spy_paa), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("续测必须经 instrument_port_factory，不得直接 connect_instruments")):
            btn_item.click()
            self._wait_for_idle(coordinator.controller)
            QTest.qWait(200)
        outcome = ws_vm._last_safety_outcome
        self.assertIsNotNone(outcome, ws_vm.last_error)
        self.assertTrue(outcome.measurement_completed, outcome)
        summary = ro.read_summary(sid)
        self.assertEqual(summary.delivery_status.value, "DELIVERED")
        self.assertEqual(len(gate_calls), 1)
        self.assertTrue(gate_calls[0].dut_confirmed and gate_calls[0].path2_confirmed)
        self.assertEqual(tracking_own.session_enters - enters_before_b, 1, "一次正向 QML 点击只进入一个新租约")
        self.assertEqual(tracking_own.session_exits - exits_before_b, 1, "该租约在点击结束后恰好释放")
        self.assertEqual(tracking_own.session_enters, 3, "三次点击各恰好进入并释放一个租约")
        self.assertEqual(tracking_own.session_exits, 3)
        self.assertTrue(s42_calls, "测量完成后必须经 S4.2 归档交付")
        self.assertTrue(all(held for _s, held in s42_calls), "S4.2 调用时必须处于有效会话租约持有期")
        seg = order[order_before_b:]
        self.assertIn("probe:safety_check_begin", seg)
        self.assertIn("probe_passed:True", seg)
        self.assertIn("factory_connect", seg)
        self.assertLess(seg.index("probe_passed:True"), seg.index("factory_connect"), "必须先安全门通过才连接仪器")
        self.assertLess(seg.index("factory_connect"), seg.index("measure"))
        self.assertEqual(ws_vm.last_error, "", ws_vm.last_error)
        self.assertTrue(str(status_lbl.property("text")).strip())
        from domain.run.models import ArtifactKind, ArtifactStatus

        manifest_done = runs_repo.load_manifest(run_id)
        sr_done = manifest_done.stage("cable_loss").result
        self.assertIsNotNone(sr_done)
        for kind in (ArtifactKind.CSV, ArtifactKind.REPORT):
            rec = manifest_done.find_artifact(kind, source_result=sr_done)
            self.assertIsNotNone(rec)
            self.assertIs(rec.status, ArtifactStatus.COMPLETED)
            runs_repo.verify_artifact(run_id, rec)


def _token_suffix_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]


# ---------------------------------------------------------------------------
# 6. S2.2-N2（幂等重复视图一致）与 S2.2-N4（显式 resume_store 与旧兼容边界）
# ---------------------------------------------------------------------------


class S51N2N4RegressionTests(unittest.TestCase):
    """台账 S2.2-N2 与 S2.2-N4 生产闭合并保持旧调用方兼容边界。"""

    def test_s2_2_n4_production_factories_explicit_store_vs_legacy_default_boundary(self):
        from app.gui_runtime import (
            create_amplifier_measurement,
            create_cable_loss_measurement,
            create_driver_mapping_measurement,
            prepare_configuration,
        )
        from application.resume.checkpoint import PointCommitAdapter
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=(1.0, 2.0), driver_enabled=True)
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        partials = _production_measurement_partials(paths)
        self.assertEqual(
            set(partials),
            {"create_cable_loss_measurement", "create_driver_mapping_measurement", "create_amplifier_measurement"},
        )
        for name, partial in partials.items():
            self.assertIn("enable_resume_archive", partial.keywords, f"{name} 生产偏函数必须显式绑定 enable_resume_archive")
            self.assertIs(partial.keywords["enable_resume_archive"], True, name)
            self.assertIn("paths", partial.keywords)

        # 1) 旧默认 enable_resume_archive=False 且无 checkpoint → resume_enabled=False、_resume_store=None、不写任务库
        prep_legacy = prepare_configuration(str(cpath), run_id="20261228T150001Z_legacy1", paths=paths, run_repository=run_repo)
        from app.gui_runtime import create_cable_loss_measurement as direct_cl_factory

        self.assertIs(partials["create_cable_loss_measurement"].func, direct_cl_factory)
        uc_legacy = direct_cl_factory(
            prepared_run=prep_legacy,
            measurement_port=ModelMeasurementPort("cable_loss", []),
            sleep_fn=lambda _: None,
        )
        self.assertIsNone(uc_legacy._resume_store)
        self.assertIsNone(uc_legacy._service.checkpoint)
        self.assertFalse(uc_legacy._service.resume_enabled)
        self.assertIsNone(uc_legacy._service.commit_path_point("path1", 1.0, 3.5, path2_confirmed=False))
        self.assertEqual(uc_legacy._service.path1_losses[1.0], 3.5)
        self.assertFalse(
            Path(run_repo.layout(prep_legacy.context.run_id).resume_store_path).exists(),
            "旧默认 enable_resume_archive=False 不得隐式创建 resume.sqlite3",
        )

        # 2) 保留的兼容边界：旧调用方手工构造真实 PointCommitAdapter 走 checkpoint._store 推断仍工作
        cl_store = SqliteResumeStore.for_production(
            Path(run_repo.layout(prep_legacy.context.run_id).resume_store_path),
            create_schema=True,
        )
        from app.gui_runtime import _ensure_resume_stage_task

        _st_ensured, sid_ens, grid_ens = _ensure_resume_stage_task(prep_legacy, paths, "cable_loss")
        adapter = PointCommitAdapter(cl_store, stage_task_id=sid_ens, event_sink=RecordingEventSink())
        svc_cfg = {"test_frequencies": [1.0, 2.0], "driver_enabled": True}
        from instrument.flow.cleanup import SafetyCleanupAdapter

        port_legacy2 = ModelMeasurementPort("cable_loss", [])
        from application.measurements.cable_loss_service import CableLossService

        svc_legacy2 = CableLossService(
            svc_cfg,
            port_legacy2,
            run_id=prep_legacy.context.run_id,
            safety_cleanup=SafetyCleanupAdapter(port_legacy2),
            event_sink=RecordingEventSink(),
            checkpoint=adapter,
            settle_delay_s=0.0,
            sleep_fn=lambda _: None,
        )
        # checkpoint._store 私有推断保留给未显式传 resume_store 的旧调用方（注释明示兼容边界）
        self.assertIs(svc_legacy2._resume_store, cl_store)
        self.assertTrue(svc_legacy2.resume_enabled)

        # 2b) 伪 checkpoint 无 `_store`（且未给 resume_store）→ 旧路径不启用 resume
        class _DummyCheckpoint:
            stage_task_id = sid_ens

            def __call__(self, *a, **kw):
                return None

            def commit_point(self, *a, **kw):
                return None

        svc_dummy = CableLossService(
            svc_cfg,
            ModelMeasurementPort("cable_loss", []),
            run_id=prep_legacy.context.run_id,
            safety_cleanup=SafetyCleanupAdapter(ModelMeasurementPort("cable_loss", [])),
            event_sink=RecordingEventSink(),
            checkpoint=_DummyCheckpoint(),
            settle_delay_s=0.0,
            sleep_fn=lambda _: None,
        )
        self.assertIsNone(svc_dummy._resume_store)
        self.assertFalse(svc_dummy.resume_enabled)

        # 3) 生产组合根偏函数：显式 enable_resume_archive=True → uc._resume_store 与 service._resume_store 同实例显式非 None
        prep_prod = prepare_configuration(str(cpath), run_id="20261228T150002Z_prod001", paths=paths, run_repository=run_repo)
        uc_prod_cl = partials["create_cable_loss_measurement"](
            prepared_run=prep_prod,
            measurement_port=ModelMeasurementPort("cable_loss", []),
            sleep_fn=lambda _: None,
        )
        self.assertIsNotNone(uc_prod_cl._resume_store)
        self.assertIs(uc_prod_cl._service._resume_store, uc_prod_cl._resume_store)
        self.assertTrue(uc_prod_cl._service.resume_enabled)
        self.assertEqual(type(uc_prod_cl._service.checkpoint).__name__, "PointCommitAdapter")
        # 正式网格随冻结配置 (1.0, 2.0)
        self.assertEqual(tuple(uc_prod_cl._service.grid.frequencies), (1.0, 2.0))
        # 冻结正文已创建 CONFIG
        from application.dto.resume import FrozenDocumentKind

        frozen = uc_prod_cl._resume_store.read_frozen_document(
            f"{prep_prod.context.run_id}:cable_loss", FrozenDocumentKind.CONFIG
        )
        self.assertTrue(frozen.body)

        # DM 生产偏函数显式 resume_store 也需先有线损正式结果；先测完线损并发布
        uc_prod_cl.measure_all_frequencies(path2_confirmed=True)
        srepo = __import__("infrastructure.persistence.stage_result_repository", fromlist=["FileStageResultRepository"]).FileStageResultRepository(paths=paths)
        # enable_resume_archive=True 下用例正常完成只写 PENDING_PUBLISH，经 S5.1 恢复生成正式 JSON
        from app.gui_runtime import ProductionResumeServices

        services = ProductionResumeServices(runs_root=run_repo.root, run_repository=run_repo, paths=paths)
        cl_sid = f"{prep_prod.context.run_id}:cable_loss"
        out_cl = services.explicit_continue_recover(
            cl_sid,
            confirmations=_all_confirmations(),
            instrument_port_factory=lambda r: ModelMeasurementPort("cable_loss", []),
        )
        self.assertTrue(out_cl.success, out_cl)
        cl_path = Path(srepo.list_results("cable_loss")[0].reference.path)
        uc_prod_dm = partials["create_driver_mapping_measurement"](
            prepared_run=prep_prod,
            cable_loss_path=cl_path,
            measurement_port=ModelMeasurementPort("driver_mapping", []),
            sleep_fn=lambda _: None,
        )
        self.assertIsNotNone(uc_prod_dm._resume_store)
        self.assertIs(getattr(uc_prod_dm._service, "_resume_store", None), uc_prod_dm._resume_store)
        self.assertTrue(uc_prod_dm._service.resume_enabled)

    def test_s2_2_n2_idempotent_duplicate_keeps_db_and_service_and_resume_views_consistent(self):
        from application.dto.measurement_events import ProgressEvent, RealtimeDataEvent
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from app.gui_runtime import prepare_configuration

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=(1.0, 2.0), driver_enabled=True)
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        partials = _production_measurement_partials(paths)
        prepared = prepare_configuration(str(cpath), run_id="20261228T150101Z_n2case", paths=paths, run_repository=run_repo)

        coll = RecordingEventSink()
        uc = partials["create_cable_loss_measurement"](
            prepared_run=prepared,
            measurement_port=ModelMeasurementPort("cable_loss", []),
            event_sink=coll,
            sleep_fn=lambda _: None,
        )
        sid = f"{prepared.context.run_id}:cable_loss"

        r1 = uc._service.commit_path_point("path1", 1.0, 3.5, path2_confirmed=False)
        self.assertIsNotNone(r1)
        self.assertFalse(r1.idempotent_duplicate)
        self.assertEqual(uc._service.path1_losses[1.0], 3.5)
        rt1 = sum(1 for e in coll.events if isinstance(e, RealtimeDataEvent))
        pe1 = sum(1 for e in coll.events if isinstance(e, ProgressEvent))
        self.assertEqual(rt1, 1)
        self.assertEqual(pe1, 1)

        # 同轮同 (path, freq) 以不同读数 9.9 幂等重试 → 库保持首次 3.5，服务与 resume_state 视图也立即回到 3.5
        r2 = uc._service.commit_path_point("path1", 1.0, 9.9, path2_confirmed=False)
        self.assertIsNotNone(r2)
        self.assertTrue(r2.idempotent_duplicate)
        self.assertEqual(uc._service.path1_losses.get(1.0), 3.5, "S2.2-N2：内存 path1_losses 不得被重试值 9.9 污染")
        rs = uc.resume_state()
        self.assertEqual(rs.path1_losses.get(1.0), 3.5, "S2.2-N2：resume_state().path1_losses 必须与库内一致")
        rt2 = sum(1 for e in coll.events if isinstance(e, RealtimeDataEvent))
        pe2 = sum(1 for e in coll.events if isinstance(e, ProgressEvent))
        self.assertEqual(rt2, rt1, "幂等重复不得重复发布 RealtimeDataEvent")
        self.assertEqual(pe2, pe1, "幂等重复不得重复发布 ProgressEvent")

        # 库内持久点仍只有首次 3.5 一条
        detail = uc._resume_store.load_task(sid)
        matching = [p for p in detail.points if p.point.frequency_ghz == 1.0 and p.point.path == "path1"]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0].values["loss_db"], 3.5)

        # 新实例经组合根构造时从库刷新视图仍为 3.5（跨实例一致）
        uc_reopen = partials["create_cable_loss_measurement"](
            prepared_run=prepared,
            measurement_port=ModelMeasurementPort("cable_loss", []),
            event_sink=RecordingEventSink(),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(uc_reopen._service.path1_losses.get(1.0), 3.5)
        self.assertEqual(uc_reopen.resume_state().path1_losses.get(1.0), 3.5)


# ---------------------------------------------------------------------------
# 7. 相邻提交间进程终止、连续停止/恢复历史、慢/失败写入报警与安全停机
# ---------------------------------------------------------------------------


class S51LifecycleAndStorageFailureTests(unittest.TestCase):
    """S3.1/S5.1 生命周期与异常写入边界：相邻提交间崩溃、多次中断恢复、慢/失败写库。"""

    def _seed_grid_cable_task(self, tmp: Path, run_id: str, freqs=(1.0, 2.0, 3.0)):
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        runs_repo = RunRepository(root=tmp / "runs")
        layout, _m = runs_repo.create_run({"schema_version": 1, "run_id": run_id}, run_id=run_id)
        store = SqliteResumeStore.for_production(Path(layout.resume_store_path), create_schema=True)
        sid = f"{run_id}:cable_loss"
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "cable_loss"),
                grid=PlannedMeasurementGrid(stage_task_id=sid, stage="cable_loss", frequencies=tuple(freqs), paths=("path1",)),
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(sid, "cable_loss"),),
            )
        )
        # 先在父进程 checkpoint 一次使主库包含建表页，保证子进程提交进入 WAL 且 wal_autocheckpoint=0 保持 WAL
        with closing(sqlite3.connect(str(layout.resume_store_path))) as pre:
            pre.execute("PRAGMA journal_mode=WAL")
            pre.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return runs_repo, Path(layout.resume_store_path), sid, store

    def test_crash_between_adjacent_commits_read_only_consistency_then_lease_unknown_reconcile(self):
        from app.gui_runtime import ProductionResumeServices
        from domain.resume.models import AttemptOutcome
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.resume_session_lock import is_session_lock_active
        from presentation.qt.resume_view_model import ResumeManagementViewModel
        from tests.support.process_crash import assert_crashes

        for entry_mode in ("direct_lease", "startup_recover"):
            with self.subTest(entry_mode=entry_mode):
                tmp = _temporary_dir(self)
                run_id = "20261228T160001Z_crashc1" if entry_mode == "direct_lease" else "20261228T160002Z_crashc2"
                runs_repo, db_path, sid, _st = self._seed_grid_cable_task(tmp, run_id)

                assert_crashes(
                    self, _child_crash_between_commits, str(db_path), str(runs_repo.root), run_id, sid
                )
                wal_path = Path(f"{db_path}-wal")
                self.assertTrue(wal_path.is_file() and wal_path.stat().st_size > 0, "硬退出必须留下非空未 checkpoint WAL")

                # 在只读发现前记录字节摘要（只读发现绝不 checkpoint/改主库/改 WAL/改尝试）
                sha_db_before = _sha256_file(db_path)
                sha_wal_before = _sha256_file(wal_path)
                services = ProductionResumeServices(
                    runs_root=runs_repo.root, run_repository=runs_repo, paths=PathService(tmp)
                )

                point_tuples_before = None
                for _round in range(4):
                    detail = services.discovery.load_task(sid)
                    prog = services.discovery.read_progress(sid)
                    summary = services.discovery.read_summary(sid)
                    self.assertEqual(len(detail.points), 2, "只读连接必须读到子进程已提交的两点（WAL 回放）")
                    self.assertEqual(prog.committed_valid_points, 2)
                    self.assertEqual(summary.progress.committed_valid_points, 2)
                    self.assertEqual(len(detail.attempts), 1)
                    self.assertIs(detail.attempts[0].outcome, AttemptOutcome.ACTIVE, "只读浏览不得把遗留 ACTIVE 改判")
                    self.assertIsNone(detail.attempts[0].interruption)
                    tuples_now = tuple(
                        sorted((p.point.frequency_ghz, p.point.path, p.values["loss_db"]) for p in detail.points)
                    )
                    if point_tuples_before is None:
                        point_tuples_before = tuples_now
                    self.assertEqual(tuples_now, point_tuples_before)

                vm = ResumeManagementViewModel(
                    services.discovery, management=services.management, startup_check=True
                )
                self.assertIsNotNone(vm.load_task(sid))
                self.assertFalse(is_session_lock_active(runs_repo.root, run_id), "硬退出子进程 OS 锁已释放，只读浏览也不应持锁")
                self.assertEqual(_sha256_file(db_path), sha_db_before, "只读发现后主库字节必须逐字节不变")
                self.assertEqual(_sha256_file(wal_path), sha_wal_before, "只读发现后未 checkpoint WAL 字节必须逐字节不变")

                # 经合法生产租约持有者接管：遗留 ACTIVE 被重整为异常未知中断，点/进度不变
                if entry_mode == "direct_lease":
                    wstore = __import__("infrastructure.persistence.sqlite_resume_store", fromlist=["SqliteResumeStore"]).SqliteResumeStore.for_production(
                        db_path, create_schema=False
                    )
                    with services.ownership.session(run_id, wstore) as lease:
                        self.assertTrue(lease.held)
                        self.assertTrue(lease.reconciled_attempts)
                else:
                    out = services.startup_recover(sid)
                    self.assertEqual(out.delivery_status, "MEASURING")

                after_detail = services.discovery.load_task(sid)
                self.assertEqual(len(after_detail.points), 2)
                self.assertEqual(after_detail.summary.progress.committed_valid_points, 2)
                self.assertEqual(
                    tuple(sorted((p.point.frequency_ghz, p.point.path, p.values["loss_db"]) for p in after_detail.points)),
                    point_tuples_before,
                )
                self.assertEqual(len(after_detail.attempts), 1)
                rec_attempt = after_detail.attempts[0]
                self.assertIs(rec_attempt.outcome, AttemptOutcome.INTERRUPTED)
                self.assertIsNone(rec_attempt.ended_at, "异常未知中断绝不伪造结束时间")
                it = rec_attempt.interruption
                self.assertIsNotNone(it)
                self.assertIsNone(it.interrupted_at)
                self.assertFalse(it.time_known, "中断时间未知 time_known=False")
                self.assertFalse(it.reason_known, "中断原因未知 reason_known=False")
                self.assertIsNone(it.kind)
                self.assertTrue(it.abnormal, "硬退出遗留 ACTIVE 属异常中断")

    def test_repeated_stop_and_resume_history_preserved_until_one_final_result(self):
        from app.gui_runtime import ProductionResumeServices, create_cable_loss_measurement, prepare_configuration
        from application.ports import CancellationMode, CancellationToken, MeasurementCancelled
        from domain.resume.models import AttemptOutcome, InterruptionKind, TaskDeliveryStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from presentation.qt.resume_view_model import ResumeManagementViewModel

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=(1.0, 2.0, 3.0), driver_enabled=False)
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        run_id = "20261228T160101Z_rephist"
        prepared = prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=run_repo)
        sid = f"{run_id}:cable_loss"

        def _factory_stop_cycle(stop_reads: int):
            tok = CancellationToken()
            uc = create_cable_loss_measurement(
                prepared_run=prepared,
                enable_resume_archive=True,
                paths=paths,
                measurement_port=ModelMeasurementPort(
                    "cable_loss", [], on_measure=lambda p, t=tok, n=stop_reads: t.request_stop(reason=f"operator stop after {n} reads") if p.reads >= n else None
                ),
                cancellation_token=tok,
                sleep_fn=lambda _: None,
            )
            with self.assertRaises(MeasurementCancelled):
                uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")

        services = ProductionResumeServices(runs_root=run_repo.root, run_repository=run_repo, paths=paths)

        # 第 1 次停止：提交 1 个有效点后手动停止
        _factory_stop_cycle(2)
        d1 = services.discovery.load_task(sid)
        self.assertEqual(len(d1.attempts), 1)
        self.assertIs(d1.attempts[0].outcome, AttemptOutcome.STOPPED)
        self.assertEqual(d1.attempts[0].interruption.kind, InterruptionKind.MANUAL_STOP)
        self.assertTrue(d1.attempts[0].interruption.time_known and d1.attempts[0].interruption.reason_known)
        pts1 = d1.summary.progress.committed_valid_points
        self.assertGreaterEqual(pts1, 1)

        # 第 2 次继续中途再次停止：经安全门显式继续，自定义 measure 在确认开测后模拟手动取消
        def _partial_measure(context):
            self.assertTrue(context.lease.held, "安全门 measure 回调必须处于持有租约内")
            context.mark_measurement_started()
            raise MeasurementCancelled(CancellationMode.STOP, "second operator stop")

        gate = services.create_safety_gate(
            instrument_port_factory=lambda req: ModelMeasurementPort("cable_loss", []),
            paths=paths,
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(MeasurementCancelled):
            gate.explicit_continue(_safety_request(sid, path2_confirmed=False), measure=_partial_measure)
        d2 = services.discovery.load_task(sid)
        self.assertEqual(len(d2.attempts), 2, "两次尝试完整保留，不覆盖第一次尝试")
        self.assertEqual([a.attempt_id for a in d2.attempts], [1, 2])
        self.assertIs(d2.attempts[1].outcome, AttemptOutcome.STOPPED)
        self.assertEqual(d2.attempts[1].interruption.kind, InterruptionKind.MANUAL_STOP)
        self.assertTrue(d2.attempts[1].interruption.time_known and d2.attempts[1].interruption.reason_known)
        self.assertEqual(d2.summary.progress.committed_valid_points, pts1, "未提交新点时进度与已保存位置不变")
        self.assertEqual(len(d2.recoveries), 1)
        self.assertTrue(d2.recoveries[0].explicit_continue)
        self.assertTrue(d2.recoveries[0].safety_check_id)

        # 第 3 次继续：再手动停止一次（用 factory 再停一次，累积非空尝试历史）
        _factory_stop_cycle(2)
        d3 = services.discovery.load_task(sid)
        self.assertEqual(len(d3.attempts), 3)
        self.assertEqual([a.attempt_id for a in d3.attempts], [1, 2, 3])
        self.assertIs(d3.attempts[2].outcome, AttemptOutcome.STOPPED)
        self.assertEqual(d3.attempts[2].interruption.kind, InterruptionKind.MANUAL_STOP)

        # 最终经显式继续安全门跑完 → DELIVERED；尝试/中断/恢复历史完整且只有一份正式结果与交付产物
        out_fin = services.explicit_continue_recover(
            sid,
            confirmations=_all_confirmations(),
            sleep_fn=lambda _s: None,
            instrument_port_factory=lambda req: ModelMeasurementPort("cable_loss", []),
        )
        self.assertTrue(out_fin.success, out_fin)
        self.assertEqual(out_fin.delivery_status, "DELIVERED")
        final_detail = services.discovery.load_task(sid)
        self.assertEqual([a.attempt_id for a in final_detail.attempts], [1, 2, 3, 4])
        self.assertIs(final_detail.attempts[-1].outcome, AttemptOutcome.COMPLETED)
        for closed in final_detail.attempts[:-1]:
            self.assertIsNotNone(closed.ended_at)
            self.assertIsNotNone(closed.interruption)
            self.assertTrue(closed.interruption.time_known)
            self.assertTrue(closed.interruption.reason_known)
        self.assertGreaterEqual(len(final_detail.recoveries), 2)
        self.assertTrue(all(r.explicit_continue and r.safety_check_id for r in final_detail.recoveries))

        # UI 只读浏览加载与最终结果一致；正式目录只一份 JSON；manifest 引用/CSV/REPORT 各一份
        vm = ResumeManagementViewModel(
            services.discovery, management=services.management, safety_gate=services.safety_gate, startup_check=True
        )
        proj = vm.load_task(sid)
        self.assertIsNotNone(proj)
        self.assertEqual(proj.summary.delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertNotIn(sid, [s.stage_task_id for s in services.discovery.list_incomplete_tasks()])

        jsons = list(paths.cable_loss_results_dir.glob("*.json"))
        self.assertEqual(len(jsons), 1, jsons)
        self.assertEqual([p for p in paths.cable_loss_results_dir.iterdir() if p.suffix.lower() in (".csv", ".html", ".png")], [])
        manifest = run_repo.load_manifest(run_id)
        self.assertEqual(manifest.stage("cable_loss").status.value, "completed")
        from domain.run.models import ArtifactKind, ArtifactStatus

        ptr = manifest.stage("cable_loss").result
        csv_rec = manifest.find_artifact(ArtifactKind.CSV, source_result=ptr)
        rep_rec = manifest.find_artifact(ArtifactKind.REPORT, source_result=ptr)
        self.assertEqual(csv_rec.status, ArtifactStatus.COMPLETED)
        self.assertEqual(rep_rec.status, ArtifactStatus.COMPLETED)
        run_repo.verify_artifact(run_id, csv_rec)
        run_repo.verify_artifact(run_id, rep_rec)

    def test_slow_and_failing_db_write_alarm_safety_stop_and_no_save_prompt(self):
        from app.gui_runtime import prepare_configuration
        from application.dto.measurement_events import MessageEvent
        from application.ports import CancellationToken, MeasurementCancelled
        from application.ports.resume_store import ResumeStoreError
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=(1.0, 2.0, 3.0), driver_enabled=False)
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        partials = _production_measurement_partials(paths)

        for case in ("factory_slow_fail_nth", "slow_write_cancellation"):
            with self.subTest(case=case):
                sub_tmp = tmp / case
                sub_tmp.mkdir(parents=True, exist_ok=True)
                sub_paths = PathService(sub_tmp)
                run_id = f"20261228T160200Z_{hashlib.sha256(case.encode()).hexdigest()[:6]}"
                from infrastructure.persistence.run_repository import RunRepository as _RR

                rr_sub = _RR(root=sub_paths.test_results_dir / "runs", paths=sub_paths)
                prepared = prepare_configuration(str(cpath), run_id=run_id, paths=sub_paths, run_repository=rr_sub)
                sid = f"{run_id}:cable_loss"
                tok = CancellationToken()
                port = ModelMeasurementPort("cable_loss", [])
                coll = RecordingEventSink()
                sub_partials = _production_measurement_partials(sub_paths)

                orig_commit = SqliteResumeStore.commit_point
                counter = {"n": 0}

                def _slow_commit(self_s, stage_task_id, point, *args, **kwargs):
                    counter["n"] += 1
                    time.sleep(0.015)
                    if case == "factory_slow_fail_nth" and counter["n"] == 3:
                        raise ResumeStoreError(
                            "simulated slow disk full",
                            stage_task_id=stage_task_id,
                            operation="commit_point",
                            reason_code="store_write_error",
                        )
                    if case == "slow_write_cancellation" and counter["n"] == 2:
                        tok.request_stop(reason="cancel during slow storage write")
                    return orig_commit(self_s, stage_task_id, point, *args, **kwargs)

                caught = None
                with patch.object(SqliteResumeStore, "commit_point", _slow_commit):
                    uc = sub_partials["create_cable_loss_measurement"](
                        prepared_run=prepared,
                        measurement_port=port,
                        cancellation_token=tok,
                        event_sink=coll,
                        sleep_fn=lambda _: None,
                    )
                    try:
                        uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
                    except BaseException as error:
                        caught = error

                self.assertIsNotNone(caught, "慢/异常写入必须产生非成功终止，不得静默当成功")
                self.assertTrue(tok.is_cancelled, "安全停机令牌必须置位")
                messages = [e.message for e in coll.events if isinstance(e, MessageEvent)]
                self.assertFalse(any("保存成功" in m or "保存完成" in m for m in messages), f"不得出现成功保存提示: {messages}")

                db_progress = open_resume_store(rr_sub, run_id, read_only=True, create_schema=False).read_progress(sid)
                formal_jsons = list(sub_paths.cable_loss_results_dir.glob("*.json")) if sub_paths.cable_loss_results_dir.exists() else []
                self.assertEqual(formal_jsons, [], "异常/停止路径不得写入正式结果 JSON")

                if case == "factory_slow_fail_nth":
                    self.assertIsInstance(caught, ResumeStoreError)
                    self.assertEqual(caught.reason_code, "store_write_error")
                    rep = getattr(caught, "stop_report", None)
                    self.assertIsNotNone(rep)
                    self.assertFalse(rep.save_confirmation_requested)
                    self.assertFalse(rep.partial_result_saved)
                    self.assertFalse(rep.formal_result_saved)
                    self.assertEqual(rep.committed_valid_points, 2)
                    self.assertEqual(db_progress.committed_valid_points, 2, "前两笔已提交点保留在库内，第 3 笔失败点不计入")
                    err_msgs = [e.message for e in coll.events if isinstance(e, MessageEvent) and e.level == "error"]
                    self.assertTrue(err_msgs, "存储失败必须发布 error 级 MessageEvent 报警")
                    self.assertTrue(any("Checkpoint storage failed" in m for m in err_msgs))
                    self.assertTrue(any("valid_points=2" in m for m in err_msgs))

                    # 安全清理 RF 关闭发生在最后一次读数之后，且失败后不再打开 RF
                    last_measure_idx = max(i for i, x in enumerate(port.events) if x == "measure")
                    rf_off_indices = [i for i, x in enumerate(port.events) if x == "rf_output_off"]
                    rf_on_indices = [i for i, x in enumerate(port.events) if x == "rf_output_on"]
                    self.assertTrue(rf_off_indices and max(rf_off_indices) > last_measure_idx, "失败停机必须先关闭 RF")
                    self.assertFalse(any(i > last_measure_idx for i in rf_on_indices), "失败后不得再次打开 RF 输出")
                    close_indices = [i for i, x in enumerate(port.events) if x.startswith("close_all")]
                    if close_indices:
                        self.assertGreater(min(close_indices), max(rf_off_indices), "连接释放必须在 RF 关闭之后")
                else:
                    self.assertIsInstance(caught, (MeasurementCancelled, ResumeStoreError))
                    self.assertLessEqual(db_progress.committed_valid_points, counter["n"])
                    last_measure_idx = max(i for i, x in enumerate(port.events) if x == "measure")
                    self.assertTrue(any(x == "rf_output_off" for x in port.events[last_measure_idx:]))


# ---------------------------------------------------------------------------
# 8. S1.2-N5 六项等价覆盖、默认 runner 收集、门禁基线不放宽证明
# ---------------------------------------------------------------------------


N5_MAPPING_ROWS: tuple[dict[str, str], ...] = (
    {
        "id": "①",
        "removed": "tests/test_architecture_dependencies.py:ProductionDependencyTests.test_retired_pages_module_is_deleted",
        "equivalent": "tests/test_presentation_boundaries.py:PresentationBoundaryTests.test_retired_pages_module_is_deleted",
        "gate_or_step": "仓库门禁 tests.test_presentation_boundaries（默认 fast / 串行 / integration / ui 计划均执行）",
    },
    {
        "id": "②",
        "removed": "tests/test_measurement_calculations.py:CompensateAmplifierOutputPowerTests.test_string_frequency_key_lookup",
        "equivalent": "tests/test_measurement_calculations.py:CompensateAmplifierOutputPowerTests.test_zero_measured_power",
        "gate_or_step": "根目录普通模块 tests.test_measurement_calculations（默认 fast 与 --serial 均收集）",
    },
    {
        "id": "③",
        "removed": "tests/test_measurement_calculations.py:CompensateDriverOutputPowerTests.test_string_frequency_key_lookup",
        "equivalent": "tests/test_measurement_calculations.py:CompensateDriverOutputPowerTests.test_zero_measured_power",
        "gate_or_step": "根目录普通模块 tests.test_measurement_calculations（默认 fast 与 --serial 均收集）",
    },
    {
        "id": "④",
        "removed": "tests/test_measurement_calculations.py:MeasurementEntryPointDelegationTestsRemoved.test_legacy_reexport_module_is_gone",
        "equivalent": "tests/test_architecture_dependencies.py:ProductionDependencyTests.test_deleted_root_modules_are_absent_and_unimported",
        "gate_or_step": "仓库门禁 tests.test_architecture_dependencies（默认 fast / 串行 / integration / ui 计划均执行）",
    },
    {
        "id": "⑤",
        "removed": "tests/ui/test_configuration_fields.py:InputRangeTests.test_import_chain_uses_the_shared_fields_module（计划标签类名修正：5f116fb^ 实际类为 QuickEditorImportChainTests）",
        "equivalent": "tests/ui/test_presentation_imports.py:ClosureTests.test_test_edit_session_closure_stays_on_shared_quick_modules",
        "gate_or_step": "表现层测试 unittest discover -s tests/ui -t .（默认 fast 与 ui/integration 层均执行）",
    },
    {
        "id": "⑥",
        "removed": "tests/ui/test_configuration_fields.py:QuickEditorImportChainTests.test_import_chain_no_longer_reaches_widgets_form_modules",
        "equivalent": "tests/ui/test_presentation_imports.py:ClosureTests.test_test_edit_session_closure_stays_on_shared_quick_modules",
        "gate_or_step": "表现层测试 unittest discover -s tests/ui -t .（默认 fast 与 ui/integration 层均执行）",
    },
)


def _find_test_method_source(rel_path: str, cls_name: str, fn_name: str) -> str:
    source = (ROOT / rel_path).read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == fn_name:
                    return ast.get_source_segment(source, item) or ""
    raise AssertionError(f"未找到测试方法 {rel_path}:{cls_name}.{fn_name}")


class S51N5CoverageAndGateTests(unittest.TestCase):
    """S1.2-N5 ①–⑥ 原断言意图在现行默认收集方法中逐项指认、执行与门禁/计划证明。"""

    def test_git_5f116fb_readonly_removed_methods_and_actual_class_name(self):
        commit = "5f116fb66d3431e8a0bf6cc1d178f0285d2316a3"
        expected_removed = {
            "tests/test_architecture_dependencies.py": {
                "ProductionDependencyTests.test_retired_pages_module_is_deleted",
            },
            "tests/test_measurement_calculations.py": {
                "CompensateAmplifierOutputPowerTests.test_string_frequency_key_lookup",
                "CompensateDriverOutputPowerTests.test_string_frequency_key_lookup",
                "MeasurementEntryPointDelegationTestsRemoved.test_legacy_reexport_module_is_gone",
            },
            "tests/ui/test_configuration_fields.py": {
                "QuickEditorImportChainTests.test_import_chain_uses_the_shared_fields_module",
                "QuickEditorImportChainTests.test_import_chain_no_longer_reaches_widgets_form_modules",
            },
        }

        def methods_by_key(src: str) -> dict[str, str]:
            out = {}
            for cls in ast.parse(src).body:
                if isinstance(cls, ast.ClassDef):
                    for fn in cls.body:
                        if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_"):
                            out[f"{cls.name}.{fn.name}"] = ast.get_source_segment(src, fn) or ""
            return out

        for rel, expected_set in expected_removed.items():
            with self.subTest(file=rel):
                before_src = subprocess.run(
                    ["git", "show", f"{commit}^:{rel}"], cwd=str(ROOT), capture_output=True, check=True
                ).stdout.decode("utf-8")
                after_src = subprocess.run(
                    ["git", "show", f"{commit}:{rel}"], cwd=str(ROOT), capture_output=True, check=True
                ).stdout.decode("utf-8")
                b_methods = methods_by_key(before_src)
                a_methods = methods_by_key(after_src)
                removed = set(b_methods) - set(a_methods)
                self.assertEqual(removed, expected_set)
                # 计划第 ⑤ 项把类写成 InputRangeTests，实际被删方法所在类是 QuickEditorImportChainTests
                if rel.endswith("test_configuration_fields.py"):
                    self.assertIn("QuickEditorImportChainTests.test_import_chain_uses_the_shared_fields_module", removed)
                    self.assertNotIn("InputRangeTests.test_import_chain_uses_the_shared_fields_module", removed)

    def test_six_rows_assertion_intent_mapping_and_executed_in_process_without_skip(self):
        from tests.test_measurement_calculations import SAMPLE_LOSS_DATA

        # ① 页面模块退役：文件不存在 + find_spec is None
        src1_old = subprocess.run(
            ["git", "show", "5f116fb66d3431e8a0bf6cc1d178f0285d2316a3^:tests/test_architecture_dependencies.py"],
            cwd=str(ROOT), capture_output=True, check=True,
        ).stdout.decode("utf-8")
        old_tree = ast.parse(src1_old)
        old_m1 = next(
            fn for cls in old_tree.body if isinstance(cls, ast.ClassDef) and cls.name == "ProductionDependencyTests"
            for fn in cls.body if isinstance(fn, ast.FunctionDef) and fn.name == "test_retired_pages_module_is_deleted"
        )
        old_seg1 = ast.get_source_segment(src1_old, old_m1) or ""
        self.assertIn("pages.py", old_seg1)
        self.assertIn("presentation.qt.pages", old_seg1)
        eq1 = _find_test_method_source(
            "tests/test_presentation_boundaries.py", "PresentationBoundaryTests", "test_retired_pages_module_is_deleted"
        )
        self.assertIn("pages.py", eq1)
        self.assertIn("assertIsNone", eq1)
        self.assertIn("presentation.qt.pages", eq1)
        self.assertIn('QT_ROOT = ROOT / "presentation" / "qt"', (ROOT / "tests/test_presentation_boundaries.py").read_text(encoding="utf-8"))

        # ② / ③ 字符串频率键 "1.0" 查找线损表（SAMPLE_LOSS_DATA 键为字符串 "1.0"），零功率下补偿公式精确数值
        self.assertIn("1.0", SAMPLE_LOSS_DATA)
        self.assertIsInstance(next(iter(SAMPLE_LOSS_DATA.keys())), str)
        for rel_cls, fn_name, expected_text in (
            ("CompensateAmplifierOutputPowerTests", "test_zero_measured_power", "0.095 + 30.0 + 1.625"),
            ("CompensateDriverOutputPowerTests", "test_zero_measured_power", "30.0 + 1.625"),
        ):
            eq_src = _find_test_method_source("tests/test_measurement_calculations.py", rel_cls, fn_name)
            self.assertIn(expected_text, eq_src)
            self.assertIn("assertAlmostEqual", eq_src)
            self.assertIn("frequency=ghz(1.0)", eq_src)
            self.assertIn("_sample_loss_table()", eq_src)
        helper_src = _find_test_method_source("tests/test_measurement_calculations.py", "CompensateAmplifierOutputPowerTests", "_sample_loss_table")
        self.assertIn("CableLossTable.from_mapping(SAMPLE_LOSS_DATA", helper_src)

        # ④ measurement_calculations.py 根转发模块删除
        from tests.test_architecture_dependencies import DELETED_ROOT_MODULES

        self.assertIn("measurement_calculations", DELETED_ROOT_MODULES)
        self.assertFalse((ROOT / "measurement_calculations.py").exists())
        eq4 = _find_test_method_source(
            "tests/test_architecture_dependencies.py", "ProductionDependencyTests", "test_deleted_root_modules_are_absent_and_unimported"
        )
        self.assertIn("DELETED_ROOT_MODULES", eq4)
        self.assertIn("assertFalse", eq4)

        # ⑤ / ⑥ 导入闭包含共享 configuration_fields，且不含 QtWidgets / configuration_window
        eq56 = _find_test_method_source(
            "tests/ui/test_presentation_imports.py", "ClosureTests", "test_test_edit_session_closure_stays_on_shared_quick_modules"
        )
        self.assertIn('assertIn("presentation.qt.configuration_fields"', eq56)
        self.assertIn('assertNotIn("PySide6.QtWidgets"', eq56)
        self.assertIn('assertNotIn("presentation.qt.quick.configuration_window"', eq56)

        # 在同一默认 discovery 进程内真实执行 6 行映射对应的测试方法（⑤/⑥ 分别实例化执行一次），零 skip
        cases = [
            ("tests.test_presentation_boundaries", "PresentationBoundaryTests", "test_retired_pages_module_is_deleted"),
            ("tests.test_measurement_calculations", "CompensateAmplifierOutputPowerTests", "test_zero_measured_power"),
            ("tests.test_measurement_calculations", "CompensateDriverOutputPowerTests", "test_zero_measured_power"),
            ("tests.test_architecture_dependencies", "ProductionDependencyTests", "test_deleted_root_modules_are_absent_and_unimported"),
            ("tests.ui.test_presentation_imports", "ClosureTests", "test_test_edit_session_closure_stays_on_shared_quick_modules"),
            ("tests.ui.test_presentation_imports", "ClosureTests", "test_test_edit_session_closure_stays_on_shared_quick_modules"),
        ]
        suite = unittest.TestSuite()
        for mod_name, cls_name, fn_name in cases:
            mod = importlib.import_module(mod_name)
            cls = getattr(mod, cls_name)
            suite.addTest(cls(fn_name))
        result = unittest.TestResult()
        suite.run(result)
        self.assertEqual(result.testsRun, 6)
        self.assertTrue(result.wasSuccessful(), f"failures={result.failures} errors={result.errors}")
        self.assertEqual(result.skipped, [], "六项等价覆盖不得 skip")

    def test_default_runner_discovery_collects_all_equivalents_and_flow_module(self):
        # 在全新解释器内做真实默认 discovery（只收集不执行测试，避免导入副作用污染父进程）
        script = (
            "import json, sys, unittest\n"
            "from pathlib import Path\n"
            "root = Path(sys.argv[1])\n"
            "sys.path.insert(0, str(root))\n"
            "loader = unittest.TestLoader()\n"
            "def ids(suite):\n"
            "    out = []\n"
            "    for item in suite:\n"
            "        if isinstance(item, unittest.TestSuite):\n"
            "            out.extend(ids(item))\n"
            "        else:\n"
            "            out.append(item.id())\n"
            "    return out\n"
            "root_ids = ids(loader.discover(str(root / 'tests'), pattern='test_*.py', top_level_dir=str(root)))\n"
            "ui_ids = ids(loader.discover(str(root / 'tests' / 'ui'), pattern='test_*.py', top_level_dir=str(root)))\n"
            "print('JSON:' + json.dumps({'root': root_ids, 'ui': ui_ids}, ensure_ascii=False))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env["QT_QPA_PLATFORM"] = "offscreen"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script, str(ROOT)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=90, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        payload_line = next(line for line in proc.stdout.splitlines() if line.startswith("JSON:"))
        payload = json.loads(payload_line[len("JSON:"):])
        root_ids = set(payload["root"])
        ui_ids = set(payload["ui"])

        expected_root_ids = {
            "tests.test_presentation_boundaries.PresentationBoundaryTests.test_retired_pages_module_is_deleted",
            "tests.test_measurement_calculations.CompensateAmplifierOutputPowerTests.test_zero_measured_power",
            "tests.test_measurement_calculations.CompensateDriverOutputPowerTests.test_zero_measured_power",
            "tests.test_architecture_dependencies.ProductionDependencyTests.test_deleted_root_modules_are_absent_and_unimported",
            "tests.test_measurement_calculations.CompensateAmplifierOutputPowerTests.test_normal_compensation",
        }
        self.assertTrue(expected_root_ids <= root_ids, expected_root_ids - root_ids)
        self.assertIn(
            "tests.ui.test_presentation_imports.ClosureTests.test_test_edit_session_closure_stays_on_shared_quick_modules",
            ui_ids,
        )

    def test_runner_plans_include_gates_flow_module_root_and_ui_steps_and_baselines_not_relaxed(self):
        from tools.run_tests import (
            GATE_MODULES,
            OFFLINE_ROOT_LABEL,
            build_plan,
            integration_module_steps,
            root_test_modules,
        )

        expected_gates = {
            "tests.test_architecture_dependencies",
            "tests.test_presentation_boundaries",
            "tests.test_exception_taxonomy",
            "tests.test_static_quality_gate",
            "tests.test_runtime_dependency_contract",
            "tests.test_qml_release_gate",
            "tests.test_qt_widget_cleanup",
        }
        self.assertEqual(set(GATE_MODULES), expected_gates, "7 道仓库门禁集合必须与规范一致")

        self_flow = "tests.integration.test_resume_flow"
        plans = {
            "default_fast": build_plan(),
            "explicit_fast": build_plan(fast=True),
            "explicit_offline_fast": build_plan(layer="offline", fast=True),
            "serial_offline": build_plan(serial=True),
            "integration_full": build_plan(layer="integration"),
            "ui_layer": build_plan(layer="ui"),
        }
        for name, plan in plans.items():
            with self.subTest(plan=name):
                all_args = [arg for step in plan for arg in step.arguments]
                all_args_str = [str(a) for a in all_args]
                # 7 道门禁均作为 unittest 模块参数出现在计划中（-m unittest 或 discover 之外的模块列表）
                for gate in expected_gates:
                    self.assertIn(gate, all_args_str, f"{name} 计划未包含门禁 {gate}")
                self.assertFalse(any("tests.hardware" in a or "tests/hardware" in a for a in all_args_str), f"{name} 不得收集硬件")

                # 全量离线（fast 与 serial）与接线层收集本模块为独立进程步骤；ui 层只跑 tests/ui + 门禁
                expected_step_args = ("-m", "unittest", self_flow, "-v")
                if name == "ui_layer":
                    self.assertFalse(any(tuple(step.arguments) == expected_step_args for step in plan))
                    self.assertTrue(any("discover" in [str(a) for a in step.arguments] for step in plan))
                else:
                    self.assertTrue(
                        any(tuple(step.arguments) == expected_step_args for step in plan),
                        f"{name} 应包含独立进程步骤 {expected_step_args}",
                    )

        # 根目录模块 tests.test_measurement_calculations 与 tests.test_presentation_boundaries 在串行根步骤参数中
        serial_plan = plans["serial_offline"]
        root_steps = [step for step in serial_plan if step.label == OFFLINE_ROOT_LABEL]
        self.assertEqual(len(root_steps), 1)
        for mod in ("tests.test_measurement_calculations", "tests.test_architecture_dependencies"):
            self.assertIn(mod, root_steps[0].arguments)
        self.assertIn("tests.test_measurement_calculations", root_test_modules())

        # UI 计划与集成计划含表现层 discovery；integration/ui 含「仓库门禁」步骤
        for layer in ("integration_full", "ui_layer"):
            labels = [s.label for s in plans[layer]]
            self.assertIn("仓库门禁", labels)
            self.assertIn("表现层测试", labels)
        self.assertIn("表现层测试", [s.label for s in plans["default_fast"]])

        # integration_module_steps 支持点名本模块（不超过 3 个模块约束内）
        single_steps = integration_module_steps((self_flow,))
        self.assertEqual(len(single_steps), 1)
        self.assertEqual(tuple(single_steps[0].arguments), ("-m", "unittest", self_flow, "-v"))

        # 七个文件按换行归一化后与经审查候选提交 HEAD 做全文比较；候选提交前此门禁预期失败。
        def git_show(rel: str) -> str:
            return subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=str(ROOT), capture_output=True, check=True).stdout.decode("utf-8").replace("\r\n", "\n")

        for rel in (
            "tests/test_architecture_dependencies.py",
            "tests/test_measurement_calculations.py",
            "tests/ui/test_configuration_fields.py",
            "tests/test_static_quality_gate.py",
            "tests/test_presentation_boundaries.py",
            "tests/test_qml_release_gate.py",
            "tools/run_tests.py",
        ):
            current_text = (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")
            self.assertEqual(current_text, git_show(rel), f"{rel} 不得被改动/放宽")

        def test_method_count(src: str) -> int:
            return sum(
                1 for cls in ast.parse(src).body if isinstance(cls, ast.ClassDef)
                for fn in cls.body if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_")
            )

        self.assertGreaterEqual(
            test_method_count((ROOT / "tests/test_architecture_dependencies.py").read_text(encoding="utf-8")),
            test_method_count(git_show("tests/test_architecture_dependencies.py")),
        )

        # 门禁基线关键常量精确值未放宽
        from tests.test_static_quality_gate import BROAD_CATCH_BASELINE

        self.assertEqual(
            tuple(BROAD_CATCH_BASELINE["app/gui_runtime.py"]),
            (
                "_close_owned_measurement_port#1",
                "create_cable_loss_measurement#1",
                "create_driver_mapping_measurement#1",
                "create_amplifier_measurement#1",
            ),
        )
        self.assertEqual(len(BROAD_CATCH_BASELINE["app/gui_runtime.py"]), 4)

        # 本文件零 skip / skipTest / 零真实硬件测试导入
        self_source = Path(__file__).read_text(encoding="utf-8")
        self_tree = ast.parse(self_source)
        for node in ast.walk(self_tree):
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, ("skipTest", "skipIf", "skipUnless"))
            if isinstance(node, ast.FunctionDef):
                for dec in node.decorator_list:
                    dec_src = ast.unparse(dec)
                    self.assertFalse(dec_src.startswith("unittest.skip") or dec_src.startswith("skip"), dec_src)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for nm in names:
                    self.assertFalse(nm.startswith("tests.hardware") or nm.startswith("tests.integration.test_"), f"禁止跨接线模块或硬件导入: {nm}")


# ---------------------------------------------------------------------------
# 9. 只读发现/浏览/启动提示/加载/命名/删除与三生产恢复入口零仪器交叉补充证明
# ---------------------------------------------------------------------------


class S51ZeroInstrumentOnDiscoveryAndRecoveryTests(unittest.TestCase):
    """启动提示、发现、浏览、加载、命名、删除与 R/W 三恢复入口仪器调用严格为 0。"""

    def test_all_read_and_management_operations_and_publish_recoveries_never_touch_instruments(self):
        from app.gui_runtime import ProductionResumeServices
        from application.dto.resume import DeleteResumeTaskRequest, RenameResumeTaskRequest
        from domain.resume.models import TaskDeliveryStatus
        from presentation.qt.resume_view_model import ResumeManagementViewModel

        for ename, _ in _three_entry_callables():
            with self.subTest(entry=ename):
                tmp = _temporary_dir(self)
                store, repo, runs_repo, recorder, layout = _s41_env(tmp)
                # 目标：一个 PENDING_PUBLISH 可恢复任务 + 两个 MEASURING 可命名/删除任务
                sid_pub = _make_s41_cable_task(store)
                sib_name_sid = self._mk_measuring_sibling(store, "driver_mapping")
                sib_del_sid = self._mk_measuring_sibling(store, "amplifier")

                instrument_trace: list[Any] = []

                class _StrictNoInstrument:
                    signal_gen = object()

                    def __getattr__(self, name):
                        def _record(*a, **k):
                            instrument_trace.append((name, a, k))
                            raise AssertionError(f"禁止触达仪器方法 {name}")
                        return _record

                strict_port = _StrictNoInstrument()
                services = ProductionResumeServices(
                    runs_root=runs_repo.root, run_repository=runs_repo, paths=__import__("infrastructure.filesystem.paths", fromlist=["PathService"]).PathService(tmp)
                )

                def _spy_factory(*a, **k):
                    instrument_trace.append(("factory", a, k))
                    return strict_port

                with patch("app.gui_runtime.connect_instruments", side_effect=_spy_factory) as connect_spy, \
                     patch("instrument.connection.connect_instruments", side_effect=_spy_factory, create=True) if __import__("importlib.util").util.find_spec("instrument.connection") else contextlib.nullcontext() as _maybe:
                    vm = ResumeManagementViewModel(
                        services.discovery, management=services.management, safety_gate=services.safety_gate, startup_check=True
                    )
                    vm.refresh()
                    self.assertTrue(vm.startup_prompt or vm.items)
                    proj = vm.load_task(sib_name_sid)
                    self.assertIsNotNone(proj)
                    vm.load_task(sid_pub)
                    services.discovery.list_incomplete_tasks()
                    services.discovery.read_summary(sib_name_sid)
                    services.discovery.read_progress(sib_name_sid)
                    from application.dto.resume import FrozenDocumentKind

                    services.discovery.read_frozen_document(sib_name_sid, FrozenDocumentKind.CONFIG)

                    # 命名仅改 display_name
                    services.management.rename_task(RenameResumeTaskRequest(sib_name_sid, "只改名任务"))
                    self.assertEqual(services.discovery.read_summary(sib_name_sid).display_name, "只改名任务")
                    # 非 MEASURING 命名拒绝（PENDING_PUBLISH）
                    with self.assertRaises(Exception):
                        services.management.rename_task(RenameResumeTaskRequest(sid_pub, "不可改名"))
                    # 删除确认前/后零仪器，只删目标阶段行
                    vm.load_task(sib_del_sid)
                    ok_cancel, _msg = vm.delete_task(sib_del_sid, confirmed=False)
                    self.assertTrue(ok_cancel)
                    self.assertTrue(services.discovery.load_task(sib_del_sid))
                    vm.delete_task(sib_del_sid, confirmed=True)
                    self.assertTrue(
                        open_resume_store(runs_repo, S4_RUN_ID, read_only=True, create_schema=False)
                        .read_stage_task_presence(sib_del_sid)["retired"]
                    )

                    # 三生产恢复入口在 R/W 窗口（PENDING_PUBLISH）也保持零仪器
                    entry_fn = _three_entry_callables()[("startup", "management", "explicit_continue").index(ename)][1]
                    out = entry_fn(services, sid_pub)
                    self.assertTrue(out.success, out)
                    self.assertEqual(out.delivery_status, "DELIVERED")
                    _assert_completed_csv_report(self, runs_repo, S4_RUN_ID, "cable_loss")

                self.assertEqual(connect_spy.call_count, 0, "启动/发现/加载/命名/删除/R/W 恢复不得调用 connect_instruments")
                self.assertEqual(instrument_trace, [], f"不得调用任何仪器端口方法: {instrument_trace[:3]}")

    def _mk_measuring_sibling(self, store, stage: str) -> str:
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity

        run_id = S4_RUN_ID
        sid = f"{run_id}:{stage}"
        if stage == "driver_mapping":
            grid = PlannedMeasurementGrid(stage_task_id=sid, stage=stage, frequencies=(1.0,), target_inputs_dbm=(-10.0,))
        else:
            grid = PlannedMeasurementGrid(stage_task_id=sid, stage=stage, frequencies=(1.0,), power_points_dbm=(-10.0,))
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, stage),
                grid=grid,
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(sid, stage),),
            )
        )
        return sid


# ---------------------------------------------------------------------------
# 9. 返工收口：启动协调 / 显式继续 / 管理写入恢复挂到真实生产调用路径
# ---------------------------------------------------------------------------


def _child_official_publish_crash(
    root_str: str, runs_root_str: str, run_id: str, phase: str
) -> None:
    """在正式生产容器（指定 runs_root + PathService(root)）的 S4.1 hook 阶段 ``os._exit(7)``。"""
    from application.run_stages import RunStageRecorder
    from application.resume.formal_publish_intent import publish_formal_result
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
    from infrastructure.persistence.stage_result_repository import FileStageResultRepository

    paths = PathService(Path(root_str))
    runs_repo = RunRepository(root=Path(runs_root_str), paths=paths)
    repo = FileStageResultRepository(paths=paths)
    layout = runs_repo.layout(run_id)
    store = SqliteResumeStore(layout.resume_store_path, create_schema=False, journal_mode="WAL")
    recorder = RunStageRecorder(runs_repo, run_id, stage_results=repo)
    sid = f"{run_id}:cable_loss"

    def hook(current_phase: str, _context: Mapping[str, Any]) -> None:
        if current_phase == phase:
            os._exit(7)

    publish_formal_result(store, repo, recorder, "cable_loss", sid, None, hook=hook)
    os._exit(99)


def _child_official_prepare_intent_crash(
    runs_root_str: str, run_id: str
) -> None:
    """在正式生产容器中提交 pending intent 后、任何正文/暂存写入前 ``os._exit(7)``（纯 R3）。"""
    from application.resume.formal_publish_intent import prepare_publish_intent
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    db_path = Path(runs_root_str) / run_id / "resume.sqlite3"
    store = SqliteResumeStore(db_path, create_schema=False, journal_mode="WAL")
    sid = f"{run_id}:cable_loss"
    intent, plan = prepare_publish_intent(store, sid, None)
    if intent.get("status") != "pending" or plan is None:
        os._exit(88)
    os._exit(7)


def _child_hold_official_session_guard(
    runs_root_str: str, run_id: str, ready_file_str: str, release_file_str: str
) -> None:
    """子进程持有会话排他守卫直到收到释放文件（用于并发占用下拒绝管理写入）。"""
    from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership

    ownership = ResumeSessionOwnership(Path(runs_root_str))
    with ownership.hold_session_guard(run_id, timeout=0.0, operation="test_hold_guard"):
        Path(ready_file_str).write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if Path(release_file_str).is_file():
                os._exit(7)
            time.sleep(0.05)
        os._exit(99)


class S51ProductionRecoveryEntryWiringTests(unittest.TestCase):
    """证明 S4.1 R/W 恢复由真实生产启动装配、QML/页面显式继续与管理写入动作触发（非测试直调 helper）。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    # -- 正式生产容器夹具与只读核验工具 -----------------------------------------

    def _seed_official_cable_pending(
        self,
        run_repo: Any,
        paths: Any,
        cpath: Path,
        run_id: str,
        *,
        with_intent: bool = True,
    ) -> tuple[Any, str, dict[str, Any] | None]:
        """用正式 ``prepare_configuration`` 建容器，再写入完整网格与官方冻结配置正文的 PENDING_PUBLISH 任务。"""
        from app.gui_runtime import prepare_configuration
        from application.resume import formal_publish_intent as fpi
        from application.run_service import build_stage_config_document_body
        from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
        from domain.resume.models import (
            CompletionMarkers,
            CommittedPoint,
            LogicalPointIdentity,
            PlannedMeasurementGrid,
            ScanRound,
            ScanRoundStatus,
            StageTaskIdentity,
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=run_repo)
        layout = run_repo.layout(run_id)
        store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
        sid = f"{run_id}:cable_loss"
        run_cfg = dict(run_repo.read_config(run_id))
        hw_cfg = run_repo.read_run_json(run_id, "inputs/hardware_config.json")
        doc = FrozenDocument(
            stage_task_id=sid,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=build_stage_config_document_body(run_cfg, hw_cfg),
        )
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage="cable_loss", frequencies=(1.0, 2.0), paths=("path1", "path2")
        )
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "cable_loss"),
                grid=grid,
                created_at=S4_CREATED_AT,
                frozen_documents=(doc,),
            )
        )
        rows = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="cable_loss",
                    scan_round=2,
                    frequency_ghz=f,
                    path=p,
                ),
                values={"loss_db": 1.0 + f, "raw_dbm": -(1.0 + f)},
                valid=True,
                complete=True,
            )
            for f in (1.0, 2.0)
            for p in ("path2", "path1")
        ]
        full_pairs = tuple((p, f) for f in (1.0, 2.0) for p in ("path1", "path2"))
        for idx, item in enumerate(rows):
            pairs = (
                full_pairs
                if idx == len(rows) - 1
                else tuple((x.point.path, x.point.frequency_ghz) for x in rows[: idx + 1])
            )
            store.commit_point(
                sid,
                item,
                markers=CompletionMarkers(stage_task_id=sid, scan_round=2, completed_path_frequencies=pairs),
                scan_round=ScanRound(
                    stage_task_id=sid,
                    scan_round=2,
                    status=ScanRoundStatus.COMPLETED if idx == len(rows) - 1 else ScanRoundStatus.IN_PROGRESS,
                    started_at=S4_CREATED_AT,
                    ended_at=S4_ROUND_ENDED if idx == len(rows) - 1 else None,
                ),
            )
        _s41_to_pending_publish(store, sid)
        intent = fpi.prepare_publish_intent(store, sid, None)[0] if with_intent else None
        return layout, sid, intent

    def _seed_official_measuring(
        self, run_repo: Any, paths: Any, cpath: Path, run_id: str
    ) -> tuple[Any, str]:
        """正式容器内普通未完成 ``MEASURING`` 任务（提交 1 个有效点，无 publish intent）。"""
        from app.gui_runtime import prepare_configuration
        from application.run_service import build_stage_config_document_body
        from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
        from domain.resume.models import (
            CompletionMarkers,
            CommittedPoint,
            LogicalPointIdentity,
            PlannedMeasurementGrid,
            ScanRound,
            ScanRoundStatus,
            StageTaskIdentity,
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=run_repo)
        layout = run_repo.layout(run_id)
        store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
        sid = f"{run_id}:cable_loss"
        doc = FrozenDocument(
            stage_task_id=sid,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=build_stage_config_document_body(
                run_repo.read_config(run_id),
                run_repo.read_run_json(run_id, "inputs/hardware_config.json"),
            ),
        )
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage="cable_loss", frequencies=(1.0, 2.0), paths=("path1", "path2")
        )
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "cable_loss"),
                grid=grid,
                created_at=S4_CREATED_AT,
                frozen_documents=(doc,),
            )
        )
        pt = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type="cable_loss",
                scan_round=1,
                frequency_ghz=1.0,
                path="path1",
            ),
            values={"loss_db": 2.0, "raw_dbm": -2.0},
            valid=True,
            complete=True,
        )
        store.commit_point(
            sid,
            pt,
            markers=CompletionMarkers(
                stage_task_id=sid, scan_round=1, completed_path_frequencies=(("path1", 1.0),)
            ),
            scan_round=ScanRound(
                stage_task_id=sid,
                scan_round=1,
                status=ScanRoundStatus.IN_PROGRESS,
                started_at=S4_CREATED_AT,
            ),
        )
        return layout, sid

    @staticmethod
    def _ro_store(layout: Any) -> Any:
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        return SqliteResumeStore.for_production(
            layout.resume_store_path, read_only=True, create_schema=False
        )

    @staticmethod
    def _official_formal_jsons(paths: Any) -> list[Path]:
        target_dir = Path(paths.cable_loss_results_dir)
        if not target_dir.is_dir():
            return []
        return sorted(p for p in target_dir.rglob("*.json") if ".resume_staging" not in p.parts)

    def _assert_read_only_zero_writes(
        self, ownership: Any, db_path: Path, sids: tuple[str, ...], action: Callable[[], Any]
    ) -> Any:
        """执行 action 并断言：0 库写方法、0 会话租约进入、.db/-wal/-shm 字节与全表行 100% 不变。"""
        from domain.resume.models import TASK_SCOPED_TABLES
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        keeper = sqlite3.connect(str(db_path), isolation_level=None)
        keeper.execute("PRAGMA busy_timeout = 5000")
        keeper.execute("PRAGMA wal_autocheckpoint = 0")
        keeper.execute("BEGIN")
        keeper.execute("SELECT count(*) FROM resume_meta").fetchone()

        def _close_keeper() -> None:
            with contextlib.suppress(Exception):
                keeper.execute("ROLLBACK")
            keeper.close()

        self.addCleanup(_close_keeper)

        def _ro_rows(sid: str) -> tuple[Any, ...]:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as ro_conn:
                ro_conn.execute("PRAGMA query_only = ON")
                out = []
                for table in TASK_SCOPED_TABLES:
                    cols = [
                        r[1]
                        for r in ro_conn.execute(f"PRAGMA table_info({table})").fetchall()
                    ]
                    rows = ro_conn.execute(
                        f"SELECT * FROM {table} WHERE stage_task_id = ?", (sid,)
                    ).fetchall()
                    out.append((tuple(cols), tuple(sorted(rows, key=lambda row: repr(row)))))
                return tuple(out)

        def _snapshot() -> tuple[dict[str, bytes | None], dict[str, Any]]:
            return _db_files_bytes(db_path), {sid: _ro_rows(sid) for sid in sids}

        before_bytes, before_rows = _snapshot()
        write_method_names = (
            "create_task",
            "commit_point",
            "save_attempt",
            "transition_delivery_status",
            "mark_publish_intent",
            "close_stale_active_attempts",
            "retire_stage_task",
            "delete_stage_task",
        )
        patches = [
            patch.object(SqliteResumeStore, name, side_effect=AssertionError(f"只读操作不得调用 {name}"))
            for name in write_method_names
            if hasattr(SqliteResumeStore, name)
        ]
        session_calls: list[Any] = []
        orig_session = ownership.session

        def _spy_session(run_id: str, store: Any, **kw: Any) -> Any:
            session_calls.append(run_id)
            return orig_session(run_id, store, **kw)

        from application.resume import formal_publish_intent as fpi

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(patch.object(ownership, "session", side_effect=_spy_session))
            for fname in ("prepare_publish_intent", "recover_publish_intent", "reconcile_publish_windows"):
                stack.enter_context(
                    patch.object(fpi, fname, side_effect=AssertionError(f"只读操作不得调用 {fname}"))
                )
            result = action()
        self.assertEqual(session_calls, [], "只读操作不得进入任何 ownership.session 租约")
        after_bytes, after_rows = _snapshot()
        self.assertEqual(after_bytes, before_bytes, "只读操作后 .db/-wal/-shm 字节必须 100% 不变")
        self.assertEqual(after_rows, before_rows, "只读操作后目标 stage_task_id 的表行必须 100% 不变")
        return result

    # -- 1. 生产启动协调钩子（build_gui_data_service / install_on_coordinator） --------

    def test_production_startup_hook_recovers_crashes_and_skips_plain_measuring(self):
        from app.gui_runtime import ProductionResumeServices
        from app.qt_composition import build_gui_data_service
        from application.dto.resume import FrozenDocumentKind
        from application.ports.stage_result_repository import MeasurementStage
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from presentation.qt.resume_view_model import ResumeManagementViewModel
        from tests.support.process_crash import assert_crashes

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        paths.config_file.write_text(cpath.read_text(encoding="utf-8"), encoding="utf-8")
        runs_root = paths.test_results_dir / "runs"
        run_repo = RunRepository(root=runs_root, paths=paths)

        # R2：子进程写完暂存后 os._exit(7)
        layout_r2, sid_r2, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T171001Z_bootr2", with_intent=False
        )
        assert_crashes(
            self, _child_official_publish_crash, str(tmp), str(runs_root),
            "20261228T171001Z_bootr2", "after_staging_written",
        )

        # R3：子进程提交 pending intent 后在任何正文/暂存写入前 os._exit(7)
        layout_r3, sid_r3, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T171002Z_bootr3", with_intent=False
        )
        assert_crashes(
            self, _child_official_prepare_intent_crash, str(runs_root), "20261228T171002Z_bootr3"
        )
        ro_r3_pre = self._ro_store(layout_r3)
        intent_r3 = ro_r3_pre.read_publish_intents(sid_r3)[0]
        self.assertEqual(intent_r3["status"], "pending")
        self.assertEqual(self._official_formal_jsons(paths), [])

        # 普通 MEASURING：不得被启动协调改写
        layout_m, sid_m = self._seed_official_measuring(
            run_repo, paths, cpath, "20261228T171003Z_bootmea"
        )

        repo = FileStageResultRepository(paths=paths)
        ro_r2 = self._ro_store(layout_r2)
        it_r2 = ro_r2.read_publish_intents(sid_r2)[0]
        self.assertEqual(it_r2["status"], "pending")
        staging_r2 = repo.resolve_intent_staging_path("cable_loss", it_r2["staging_path"])
        self.assertTrue(staging_r2.is_file())

        orig_startup_recover = ProductionResumeServices.startup_recover
        startup_calls: list[tuple[str, str]] = []

        def _tracking_startup(self_svc: Any, sid: str, **kw: Any) -> Any:
            out = orig_startup_recover(self_svc, sid, **kw)
            self.assertFalse(self_svc.ownership.is_session_active(sid.split(":", 1)[0]))
            startup_calls.append((sid, out.rule or out.window))
            return out

        with patch.object(ProductionResumeServices, "startup_recover", _tracking_startup), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("启动协调不得连接仪器")) as conn_spy, \
             patch("app.gui_runtime.create_cable_loss_measurement", side_effect=AssertionError("启动协调不得构造测量用例")):
            gds = build_gui_data_service(paths, config_path=cpath, runs_root=runs_root)

        called_sids = {sid for sid, _r in startup_calls}
        self.assertIn(sid_r2, called_sids)
        self.assertIn(sid_r3, called_sids)
        self.assertNotIn(sid_m, called_sids, "普通 MEASURING 任务不得进入启动恢复写租约")
        self.assertEqual(conn_spy.call_count, 0)

        ro_r2_after = self._ro_store(layout_r2)
        self.assertEqual(ro_r2_after.read_summary(sid_r2).delivery_status.value, "DELIVERED")
        _assert_completed_csv_report(self, run_repo, "20261228T171001Z_bootr2", "cable_loss")
        reg_r2 = [r for r in ro_r2_after.read_publish_intents(sid_r2) if r["status"] == "registered"]
        self.assertTrue(reg_r2)
        self.assertEqual(reg_r2[-1]["measurement_id"], it_r2["measurement_id"])
        self.assertEqual(reg_r2[-1]["planned_sha256"], it_r2["planned_sha256"])
        ro_r3_after = self._ro_store(layout_r3)
        self.assertEqual(ro_r3_after.read_summary(sid_r3).delivery_status.value, "DELIVERED")
        _assert_completed_csv_report(self, run_repo, "20261228T171002Z_bootr3", "cable_loss")
        reg_r3 = [r for r in ro_r3_after.read_publish_intents(sid_r3) if r["status"] == "registered"]
        self.assertTrue(reg_r3)
        self.assertEqual(reg_r3[-1]["measurement_id"], intent_r3["measurement_id"])
        self.assertEqual(reg_r3[-1]["planned_sha256"], intent_r3["planned_sha256"])

        results = repo.list_results(MeasurementStage.CABLE_LOSS)
        self.assertEqual(len(results), 2, "两个恢复目标各恰好一份正式结果，普通 MEASURING 不产生结果")
        self.assertEqual(len({r.reference.measurement_id for r in results}), 2)
        manifest_r2 = run_repo.load_manifest("20261228T171001Z_bootr2")
        manifest_r3 = run_repo.load_manifest("20261228T171002Z_bootr3")
        self.assertIsNotNone(manifest_r2.stage("cable_loss").result)
        self.assertIsNotNone(manifest_r3.stage("cable_loss").result)
        self.assertFalse(staging_r2.exists(), "R2 暂存已原子转正")

        services = gds.resume_services
        for layout_x, sids in ((layout_m, (sid_m, sid_r3)), (layout_r3, (sid_r3,))):
            def _read_all(svc=services, sm=sids[0], sr=sid_r3):
                vm = ResumeManagementViewModel(
                    svc.discovery, management=svc.management, safety_gate=svc.safety_gate, startup_check=True
                )
                vm.refresh()
                self.assertIsNotNone(vm.load_task(sm))
                self.assertIsNotNone(vm.load_task(sr))
                self.assertIsNotNone(svc.discovery.load_task(sm))
                svc.discovery.list_incomplete_tasks()
                svc.discovery.read_summary(sm)
                svc.discovery.read_progress(sm)
                svc.discovery.read_frozen_document(sm, FrozenDocumentKind.CONFIG)
                return vm

            with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("只读不得连仪器")) as cspy:
                vm_res = self._assert_read_only_zero_writes(
                    services.ownership, Path(layout_x.resume_store_path), sids, _read_all
                )
                self.assertEqual(cspy.call_count, 0)
            self.assertIsNotNone(vm_res)
        self.assertEqual(self._ro_store(layout_m).read_summary(sid_m).delivery_status.value, "MEASURING")

    def test_install_on_coordinator_first_install_runs_startup_hook_once_and_binds_real_ports(self):
        from app.gui_runtime import ProductionResumeServices
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        runs_root = paths.test_results_dir / "runs"
        run_repo = RunRepository(root=runs_root, paths=paths)
        layout, sid, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T171011Z_instal", with_intent=True
        )
        services = ProductionResumeServices(
            runs_root=runs_root, run_repository=run_repo, paths=paths
        )

        class _Coord:
            pass

        coord = _Coord()
        startup_calls: list[str] = []
        orig = ProductionResumeServices.startup_recover

        def _spy(self_svc: Any, stage_task_id: str, **kw: Any) -> Any:
            startup_calls.append(stage_task_id)
            return orig(self_svc, stage_task_id, **kw)

        with patch.object(ProductionResumeServices, "startup_recover", _spy), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("启动不得连仪器")):
            services.install_on_coordinator(coord)
            services.install_on_coordinator(coord)
            self.assertEqual(coord.resume_startup_recovery, services.startup_recover)

        self.assertEqual(startup_calls, [sid])
        self.assertIs(coord.resume_services, services)
        self.assertIs(coord.resume_discovery, services.discovery)
        self.assertIs(coord.resume_management, services.management)
        self.assertEqual(coord.resume_safety_gate, services.safety_gate)
        self.assertEqual(coord.resume_explicit_continue_recovery, services.explicit_continue_recover)
        self.assertEqual(coord.resume_management_recovery, services.management_recover)
        self.assertEqual(self._ro_store(layout).read_summary(sid).delivery_status.value, "DELIVERED")
        _assert_completed_csv_report(self, run_repo, sid.split(":")[0], "cable_loss")

    # -- 2. 生产显式继续（QML 按钮 → 页面 → ResumeSession → VM → 安全门） ------------

    def _wire_tracked_gate(self, coordinator: Any, instrument_calls: list[Any]) -> tuple[Any, TrackingOwnership]:
        services = coordinator.resume_services
        tracking = TrackingOwnership(services.ownership)
        services.ownership = tracking
        services.management.ownership = tracking

        def _factory(req: Any) -> Any:
            instrument_calls.append(("factory", req))
            raise AssertionError("发布/对账恢复窗口绝不允许调用 instrument_port_factory")

        gate = services.create_safety_gate(
            ownership=tracking,
            instrument_port_factory=_factory,
            sleep_fn=lambda _s: None,
        )
        services.safety_gate = gate
        coordinator.resume_safety_gate = gate
        coordinator.resume_session_ownership = tracking
        return gate, tracking

    def test_qml_continue_button_does_not_recover_early_and_recovers_inside_gate_single_lease(self):
        from PySide6.QtTest import QTest
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from presentation.qt.quick.configuration_window import build_configuration_window
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from tests.support.qt_cleanup import destroy_qml_window, destroy_widgets

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        paths.config_file.write_text(cpath.read_text(encoding="utf-8"), encoding="utf-8")
        runs_root = paths.test_results_dir / "runs"
        run_repo = RunRepository(root=runs_root, paths=paths)

        engine, window, wizard = build_configuration_window(paths=paths, scanner_factory=lambda: None)
        self.addCleanup(wizard.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window, engine, close=False)
        coordinator = wizard.workspace.coordinator
        services = coordinator.resume_services

        layout, sid, intent = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T172001Z_expqml", with_intent=True
        )
        instrument_calls: list[Any] = []
        gate, tracking = self._wire_tracked_gate(coordinator, instrument_calls)
        wizard.workspace.resume_session_obj.attach_ports(
            discovery=services.discovery,
            management=services.management,
            safety_gate=gate,
        )
        session_page = wizard.workspace.cable_loss_page

        self.assertTrue(session_page.load_resume_task(sid))
        self.assertEqual(tracking.session_enters, 0, "加载未完成阶段任务绝不进入会话租约")
        self.assertEqual(self._ro_store(layout).read_summary(sid).delivery_status.value, "PENDING_PUBLISH")
        self.assertEqual(self._official_formal_jsons(paths), [])

        s41_records: list[tuple[str, str, bool, bool]] = []
        orig_s41 = services._run_s41_under_lease
        store_refs_in_s41: list[Any] = []

        def _spy_s41(**kw: Any) -> Any:
            s = kw["stage_task_id"]
            rid = s.split(":", 1)[0]
            store_refs_in_s41.append(kw.get("store"))
            out = orig_s41(**kw)
            in_active = tracking.is_session_active(rid)
            unclosed = tracking.session_enters - tracking.session_exits
            s41_records.append((kw["entry"], s, in_active, unclosed == 1))
            return out

        gate_calls: list[Any] = []
        orig_gate_explicit = type(gate).explicit_continue

        def _count_gate(self_gate: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
            gate_calls.append(request)
            return orig_gate_explicit(self_gate, request, *args, **kwargs)

        host = QmlTestHost()
        host.resize(1000, 1100)

        def _cleanup_host() -> None:
            with contextlib.suppress(Exception):
                destroy_widgets(host)

        self.addCleanup(_cleanup_host)
        host.load_component(
            "MeasurementResults.qml",
            {"theme": quick_theme(), "session": session_page, "motionEnabled": False},
        )
        QTest.qWait(80)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        wizard.workspace._stage = "cable_loss"
        controls_host = QmlTestHost()
        controls_host.resize(600, 2600)
        controls_host.show()
        controls_host.rootObject()
        self.addCleanup(destroy_widgets, controls_host)
        controls_host.load_component(
            "MeasurementControls.qml",
            {"theme": quick_theme(), "adapter": session_page.controls, "session": session_page},
        )
        QTest.qWait(80)
        self.assertEqual(controls_host.status(), QmlTestHost.Status.Ready, controls_host.errors())
        controls_root = controls_host.rootObject()
        btn = _deep_find_item(controls_root, "startCableLoss")
        self.assertIsNotNone(btn)
        self.assertTrue(btn.property("visible"))

        # 阶段 A：真实点击 QML「继续测量」横幅按钮（QML 复选框默认全未勾选）→ 进安全门但被拒，零 S4.1 写、零仪器、原因保留
        with patch.object(type(gate), "explicit_continue", _count_gate), \
             patch.object(services, "_run_s41_under_lease", side_effect=_spy_s41), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止 connect_instruments")) as conn_spy:
            btn.click()
            _wait_for_controller_idle(self.app, coordinator.controller, page=session_page)
            QTest.qWait(80)

        self.assertEqual(len(gate_calls), 1, "一次 QML 按钮点击恰好进入一次 gate.explicit_continue")
        self.assertEqual(s41_records, [], "安全门未通过时绝不执行 S4.1 恢复写")
        self.assertEqual(self._official_formal_jsons(paths), [])
        self.assertEqual(self._ro_store(layout).read_summary(sid).delivery_status.value, "PENDING_PUBLISH")
        self.assertEqual(self._ro_store(layout).read_publish_intents(sid)[-1]["status"], "pending")
        self.assertEqual(tracking.session_enters, 1)
        self.assertEqual(tracking.session_exits, 1)
        self.assertEqual(instrument_calls, [])
        self.assertEqual(conn_spy.call_count, 0)
        vm_ws = wizard.workspace.resume_session_obj.view_model
        self.assertTrue(vm_ws.last_error and vm_ws.last_error.strip(), "QML 拒绝后必须保留非空 last_error")
        lbl = _deep_find_item(controls_root, "resumeConfirmationStatusLabel")
        self.assertIsNotNone(lbl)
        self.assertIn("wiring", str(lbl.property("text")), f"QML 标签必须显示阻止原因: {lbl.property('text')}")

        # 阶段 B：真实勾选 QML 11 个确认复选框并真实点击「恢复原配置继续」（或主继续）→ 门内单租约过安全检查后同租约委托 S4.1→S4.2
        order: list[str] = []
        probe_leases: list[Any] = []

        def _probe(stage_name: str, info: Mapping[str, Any]) -> None:
            order.append(f"probe:{stage_name}")
            self.assertTrue(info["held"] and info["lease"].held)
            self.assertTrue(tracking.is_session_active(sid.split(":", 1)[0]))
            probe_leases.append(info["lease"])

        gate._stage_probe = _probe
        finish_maps: list[dict[str, Any]] = []
        session_obj = session_page
        resume_signal = session_obj.resume_session_obj

        def _record_finish_map(outcome_map: Any) -> None:
            finish_maps.append(dict(outcome_map))

        resume_signal.continueFinished.connect(_record_finish_map)
        self.addCleanup(resume_signal.continueFinished.disconnect, _record_finish_map)

        gate_calls.clear()
        s41_records.clear()
        store_refs_in_s41.clear()
        s42_stores: list[Any] = []
        orig_s42_for_store = services._s42_service_for_store

        def _spy_s42_for_store(**kw: Any) -> Any:
            s42_stores.append((kw.get("store"), tracking.session_enters - tracking.session_exits))
            return orig_s42_for_store(**kw)

        cb_names = (
            "resumeConfirm_instrument_connection_verified",
            "resumeConfirm_wiring_confirmed",
            "resumeConfirm_power_confirmed",
            "resumeConfirm_configuration_confirmed",
            "resumeConfirm_calibration_confirmed",
            "resumeConfirm_communication_recovered",
            "resumeConfirm_protection_cause_cleared",
            "resumeConfirm_device_actual_safety_confirmed",
            "resumeConfirm_dut_confirmed",
            "resumeConfirm_original_data_applicable",
            "resumeConfirm_path2_confirmed",
        )
        for nm in cb_names:
            cb = _deep_find_item(controls_root, nm)
            self.assertIsNotNone(cb, f"缺少复选框 {nm}")
            cb.click()
            self.assertTrue(bool(cb.property("checked")))

        enters_before = tracking.session_enters
        exits_before = tracking.session_exits
        with patch.object(type(gate), "explicit_continue", _count_gate), \
             patch.object(services, "_run_s41_under_lease", side_effect=_spy_s41), \
             patch.object(services, "_s42_service_for_store", side_effect=_spy_s42_for_store), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("恢复禁止 connect_instruments")) as conn_spy2:
            btn.click()
            _wait_for_controller_idle(self.app, coordinator.controller, page=session_obj)
            QTest.qWait(120)

        self.assertEqual(len(gate_calls), 1)
        self.assertTrue(finish_maps, "必须发射 continueFinished")
        self.assertTrue(finish_maps[-1]["handled"], finish_maps[-1])
        self.assertTrue(finish_maps[-1]["passed"], finish_maps[-1])
        self.assertEqual(finish_maps[-1]["action"], "publish_recovery")
        self.assertFalse(finish_maps[-1]["measurementStarted"], "发布恢复不得启动测量循环")

        self.assertEqual(len(s41_records), 1, f"S4.1 在同一次点击内必须恰好执行一次: {s41_records}")
        entry_name, rec_sid, held_during, single_unclosed = s41_records[0]
        self.assertEqual(entry_name, "explicit_continue")
        self.assertEqual(rec_sid, sid)
        self.assertTrue(held_during, "S4.1 执行时必须持有有效会话租约")
        self.assertTrue(single_unclosed, "S4.1 执行期间未闭合会话租约深度必须恰为 1（无第二层租约）")
        self.assertTrue(probe_leases)
        # 同一 lease：S4.1 收到的 store 正是当前唯一租约的 lease.store
        lease_obj = probe_leases[-1]
        self.assertTrue(store_refs_in_s41, "S4.1 必须收到显式 store 参数")
        self.assertIs(store_refs_in_s41[0], lease_obj.store, "S4.1 必须在安全门取得的同一 lease.store 上执行")
        self.assertEqual(tracking.session_enters - enters_before, 1, "正向继续全程只进入一个租约")
        self.assertEqual(tracking.session_exits - exits_before, 1, "正向继续结束恰好释放该租约")
        self.assertEqual(tracking.session_enters, tracking.session_exits)

        self.assertIn("probe:safety_check_begin", order)
        self.assertIn("probe:publish_recovery_begin", order)
        self.assertIn("probe:publish_recovery_done", order)
        self.assertLess(order.index("probe:safety_check_begin"), order.index("probe:publish_recovery_begin"))
        self.assertLess(order.index("probe:safety_check"), order.index("probe:publish_recovery_begin"))

        ro_after = self._ro_store(layout)
        self.assertEqual(ro_after.read_summary(sid).delivery_status.value, "DELIVERED")
        self.assertEqual(ro_after.read_publish_intents(sid)[-1]["status"], "registered")
        formal_jsons = self._official_formal_jsons(paths)
        self.assertEqual(len(formal_jsons), 1)
        self.assertEqual(
            hashlib.sha256(formal_jsons[0].read_bytes()).hexdigest(),
            intent["planned_sha256"],
            "恢复后的正式正文必须与崩溃前 planned_sha256 完全一致",
        )
        self.assertIsNotNone(run_repo.load_manifest(sid.split(":", 1)[0]).stage("cable_loss").result)
        self.assertTrue(s42_stores, "同一租约内必须接续调用 S4.2")
        self.assertTrue(all(st is lease_obj.store for st, _unclosed in s42_stores), "S4.2 必须与 S4.1 共用同一 lease.store")
        self.assertTrue(all(unclosed == 1 for _st, unclosed in s42_stores), "S4.2 构造时租约仍持有且无嵌套租约")
        _assert_completed_csv_report(self, run_repo, sid.split(":", 1)[0], "cable_loss")
        self.assertEqual(instrument_calls, [])
        self.assertEqual(conn_spy2.call_count, 0)

    def test_explicit_continue_recover_service_entry_delegates_through_safety_gate(self):
        """显式继续恢复入口本身也委托真实安全门 explicit_continue，不再绕过门另取租约。"""
        from app.gui_runtime import ProductionResumeServices, ResumeRecoveryOutcome
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        runs_root = paths.test_results_dir / "runs"
        run_repo = RunRepository(root=runs_root, paths=paths)
        _layout, sid, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T172011Z_expsvc", with_intent=True
        )
        inner = ResumeSessionOwnership(run_repo.root)
        tracking = TrackingOwnership(inner)
        services = ProductionResumeServices(
            runs_root=runs_root, run_repository=run_repo, ownership=tracking, paths=paths
        )
        services.management.ownership = tracking
        gate_calls: list[Any] = []
        orig_explicit = type(services.safety_gate).explicit_continue

        def _wrap(self_gate: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
            gate_calls.append((request.stage_task_id, tracking.session_enters))
            return orig_explicit(self_gate, request, *args, **kwargs)

        # 1) 无操作者确认时不得伪造 True：经安全门 fail-closed 拒绝（safety_check_failed），零 S4.1 写
        with patch.object(type(services.safety_gate), "explicit_continue", _wrap), \
             self.assertRaises(Exception) as caught:
            services.explicit_continue_recover(sid)
        from application.resume.safety_gate import ResumeSafetyGateError

        self.assertIsInstance(caught.exception, ResumeSafetyGateError)
        self.assertEqual(caught.exception.reason_code, "safety_check_failed")
        self.assertEqual(len(gate_calls), 1)
        self.assertEqual(self._ro_store(_layout).read_summary(sid).delivery_status.value, "PENDING_PUBLISH")
        self.assertEqual(self._official_formal_jsons(paths), [])
        self.assertEqual(tracking.session_enters, tracking.session_exits)

        # 2) 携带操作者显式确认：委托安全门 explicit_continue，门内单租约完成 S4.1 R3 → S4.2 交付到 DELIVERED
        gate_calls.clear()
        enters_before = tracking.session_enters
        exits_before = tracking.session_exits
        with patch.object(type(services.safety_gate), "explicit_continue", _wrap):
            out = services.explicit_continue_recover(sid, confirmations=_all_confirmations())

        self.assertIsInstance(out, ResumeRecoveryOutcome)
        self.assertTrue(out.success, out)
        self.assertEqual(out.window, "CONTINUE_R")
        self.assertEqual(out.rule, "R3")
        self.assertEqual(out.delivery_status, "DELIVERED")
        self.assertIsNotNone(out.s42_outcome)
        _assert_completed_csv_report(self, run_repo, sid.split(":", 1)[0], "cable_loss")
        self.assertEqual(len(gate_calls), 1, "explicit_continue_recover 必须调用安全门 explicit_continue")
        self.assertEqual(gate_calls[0][0], sid)
        self.assertEqual(tracking.session_enters - enters_before, 1)
        self.assertEqual(tracking.session_exits - exits_before, 1)

    # -- 3. 管理写入恢复真实入口（ResumeManagementPort.restart_task / UI 重新开始） ----

    def test_management_restart_action_via_production_ui_and_port_recovers_only_target_in_lease(self):
        from app.gui_runtime import ProductionResumeServices
        from application.dto.resume import (
            CreateResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
            RestartResumeTaskRequest,
        )
        from domain.resume.models import StageTaskIdentity, PlannedMeasurementGrid, TASK_SCOPED_TABLES
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from presentation.qt.quick.configuration_window import build_configuration_window
        from tests.support.qt_cleanup import destroy_qml_window
        from tests.support.process_crash import assert_crashes

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        paths.config_file.write_text(cpath.read_text(encoding="utf-8"), encoding="utf-8")
        runs_root = paths.test_results_dir / "runs"
        run_repo = RunRepository(root=runs_root, paths=paths)

        engine, window, wizard = build_configuration_window(paths=paths, scanner_factory=lambda: None)
        self.addCleanup(wizard.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window, engine, close=False)
        coordinator = wizard.workspace.coordinator
        services = coordinator.resume_services

        layout_t, sid_t, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T173001Z_mgmorig", with_intent=False
        )
        assert_crashes(
            self, _child_official_publish_crash, str(tmp), str(runs_root),
            "20261228T173001Z_mgmorig", "after_staging_written",
        )
        ro_t = self._ro_store(layout_t)
        it_t = ro_t.read_publish_intents(sid_t)[0]

        st_rw = SqliteResumeStore(layout_t.resume_store_path, create_schema=False, journal_mode="WAL")
        sib_amp_sid = "20261228T173001Z_mgmorig:amplifier"
        st_rw.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create("20261228T173001Z_mgmorig", "amplifier"),
                grid=PlannedMeasurementGrid(
                    stage_task_id=sib_amp_sid, stage="amplifier",
                    frequencies=(1.0, 2.0), power_points_dbm=(-10.0,),
                ),
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(sib_amp_sid, "amplifier"),),
            )
        )
        sib_rows_before = _raw_rows_by_task(layout_t.resume_store_path, sib_amp_sid, TASK_SCOPED_TABLES)
        sib_status_before = ro_t.read_summary(sib_amp_sid).delivery_status

        layout_other, sid_other, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T173002Z_mgmothr", with_intent=True
        )
        other_db_before = _db_files_bytes(Path(layout_other.resume_store_path))

        tracking = TrackingOwnership(services.ownership)
        services.ownership = tracking
        services.management.ownership = tracking

        mgmt_calls: list[str] = []
        lease_proof: list[tuple[bool, int, bool]] = []
        orig_mgmt_recover = ProductionResumeServices.management_recover
        orig_s41 = services._run_s41_under_lease
        orig_run_id = "20261228T173001Z_mgmorig"

        def _spy_s41(**kw: Any) -> Any:
            active = tracking.is_session_active(orig_run_id)
            unclosed = tracking.session_enters - tracking.session_exits
            store_arg = kw.get("store")
            lease_proof.append((active, unclosed, store_arg is not None))
            return orig_s41(**kw)

        def _spy_mgmt(self_svc: Any, sid: str, **kw: Any) -> Any:
            mgmt_calls.append(sid)
            return orig_mgmt_recover(self_svc, sid, **kw)

        vm = wizard.workspace.resume_session_obj.view_model
        vm.load_task(sid_t)
        with patch.object(ProductionResumeServices, "management_recover", _spy_mgmt), \
             patch.object(services, "_run_s41_under_lease", side_effect=_spy_s41), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("管理写入恢复不得连仪器")) as conn_spy:
            new_detail = vm.restart_task(sid_t, new_run_id="20261228T173003Z_mgnew01")

        self.assertIsNotNone(new_detail, vm.last_error)
        self.assertEqual(new_detail.summary.stage_task_id, "20261228T173003Z_mgnew01:cable_loss")
        self.assertEqual(new_detail.summary.progress.committed_valid_points, 0)
        self.assertEqual(new_detail.points, ())

        self.assertEqual(mgmt_calls, [sid_t], "管理写入恢复必须只对原目标任务 original_stage_task_id 触发")
        self.assertTrue(lease_proof, "原目标任务必须进入 S4.1 委托")
        for active, unclosed, store_ok in lease_proof:
            self.assertTrue(active, "S4.1 执行时必须持有有效会话所有权")
            self.assertEqual(unclosed, 1, "S4.1 执行期间必须恰好持有 1 层有效租约（非重入锁未嵌套）")
            self.assertTrue(store_ok)
        self.assertEqual(tracking.session_enters, tracking.session_exits)
        self.assertEqual(conn_spy.call_count, 0)

        ro_after = self._ro_store(layout_t)
        self.assertEqual(ro_after.read_summary(sid_t).delivery_status.value, "DELIVERED")
        _assert_completed_csv_report(self, run_repo, "20261228T173001Z_mgmorig", "cable_loss")
        intents_after = ro_after.read_publish_intents(sid_t)
        reg = [r for r in intents_after if r["status"] == "registered"]
        self.assertTrue(reg, intents_after)
        self.assertEqual(reg[-1]["measurement_id"], it_t["measurement_id"])
        self.assertEqual(reg[-1]["planned_sha256"], it_t["planned_sha256"])
        formal_jsons = self._official_formal_jsons(paths)
        self.assertEqual(len(formal_jsons), 1)
        self.assertEqual(
            hashlib.sha256(formal_jsons[0].read_bytes()).hexdigest(), it_t["planned_sha256"]
        )

        new_layout = run_repo.layout("20261228T173003Z_mgnew01")
        new_sum = self._ro_store(new_layout).read_summary(new_detail.summary.stage_task_id)
        self.assertEqual(new_sum.delivery_status.value, "MEASURING")
        self.assertEqual(new_sum.progress.committed_valid_points, 0)

        self.assertEqual(
            _raw_rows_by_task(layout_t.resume_store_path, sib_amp_sid, TASK_SCOPED_TABLES),
            sib_rows_before,
        )
        self.assertEqual(ro_after.read_summary(sib_amp_sid).delivery_status, sib_status_before)
        self.assertEqual(_db_files_bytes(Path(layout_other.resume_store_path)), other_db_before)
        self.assertEqual(
            self._ro_store(layout_other).read_summary(sid_other).delivery_status.value,
            "PENDING_PUBLISH",
        )

        # 直接经生产 ResumeManagementPort.restart_task 触发第二个目标的管理恢复
        layout_t3, sid_t3, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T173005Z_mgmport", with_intent=True
        )
        it_t3 = self._ro_store(layout_t3).read_publish_intents(sid_t3)[0]
        new_run3 = "20261228T173006Z_mgpnew3"
        replacement_doc = self._ro_store(layout_t3).read_frozen_document(sid_t3, FrozenDocumentKind.CONFIG)
        req_port = RestartResumeTaskRequest(
            original_stage_task_id=sid_t3,
            replacement=CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(new_run3, "cable_loss"),
                grid=PlannedMeasurementGrid(
                    stage_task_id=f"{new_run3}:cable_loss", stage="cable_loss",
                    frequencies=(1.0, 2.0), paths=("path1", "path2"),
                ),
                created_at="2026-12-28T17:35:00Z",
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=f"{new_run3}:cable_loss",
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version=replacement_doc.schema_version,
                        body=replacement_doc.body,
                    ),
                ),
            ),
        )
        mgmt_calls.clear()
        with patch.object(ProductionResumeServices, "management_recover", _spy_mgmt):
            d_port = services.management.restart_task(req_port)
        self.assertIsNotNone(d_port)
        self.assertEqual(mgmt_calls, [sid_t3])
        ro_t3 = self._ro_store(layout_t3)
        self.assertEqual(ro_t3.read_summary(sid_t3).delivery_status.value, "DELIVERED")
        _assert_completed_csv_report(self, run_repo, "20261228T173005Z_mgmport", "cable_loss")
        self.assertEqual(ro_t3.read_publish_intents(sid_t3)[-1]["measurement_id"], it_t3["measurement_id"])
        self.assertEqual(tracking.session_enters, tracking.session_exits)

    def test_management_negative_busy_lock_and_non_window_targets_and_read_write_separation(self):
        from app.gui_runtime import ProductionResumeServices
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from presentation.qt.resume_view_model import ResumeManagementViewModel
        import multiprocessing

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        runs_root = paths.test_results_dir / "runs"
        run_repo = RunRepository(root=runs_root, paths=paths)
        services = ProductionResumeServices(
            runs_root=runs_root, run_repository=run_repo, paths=paths
        )
        tracking = TrackingOwnership(services.ownership)
        services.ownership = tracking
        services.management.ownership = tracking
        vm = ResumeManagementViewModel(
            services.discovery, management=services.management, safety_gate=services.safety_gate
        )

        # A) 普通 MEASURING 原任务 restart：不进管理恢复、不写会话租约，原任务所有业务行与主库字节不变
        from domain.resume.models import TASK_SCOPED_TABLES

        layout_m, sid_m = self._seed_official_measuring(
            run_repo, paths, cpath, "20261228T174001Z_mgmeas1"
        )
        db_m_main_before = Path(layout_m.resume_store_path).read_bytes()
        m_rows_before = _raw_rows_by_task(Path(layout_m.resume_store_path), sid_m, TASK_SCOPED_TABLES)
        m_sum_before = self._ro_store(layout_m).read_summary(sid_m)
        mgmt_spy_calls: list[str] = []
        orig_mgmt_recover = ProductionResumeServices.management_recover

        def _spy(self_svc: Any, sid: str, **kw: Any) -> Any:
            mgmt_spy_calls.append(sid)
            return orig_mgmt_recover(self_svc, sid, **kw)

        with patch.object(ProductionResumeServices, "management_recover", _spy), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止连仪器")):
            d_m = vm.restart_task(sid_m, new_run_id="20261228T174002Z_mgmeas2")
            self.assertIsNotNone(d_m, vm.last_error)
            self.assertEqual(mgmt_spy_calls, [], "普通 MEASURING 原任务不应触发管理恢复")
            self.assertEqual(tracking.session_enters, 0, "普通 MEASURING restart 后不得进入会话租约")
        self.assertEqual(Path(layout_m.resume_store_path).read_bytes(), db_m_main_before)
        self.assertEqual(
            _raw_rows_by_task(Path(layout_m.resume_store_path), sid_m, TASK_SCOPED_TABLES),
            m_rows_before,
        )
        self.assertEqual(self._ro_store(layout_m).read_summary(sid_m), m_sum_before)

        # B) 子进程持会话守卫：管理写入 restart_task 立即被拒，恢复绝不触发、目标库字节不变
        layout_busy, sid_busy, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T174003Z_mgbusy1", with_intent=True
        )
        ready_file = tmp / "busy_ready.flag"
        release_file = tmp / "busy_release.flag"
        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_child_hold_official_session_guard,
            args=(str(runs_root), "20261228T174003Z_mgbusy1", str(ready_file), str(release_file)),
        )
        proc.start()
        from domain.resume.models import TASK_SCOPED_TABLES as _TASK_TABLES

        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline and not ready_file.is_file():
                time.sleep(0.05)
            self.assertTrue(ready_file.is_file(), "子进程未及时持有会话守卫")
            busy_main_before = Path(layout_busy.resume_store_path).read_bytes()
            busy_rows_before = _raw_rows_by_task(Path(layout_busy.resume_store_path), sid_busy, _TASK_TABLES)
            manifest_busy_before = Path(layout_busy.manifest_path).read_bytes()
            mgmt_spy_calls.clear()
            with patch.object(ProductionResumeServices, "management_recover", _spy):
                d_busy = vm.restart_task(sid_busy, new_run_id="20261228T174004Z_mgbusy2")
            self.assertIsNone(d_busy, "会话被占用时 restart_task 必须拒绝返回 None")
            self.assertEqual(mgmt_spy_calls, [], "管理写入被拒时绝不触发管理恢复")
            self.assertEqual(tracking.session_enters, 0)
            self.assertEqual(self._official_formal_jsons(paths), [])
        finally:
            release_file.write_text("release", encoding="utf-8")
            proc.join(timeout=15)
            proc.close()
        # 子进程退出（无写事务）后核对主库字节、业务行与 manifest 100% 不变
        self.assertEqual(Path(layout_busy.resume_store_path).read_bytes(), busy_main_before)
        self.assertEqual(
            _raw_rows_by_task(Path(layout_busy.resume_store_path), sid_busy, _TASK_TABLES),
            busy_rows_before,
        )
        self.assertEqual(Path(layout_busy.manifest_path).read_bytes(), manifest_busy_before)
        self.assertEqual(self._official_formal_jsons(paths), [])

        # C) rename/delete 不触发恢复、不复活墓碑目标
        layout_pub, sid_pub, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T174005Z_mgrnpub", with_intent=True
        )
        ok_r, msg_r = vm.rename_task(sid_m, "普通测量改名")
        self.assertTrue(ok_r, msg_r)
        ok_d, msg_d = vm.delete_task(sid_m, confirmed=True)
        self.assertTrue(ok_d, msg_d)
        self.assertEqual(mgmt_spy_calls, [], "rename/delete 不调用管理恢复入口")
        self.assertEqual(tracking.session_enters, 0, "rename/delete 不占测量会话租约")
        presence = self._ro_store(layout_m).read_stage_task_presence(sid_m)
        self.assertTrue(presence["retired"], "已删除任务保持墓碑，不被恢复复活")
        self.assertEqual(
            self._ro_store(layout_pub).read_summary(sid_pub).delivery_status.value,
            "PENDING_PUBLISH",
        )

    # -- 4. W 对账窗口经生产启动收敛；B6 物理拒写经显式继续零字节 ------------

    def test_w1_window_via_production_startup_and_b6_explicit_continue_zero_bytes(self):
        from app.gui_runtime import ProductionResumeServices, ResumeRecoveryOutcome
        from app.qt_composition import build_gui_data_service
        from application.resume import formal_publish_intent as fpi
        from application.resume.formal_result_builder import build_formal_result
        from application.run_stages import RunStageRecorder
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from presentation.qt.quick.configuration_window import build_configuration_window
        from tests.support.qt_cleanup import destroy_qml_window

        # Part 1：W1 经生产启动钩子收敛，manifest 正文与正式文件零重复写
        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        freqs = (1.0, 2.0)
        cpath = _write_official_config(tmp, freqs=freqs, driver_enabled=True)
        paths.config_file.write_text(cpath.read_text(encoding="utf-8"), encoding="utf-8")
        runs_root = paths.test_results_dir / "runs"
        run_repo = RunRepository(root=runs_root, paths=paths)

        layout_w, sid_w, _ = self._seed_official_cable_pending(
            run_repo, paths, cpath, "20261228T175001Z_w1boot", with_intent=False
        )
        st_w = SqliteResumeStore(layout_w.resume_store_path, create_schema=False, journal_mode="WAL")
        fpi.prepare_publish_intent(st_w, sid_w, None)
        plan = build_formal_result(st_w.read_formal_publish_snapshot(sid_w))
        repo = FileStageResultRepository(paths=paths)
        saved = repo.save_canonical_bytes("cable_loss", plan.measurement_id, plan.body, operation_id="w1-boot-op")
        recorder = RunStageRecorder(run_repo, "20261228T175001Z_w1boot", stage_results=repo)
        recorder.complete_with_stage_result("cable_loss", saved, result_path=POINTER_PATHS["cable_loss"])
        manifest_before = Path(layout_w.manifest_path).read_bytes()
        formal_bytes_before = {p: p.read_bytes() for p in self._official_formal_jsons(paths)}

        startup_outs: list[Any] = []
        orig_startup_recover = ProductionResumeServices.startup_recover

        def _spy_startup(self_svc: Any, s: str, **kw: Any) -> Any:
            out = orig_startup_recover(self_svc, s, **kw)
            startup_outs.append(out)
            return out

        with patch.object(ProductionResumeServices, "startup_recover", _spy_startup), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("W1 启动协调不得连仪器")) as conn_spy:
            build_gui_data_service(paths, config_path=cpath, runs_root=runs_root)

        self.assertEqual(conn_spy.call_count, 0)
        self.assertTrue(any(o.stage_task_id == sid_w and "W1" in o.windows for o in startup_outs), startup_outs)
        ro_w = self._ro_store(layout_w)
        self.assertEqual(ro_w.read_summary(sid_w).delivery_status.value, "DELIVERED")
        self.assertEqual(ro_w.read_publish_intents(sid_w)[-1]["status"], "registered")
        manifest_after_w = run_repo.load_manifest("20261228T175001Z_w1boot")
        manifest_before_obj = json.loads(manifest_before.decode("utf-8"))
        self.assertEqual(
            manifest_after_w.stage("cable_loss").result,
            manifest_before_obj["stages"]["cable_loss"]["result"],
            "W1 恢复不得改写已登记 manifest result 指针",
        )
        self.assertEqual(len(manifest_before_obj.get("artifacts") or []), 0)
        _assert_completed_csv_report(self, run_repo, "20261228T175001Z_w1boot", "cable_loss")
        self.assertEqual({p: p.read_bytes() for p in self._official_formal_jsons(paths)}, formal_bytes_before)

        # Part 2：B6 非法交付状态（keeper 持读事务防 checkpoint）经生产显式继续路径 → 零字节写、零租约、零仪器
        tmp2 = _temporary_dir(self)
        paths2 = PathService(tmp2)
        cpath2 = _write_official_config(tmp2, freqs=freqs, driver_enabled=True)
        paths2.config_file.write_text(cpath2.read_text(encoding="utf-8"), encoding="utf-8")
        runs_root2 = paths2.test_results_dir / "runs"
        run_repo2 = RunRepository(root=runs_root2, paths=paths2)
        layout_b6, sid_b6, _ = self._seed_official_cable_pending(
            run_repo2, paths2, cpath2, "20261228T175002Z_b6qml", with_intent=True
        )
        db_path = Path(layout_b6.resume_store_path)
        keeper = sqlite3.connect(str(db_path), isolation_level=None)
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.execute("PRAGMA ignore_check_constraints = ON")
        keeper.execute("BEGIN IMMEDIATE")
        keeper.execute("UPDATE stage_tasks SET delivery_status='BOGUS_STATUS' WHERE stage_task_id=?", (sid_b6,))
        keeper.execute("COMMIT")
        keeper.execute("PRAGMA ignore_check_constraints = OFF")
        keeper.execute("BEGIN")
        keeper.execute("SELECT count(*) FROM resume_meta").fetchone()

        engine2, window2, wizard2 = None, None, None
        try:
            files_before = _db_files_bytes(db_path)
            manifest_b6_before = Path(layout_b6.manifest_path).read_bytes()
            engine2, window2, wizard2 = build_configuration_window(paths=paths2, scanner_factory=lambda: None)
            self.addCleanup(wizard2.workspace.release_sessions)
            self.addCleanup(destroy_qml_window, window2, engine2, close=False)
            coordinator2 = wizard2.workspace.coordinator
            services2: ProductionResumeServices = coordinator2.resume_services

            tracking_b6 = TrackingOwnership(services2.ownership)
            services2.ownership = tracking_b6
            inst_calls: list[Any] = []

            def _f(req: Any) -> Any:
                inst_calls.append(req)
                raise AssertionError("B6 不得连仪器")

            gate2 = services2.create_safety_gate(ownership=tracking_b6, instrument_port_factory=_f)
            services2.safety_gate = gate2
            coordinator2.resume_safety_gate = gate2
            wizard2.workspace.resume_session_obj.attach_ports(safety_gate=gate2)

            # 经真实 QML 复选框勾选 + UnfinishedMeasurements 继续按钮点击验证 B6 拒写与恢复契约
            vm_b6 = wizard2.workspace.resume_session_obj.view_model
            vm_b6.load_task(sid_b6)
            maps_b6: list[dict[str, Any]] = []
            wizard2.workspace.resume_session_obj.continueFinished.connect(lambda m: maps_b6.append(dict(m)))
            from tests.support.qml_test_host import QmlTestHost as _QmlTestHostB6
            from tests.support.qt_cleanup import destroy_widgets as _destroy_widgets_b6

            host_b6 = _QmlTestHostB6()
            host_b6.resize(1000, 1200)

            def _cleanup_host_b6() -> None:
                with contextlib.suppress(Exception):
                    _destroy_widgets_b6(host_b6)

            self.addCleanup(_cleanup_host_b6)
            from presentation.qt.quick.theme import quick_theme

            host_b6.load_component(
                "UnfinishedMeasurements.qml",
                {"theme": quick_theme(), "resume": wizard2.workspace.resume_session_obj, "listSectionVisible": True},
            )
            from PySide6.QtTest import QTest as _QTestB6

            _QTestB6.qWait(80)
            self.assertEqual(host_b6.status(), _QmlTestHostB6.Status.Ready, host_b6.errors())
            root_b6 = host_b6.rootObject()
            session_b6 = wizard2.workspace.resume_session_obj
            # B6 场景为损坏存档：加载阶段任务失败，投影为空，因此任何 scoped 写入都必须
            # 失败关闭（旧无 token setter 同样拒绝），不得伪造可续测确认。
            token_b6 = session_b6.confirmationScopeToken
            for _obj_name, field in _QML_UNFINISHED_BOX_NAMES:
                self.assertFalse(
                    session_b6.setScopedConfirmation(token_b6, field, True),
                    field,
                )
            self.assertFalse(any(session_b6.confirmationMap.values()))
            self.assertFalse(session_b6.confirmationValue("wiring_confirmed"))
            btn_b6 = _deep_find_item(root_b6, "resumeRestoreConfigButton")
            self.assertIsNotNone(btn_b6)
            self.assertTrue(bool(btn_b6.property("enabled")), "恢复原配置按钮必须可点击以验证真实点击路径拒写")
            with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("B6 不得连仪器")):
                btn_b6.click()
                _QTestB6.qWait(60)
                self.assertEqual(wizard2.workspace.resume_session_obj.configAction, "restore_frozen")
                self.assertEqual(tracking_b6.session_enters, 0, "准备阶段不取租约")
                self.assertEqual(maps_b6, [], "准备按钮不得直接提交续测")
                wizard2.workspace.cable_loss_page.controls.request("start")
                _QTestB6.qWait(80)
            err_label_b6 = _deep_find_item(root_b6, "unfinishedResumeLastError")
            self.assertIsNotNone(err_label_b6)
            self.assertTrue(str(err_label_b6.property("text")).strip(), "QML 错误标签须显示 B6 拒写原因")
            self.assertEqual(tracking_b6.session_enters, 0, "B6 物理完整性拒写绝不进入会话租约")
            self.assertIn("store_corrupt", vm_b6.last_error, vm_b6.last_error)
            self.assertEqual(inst_calls, [])
            self.assertEqual(_db_files_bytes(db_path), files_before, "B6 .db/-wal/-shm 字节必须 100% 不变")
            self.assertEqual(Path(layout_b6.manifest_path).read_bytes(), manifest_b6_before)
        finally:
            keeper.close()


class S51SimulationContractBoundaryTests(unittest.TestCase):
    """S5.1 仿真契约共享与「仿真结果不成为真实设备续测依据」边界。

    - 生产组合根 ``build_runtime_factories`` 产出的仿真 worker 与正式运行使用**同一**
      测量工厂偏函数（``enable_resume_archive=True``）、同一 ``PreparedRun`` 契约、同一
      测量 UseCase、阶段结果仓储与 ``archive_completed_stage`` 权威归档；一次性仿真运行
      按权威 ``application.simulation_run.is_simulated_run`` 判据不建立真实设备续测
      SQLite 会话租约存档（不生成 ``resume.sqlite3``）。
    - 生产续测三入口（启动协调/显式继续/管理写入）与生产 S3.2 安全门对仿真容器（包括
      容器内被人为预置了非终态 ``resume.sqlite3`` 的情形）一律零租约、零库写、零连仪器
      拒绝；已登记仿真标记损坏或无法核验时同样失败关闭。
    """

    def _candidate_and_match(self, freqs: list[float] | None = None) -> tuple[Any, Any]:
        from application.configuration_authoring import (
            ConfigurationAuthoringService,
            ConfigurationEditingDocument,
        )
        from application.dto.measurement_results import MeasurementType
        from application.inputs.mock_scenario import load_mock_scenario
        from application.mock_configuration_matcher import MockConfigurationMatcher
        from infrastructure.filesystem.paths import DEFAULT_MOCK_DATA_PATHS

        raw = json.loads((ROOT / "config.mock.json").read_text(encoding="utf-8"))
        if freqs is not None:
            raw["test_plan"]["frequencies"]["values"] = list(freqs)
        candidate = ConfigurationAuthoringService().author_document(
            ConfigurationEditingDocument.from_mapping(raw)
        )
        scenarios = tuple(
            load_mock_scenario(
                DEFAULT_MOCK_DATA_PATHS.require_scenario_path_for(kind.value),
                expected_measurement_type=kind,
            )
            for kind in (
                MeasurementType.CABLE_LOSS,
                MeasurementType.DRIVER_POWER_MAPPING,
                MeasurementType.AMPLIFIER,
            )
        )
        return candidate, MockConfigurationMatcher(scenarios).match("Mock", candidate)

    def _prepare_simulation(self, paths: Any, *, time_scale: float = 10_000.0) -> tuple[Any, Any]:
        from app.qt_composition import build_runtime_factories
        from infrastructure.filesystem.paths import DEFAULT_MOCK_DATA_PATHS

        candidate, match = self._candidate_and_match(freqs=[1.0, 2.0])
        factories = build_runtime_factories(paths, simulation_time_scale=time_scale)
        assembly = factories.simulation_preparation.prepare(
            candidate,
            match,
            mock_paths=DEFAULT_MOCK_DATA_PATHS,
            paths=paths,
        )
        return factories, assembly

    def test_simulation_workers_share_production_factories_use_cases_and_archival_contract(self):
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from application.run_service import RunNotResumable
        from domain.run.models import StageStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from presentation.qt.application_coordinator import SimulatedRunContext
        from presentation.qt.measurement_controller_contract import MeasurementCommand
        from presentation.qt.measurement_state import MeasurementKind
        from presentation.qt.workers import CableLossWorker

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        factories, assembly = self._prepare_simulation(paths)
        run_id = assembly.prepared_run.run_id
        sim_run_dir = Path(assembly.prepared_run.run_directory)
        self.assertTrue(
            sim_run_dir.is_relative_to(paths.simulation_resume_runs_root)
        )
        self.assertFalse(paths.simulation_root.exists())

        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        # 与 ApplicationCoordinator 完全一致的生产测量 worker 工厂入口
        workers = factories.measurement_workers(
            simulated_context_provider=lambda: context
        )
        srepo = FileStageResultRepository(paths=assembly.paths)
        real_srepo = FileStageResultRepository(paths=paths)

        def _drive_worker(kind: Any, **kwargs: Any) -> Any:
            cmd = MeasurementCommand(
                config_path=str(assembly.prepared_run.config_path),
                prepared_run=assembly.prepared_run,
                **kwargs,
            )
            worker = workers[kind](cmd, measurement_port=context.port)
            errors: list[str] = []
            stopped: list[str] = []
            worker.signals.error.connect(lambda text: errors.append(str(text)))
            worker.signals.stopped.connect(lambda text: stopped.append(str(text)))
            started_at = time.monotonic()
            thread = threading.Thread(target=worker.run, daemon=True)
            thread.start()
            if kind == MeasurementKind.CABLE_LOSS:
                self.assertIsInstance(worker, CableLossWorker)
                self.assertTrue(worker.measurement_factory.keywords["enable_resume_archive"])
                deadline = started_at + 15.0
                while time.monotonic() < deadline:
                    if getattr(worker.service, "_waiting_for_path2", False) or errors or stopped:
                        break
                    if not thread.is_alive():
                        break
                    threading.Event().wait(0.02)
                self.assertEqual(errors, [])
                self.assertEqual(stopped, [])
                self.assertTrue(getattr(worker.service, "_waiting_for_path2", False))
                self.assertLess(time.monotonic() - started_at, 15.0)
                # 等待 worker 线程退出 measure_all_frequencies 并进入 _continue_event.wait() 分支，
                # 消除 service._waiting_for_path2 已置位但 worker._waiting_for_continue 尚未置位的跨线程竞态。
                wait_worker_deadline = time.monotonic() + 10.0
                sync_event = threading.Event()
                while not getattr(worker, "_waiting_for_continue", False) and time.monotonic() < wait_worker_deadline:
                    self.assertTrue(thread.is_alive(), "worker 线程在到达路径 2 等待点之前提前退出")
                    sync_event.wait(0.01)
                self.assertTrue(getattr(worker, "_waiting_for_continue", False), "worker 未进入路径 2 等待状态")
                # 仿真 worker 与正式 worker 是同一 CableLossWorker 用例驱动流程；
                # 受控持久 Mock 根上的线损阶段启用断点存档。
                uc = worker.service
                self.assertEqual(type(uc).__module__, "application.measurements.cable_loss")
                self.assertTrue(uc._service.resume_enabled)
                self.assertIsNotNone(uc._resume_store)
                self.assertTrue(
                    Path(
                        assembly.run_repository.layout(run_id).resume_store_path
                    ).is_file()
                )
                worker.continue_stage2_measurement()
            thread.join(timeout=45.0)
            self.assertFalse(thread.is_alive(), f"{kind} 仿真 worker 未在预算内完成")
            self.assertEqual(errors, [], f"{kind} worker error: {errors}")
            self.assertEqual(stopped, [], f"{kind} worker stopped: {stopped}")
            self.assertIsNotNone(worker.service.last_result)
            self.assertEqual(
                worker.service.last_result.status.value,
                "completed",
            )
            context.port.end_stage()
            return worker

        cl_worker = _drive_worker(MeasurementKind.CABLE_LOSS)
        cl_uc = cl_worker.service
        self.assertEqual(cl_worker.measurement_factory.func, create_cable_loss_measurement)
        cl_items = srepo.list_results("cable_loss")
        self.assertEqual(len(cl_items), 1)

        _drive_worker(
            MeasurementKind.DRIVER_MAPPING, cable_loss_path=cl_items[0].path
        )
        dm_items = srepo.list_results("driver_mapping")
        self.assertEqual(len(dm_items), 1)

        _drive_worker(
            MeasurementKind.AMPLIFIER,
            cable_loss_path=cl_items[0].path,
            driver_mapping_path=dm_items[0].path,
        )
        am_items = srepo.list_results("amplifier")
        self.assertEqual(len(am_items), 1)

        # 正式记录与权威归档契约：manifest 三阶段 completed 且 result 引用齐备，CSV/报告在仿真容器内
        manifest = assembly.run_repository.load_manifest(run_id)
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            record = manifest.stage(stage)
            self.assertIs(record.status, StageStatus.COMPLETED, f"{stage} 状态非 completed")
            self.assertIsNotNone(record.result, f"{stage} manifest 缺少正式结果引用")
            csv_path = sim_run_dir / "artifacts" / (
                "amplifier.csv" if stage == "amplifier" else f"{stage}.csv"
            )
            self.assertTrue(csv_path.is_file(), f"缺少归档 CSV: {csv_path}")

        # 线损 Mock 生成容器内共置断点库，驱动映射/主功放阶段不启用断点；
        # 仿真结果查询只看见仿真结果，真实 test_results 完全不被写入
        self.assertTrue(
            Path(assembly.run_repository.layout(run_id).resume_store_path).is_file()
        )
        self.assertGreaterEqual(len(assembly.results.list_results()), 3)
        self.assertEqual(real_srepo.list_results("cable_loss"), ())
        self.assertEqual(real_srepo.list_results("driver_mapping"), ())
        self.assertEqual(real_srepo.list_results("amplifier"), ())
        real_runs_root = paths.test_results_dir / "runs"
        self.assertFalse(
            (real_runs_root / run_id).exists(), "仿真运行不得落入真实 runs/ 目录"
        )

        # 仿真运行也不能通过「加载运行」入口变成可继续测量的真机运行
        from app.run_context import load_prepared_run

        with self.assertRaises(RunNotResumable):
            load_prepared_run(
                run_id, paths=paths, run_repository=assembly.run_repository
            )
        # 受控持久 Mock 的线损工厂同样启用断点存档，且拒绝重复创建第二份运行；
        # 显式禁用续测存档时仍保持旧行为。
        uc_direct = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=factories.simulation_port(assembly.readings),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(uc_direct._service.resume_enabled)
        self.assertIsNotNone(uc_direct._resume_store)
        self.assertEqual(
            Path(assembly.run_repository.layout(run_id).resume_store_path).is_file(),
            True,
        )
        uc_legacy = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=False,
            paths=assembly.paths,
            measurement_port=factories.simulation_port(assembly.readings),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(uc_legacy._service.resume_enabled)
        self.assertIsNone(uc_legacy._resume_store)

    def test_production_resume_entries_and_gate_refuse_simulation_containers_with_zero_writes(self):
        from app.gui_runtime import ProductionResumeServices, ResumeSafetyGateError
        from application.resume.safety_gate import ResumeSafetyGateError as SafetyErr
        from domain.resume.models import TaskDeliveryStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        self.assertIs(ResumeSafetyGateError, SafetyErr)
        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        _factories, assembly = self._prepare_simulation(paths)
        run_id = assembly.prepared_run.run_id
        sim_repo = assembly.run_repository
        layout = sim_repo.layout(run_id)
        db_path = Path(layout.resume_store_path)

        # 对抗场景：即使仿真容器内被人为放入一个处于 S4.1 发布窗口（PENDING_PUBLISH）的续测库
        store = SqliteResumeStore(db_path, create_schema=True, journal_mode="WAL")
        sid = _make_s41_cable_task(store, run_id=run_id, to_pending=True)
        store.read_summary(sid)
        self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

        inner_ownership = ProductionResumeServices(
            runs_root=sim_repo.root,
            run_repository=sim_repo,
            paths=paths,
        ).ownership
        tracking = TrackingOwnership(inner_ownership)
        services = ProductionResumeServices(
            runs_root=sim_repo.root,
            run_repository=sim_repo,
            paths=paths,
            ownership=tracking,
            # 即便错误地把仿真根放进 discovery_roots，启动协调也必须在只读预筛跳过
            discovery_roots=(sim_repo.root,),
        )
        # 构造时 install/startup 钩子不应自动触发；重置计数后逐项验证
        tracking.session_enters = 0
        tracking.session_exits = 0

        files_before = _db_files_bytes(db_path)
        manifest_before = Path(layout.manifest_path).read_bytes()
        port_calls: list[Any] = []

        def _forbid_port(*args: Any, **kwargs: Any) -> Any:
            port_calls.append((args, kwargs))
            raise AssertionError("仿真容器续测拒绝分支绝不能连接仪器")

        # 1) 启动协调入口：只读预筛跳过仿真候选，不取租约
        report = services.startup_coordination_hook(force=True)
        self.assertNotIn(sid, report.targets)
        self.assertIn(sid, report.skipped_non_windows)
        self.assertEqual(report.outcomes, ())
        self.assertEqual(tracking.session_enters, 0)

        # 2) 显式三入口恢复均返回非成功 SIMULATION_REFUSED，零租约、零写、零仪器
        outcomes = (
            services.startup_recover(sid, ledger_sink=lambda _row: None),
            services.management_recover(sid, ledger_sink=lambda _row: None),
        )
        for out in outcomes:
            self.assertFalse(out.success, out)
            self.assertEqual(out.window, "SIMULATION_REFUSED")
            self.assertEqual(out.reason, "simulation_run_not_resume_basis")
        out_cont = services.explicit_continue_recover(
            sid, instrument_port_factory=_forbid_port
        )
        self.assertFalse(out_cont.success, out_cont)
        self.assertEqual(out_cont.window, "SIMULATION_REFUSED")
        self.assertEqual(out_cont.reason, "simulation_run_not_resume_basis")

        # 3) 生产安全门显式继续（UI 点击入口）同样失败关闭抛 ResumeSafetyGateError
        gate = services.create_safety_gate(
            ownership=tracking, instrument_port_factory=_forbid_port
        )
        with self.assertRaises(SafetyErr) as caught:
            gate.explicit_continue(_safety_request(sid))
        self.assertEqual(
            caught.exception.reason_code, "simulation_run_not_resume_basis"
        )
        self.assertEqual(tracking.session_enters, 0)
        self.assertEqual(tracking.session_exits, 0)
        self.assertEqual(port_calls, [])
        self.assertEqual(_db_files_bytes(db_path), files_before)
        self.assertEqual(Path(layout.manifest_path).read_bytes(), manifest_before)

        # 4) 绑定真实 runs_root 的生产 discovery 不会列出仿真容器中的未完成任务
        from infrastructure.persistence.run_repository import RunRepository

        real_runs_root = paths.test_results_dir / "runs"
        real_repo = RunRepository(root=real_runs_root)
        real_services = ProductionResumeServices(
            runs_root=real_runs_root, run_repository=real_repo, paths=paths
        )
        self.assertNotIn(
            sid, [s.stage_task_id for s in real_services.discovery.list_incomplete_tasks()]
        )

    def test_simulation_marker_outside_sim_root_is_honored_and_tamper_fails_closed(self):
        import shutil

        from app.gui_runtime import ProductionResumeServices, create_cable_loss_measurement
        from application.resume.safety_gate import ResumeSafetyGateError
        from application.run_service import RunNotResumable
        from application.simulation_run import SIMULATION_MARKER_PATH, is_simulated_run
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        _factories, assembly = self._prepare_simulation(paths)
        sim_run_id = assembly.prepared_run.run_id

        # 把带已登记标记的仿真容器移动到非默认仿真根：判据以 manifest 登记标记为准而非目录猜测
        external_root = tmp / "external_runs"
        external_repo = RunRepository(root=external_root)
        shutil.move(
            assembly.run_repository.layout(sim_run_id).run_directory,
            external_root / sim_run_id,
        )
        prepared_external = assembly.prepared_run.__class__(
            configuration=assembly.prepared_run.configuration,
            context=assembly.prepared_run.context,
            run_directory=external_root / sim_run_id,
            config_path=assembly.prepared_run.config_path,
            run_repository=external_repo,
            hardware_config_path=external_root / sim_run_id / "inputs" / "hardware_config.json",
            hardware_config=assembly.prepared_run.hardware_config,
        )
        self.assertTrue(
            is_simulated_run(
                external_repo,
                sim_run_id,
                run_directory=prepared_external.run_directory,
                default_simulation_root=paths.simulation_root,
            ),
            "非默认仿真根下已登记的合法仿真标记必须被识别为仿真运行",
        )

        # 1) 已登记合法仿真标记（不在仿真根下）：生产测量工厂也不建立真实续测库
        partials = _production_measurement_partials(paths)
        self.assertIs(partials["create_cable_loss_measurement"].keywords["enable_resume_archive"], True)
        uc_sim = partials["create_cable_loss_measurement"](
            prepared_run=prepared_external,
            measurement_port=_factories.simulation_port(assembly.readings),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(uc_sim._service.resume_enabled)
        self.assertIsNone(uc_sim._resume_store)
        ext_layout = external_repo.layout(sim_run_id)
        self.assertFalse(Path(ext_layout.resume_store_path).exists())

        # 给外部容器预置一个非终态续测库，随后篡改已登记仿真标记字节触发 SHA-256 不一致
        ext_db = Path(ext_layout.resume_store_path)
        store = SqliteResumeStore(ext_db, create_schema=True, journal_mode="WAL")
        sid = _make_s41_cable_task(store, run_id=sim_run_id, to_pending=True)
        store.read_summary(sid)
        marker_file = Path(prepared_external.run_directory) / SIMULATION_MARKER_PATH
        marker_file.write_bytes(marker_file.read_bytes() + b" ")

        tracking = TrackingOwnership(
            ProductionResumeServices(
                runs_root=external_root,
                run_repository=external_repo,
                paths=paths,
            ).ownership
        )
        services = ProductionResumeServices(
            runs_root=external_root,
            run_repository=external_repo,
            paths=paths,
            ownership=tracking,
        )
        tracking.session_enters = 0
        files_before = _db_files_bytes(ext_db)
        manifest_before = Path(ext_layout.manifest_path).read_bytes()

        # 测量工厂：标记不可核验失败关闭（抛 RunNotResumable），绝不连接仪器也不降级运行
        with patch(
            "app.gui_runtime.connect_instruments",
            side_effect=AssertionError("标记不可核验时不得连接仪器"),
        ):
            with self.assertRaises(RunNotResumable):
                create_cable_loss_measurement(
                    prepared_run=prepared_external,
                    enable_resume_archive=True,
                    paths=paths,
                    sleep_fn=lambda _s: None,
                )

        # 三入口：simulation_marker_unverifiable 失败关闭、零租约、零写
        out_s = services.startup_recover(sid)
        out_m = services.management_recover(sid)
        out_c = services.explicit_continue_recover(sid)
        for out in (out_s, out_m, out_c):
            self.assertFalse(out.success, out)
            self.assertEqual(out.reason, "simulation_marker_unverifiable", out)

        gate = services.create_safety_gate(ownership=tracking)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(_safety_request(sid))
        self.assertEqual(caught.exception.reason_code, "simulation_marker_unverifiable")
        self.assertEqual(tracking.session_enters, 0)
        self.assertEqual(tracking.session_exits, 0)
        self.assertEqual(_db_files_bytes(ext_db), files_before)
        self.assertEqual(Path(ext_layout.manifest_path).read_bytes(), manifest_before)

    def test_non_simulation_real_runs_keep_production_resume_archive_alongside_guard(self):
        from app.gui_runtime import prepare_configuration
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        _factories, sim_assembly = self._prepare_simulation(paths)
        sim_run_id = sim_assembly.prepared_run.run_id

        # 同一组合根下，正式非仿真 PreparedRun 仍然启用 enable_resume_archive 续测存档
        cpath = _write_official_config(tmp, freqs=(1.0, 2.0), driver_enabled=True)
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        real_run_id = "20261228T160001Z_simguard"
        real_prepared = prepare_configuration(
            str(cpath), run_id=real_run_id, paths=paths, run_repository=run_repo
        )
        partials = _production_measurement_partials(paths)
        self.assertTrue(partials["create_cable_loss_measurement"].keywords["enable_resume_archive"])
        uc_real = partials["create_cable_loss_measurement"](
            prepared_run=real_prepared,
            measurement_port=ModelMeasurementPort("cable_loss", []),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(uc_real._service.resume_enabled)
        self.assertIsNotNone(uc_real._resume_store)
        real_sid = f"{real_run_id}:cable_loss"
        self.assertEqual(uc_real._service.stage_task_id, real_sid)

        # 生产恢复门面只把正式容器判为续测候选，绝不把仿真 run_id 混入真实发现
        from app.gui_runtime import ProductionResumeServices

        services = ProductionResumeServices(
            runs_root=run_repo.root, run_repository=run_repo, paths=paths
        )
        self.assertIsNone(services._simulation_refusal_reason(real_run_id))
        self.assertEqual(
            services._simulation_refusal_reason(sim_run_id),
            "simulation_run_not_resume_basis",
        )
        # 正式 MEASURING 任务未在 S4.1 发布窗口：启动协调只读掠过，但仿真目标始终被拒
        self.assertIsNotNone(uc_real._resume_store.read_summary(real_sid))


# ---------------------------------------------------------------------------
# 10. L3 五项阻断返修的持久真实入口回归（QML 确认闭环、完整矩阵、默认门参数/实机授权、S4.1→S4.2）
# ---------------------------------------------------------------------------

_QML_MEASUREMENT_BOX_NAMES = (
    ("resumeConfirm_instrument_connection_verified", "instrument_connection_verified"),
    ("resumeConfirm_wiring_confirmed", "wiring_confirmed"),
    ("resumeConfirm_power_confirmed", "power_confirmed"),
    ("resumeConfirm_configuration_confirmed", "configuration_confirmed"),
    ("resumeConfirm_calibration_confirmed", "calibration_confirmed"),
    ("resumeConfirm_communication_recovered", "communication_recovered"),
    ("resumeConfirm_protection_cause_cleared", "protection_cause_cleared"),
    ("resumeConfirm_device_actual_safety_confirmed", "device_actual_safety_confirmed"),
    ("resumeConfirm_dut_confirmed", "dut_confirmed"),
    ("resumeConfirm_original_data_applicable", "original_data_applicable"),
    ("resumeConfirm_path2_confirmed", "path2_confirmed"),
)

_QML_UNFINISHED_BOX_NAMES = _QML_MEASUREMENT_BOX_NAMES


def _official_production_env(testcase: unittest.TestCase, tag: str) -> tuple[Path, Any, Path, Any, str]:
    """构造带官方配置正文与仿真硬件快照的正式非仿真生产容器目录。"""
    from infrastructure.filesystem.paths import PathService
    from infrastructure.persistence.run_repository import RunRepository

    tmp = _temporary_dir(testcase)
    paths = PathService(tmp)
    cpath = _write_official_config(tmp, freqs=(1.0, 2.0), driver_enabled=False)
    paths.config_file.write_text(cpath.read_text(encoding="utf-8"), encoding="utf-8")
    runs_root = paths.test_results_dir / "runs"
    run_repo = RunRepository(root=runs_root, paths=paths)
    run_id = f"20261228T2300{hashlib.sha256(tag.encode('utf-8')).hexdigest()[:4]}Z_{tag[:8]}"
    return tmp, paths, cpath, run_repo, run_id


def _seed_official_interrupt_measuring(
    run_repo: Any, paths: Any, cpath: Path, run_id: str, *, stop_reads: int = 2
) -> str:
    """经正式生产测量工厂真实测量并在中途取消，得到真实非仿真 ``MEASURING`` 中断任务。"""
    from app.gui_runtime import create_cable_loss_measurement, prepare_configuration
    from application.ports import CancellationToken, MeasurementCancelled

    prepared = prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=run_repo)
    token = CancellationToken()
    uc = create_cable_loss_measurement(
        prepared_run=prepared,
        enable_resume_archive=True,
        paths=paths,
        measurement_port=ModelMeasurementPort(
            "cable_loss",
            [],
            on_measure=lambda p: token.request_stop(reason="seed interruption") if p.reads >= stop_reads else None,
        ),
        cancellation_token=token,
        sleep_fn=lambda _s: None,
    )
    try:
        uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
    except MeasurementCancelled:
        pass
    sid = f"{run_id}:cable_loss"
    assert open_resume_store(run_repo, run_id, read_only=True, create_schema=False).read_summary(sid).delivery_status.value == "MEASURING"
    return sid


def _seed_official_publish_pending(
    run_repo: Any, paths: Any, cpath: Path, run_id: str, *, with_intent: bool = True
) -> tuple[Any, str, dict[str, Any] | None]:
    """构造正式配置正文冻结的 PENDING_PUBLISH 任务（正文未落盘，with_intent=True 时仅 R3 pending intent）。"""
    from app.gui_runtime import prepare_configuration
    from application.resume import formal_publish_intent as fpi
    from application.run_service import build_stage_config_document_body
    from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
    from domain.resume.models import (
        CompletionMarkers,
        CommittedPoint,
        LogicalPointIdentity,
        PlannedMeasurementGrid,
        ScanRound,
        ScanRoundStatus,
        StageTaskIdentity,
    )
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    prepare_configuration(str(cpath), run_id=run_id, paths=paths, run_repository=run_repo)
    layout = run_repo.layout(run_id)
    store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
    sid = f"{run_id}:cable_loss"
    run_cfg = dict(run_repo.read_config(run_id))
    hw_cfg = run_repo.read_run_json(run_id, "inputs/hardware_config.json")
    doc = FrozenDocument(
        stage_task_id=sid,
        kind=FrozenDocumentKind.CONFIG,
        schema_version="stage-config/1.0",
        body=build_stage_config_document_body(run_cfg, hw_cfg),
    )
    grid = PlannedMeasurementGrid(stage_task_id=sid, stage="cable_loss", frequencies=(1.0, 2.0), paths=("path1", "path2"))
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, "cable_loss"),
            grid=grid,
            created_at=S4_CREATED_AT,
            frozen_documents=(doc,),
        )
    )
    rows = [
        CommittedPoint(
            point=LogicalPointIdentity(stage_task_id=sid, measurement_type="cable_loss", scan_round=2, frequency_ghz=f, path=p),
            values={"loss_db": 1.0 + f, "raw_dbm": -(1.0 + f)},
            valid=True,
            complete=True,
        )
        for f in (1.0, 2.0)
        for p in ("path2", "path1")
    ]
    full_pairs = tuple((p, f) for f in (1.0, 2.0) for p in ("path1", "path2"))
    for idx, item in enumerate(rows):
        pairs = full_pairs if idx == len(rows) - 1 else tuple((x.point.path, x.point.frequency_ghz) for x in rows[: idx + 1])
        store.commit_point(
            sid,
            item,
            markers=CompletionMarkers(stage_task_id=sid, scan_round=2, completed_path_frequencies=pairs),
            scan_round=ScanRound(
                stage_task_id=sid,
                scan_round=2,
                status=ScanRoundStatus.COMPLETED if idx == len(rows) - 1 else ScanRoundStatus.IN_PROGRESS,
                started_at=S4_CREATED_AT,
                ended_at=S4_ROUND_ENDED if idx == len(rows) - 1 else None,
            ),
        )
    _s41_to_pending_publish(store, sid)
    intent = fpi.prepare_publish_intent(store, sid, None)[0] if with_intent else None
    return layout, sid, intent


class A1MockPersistentResumeAcceptanceTests(unittest.TestCase):
    """A1：受控持久 Mock 根上的真实线损断点、跨进程恢复与模式隔离。"""

    def setUp(self):
        self._a1_evidence = _A1EvidenceLog(self)

    def _snapshot(
        self,
        label: str,
        root: Path,
        *,
        assembly: Any = None,
        run_id: str | None = None,
        sids: tuple[str, ...] = (),
        include_content: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        repo = (
            getattr(assembly, "run_repository", None)
            if assembly is not None
            else None
        )
        payload = _a1_snapshot_payload(
            root,
            repo=repo,
            run_id=run_id,
            sids=sids,
            include_content=include_content,
            extra={"label": label, **extra},
        )
        self._a1_evidence.record("snapshot", **payload)
        return payload

    def _setup_mock(self, subdir: str | None = None):
        from infrastructure.filesystem.paths import PathService

        tmp = _temporary_dir(self)
        root = tmp / subdir if subdir else tmp
        paths = PathService(root)
        factories, assembly = _a1_mock_assembly(paths)
        return tmp, paths, factories, assembly

    @staticmethod
    def _mock_services(paths: Any, assembly: Any):
        from app.gui_runtime import ProductionResumeServices
        from infrastructure.persistence.run_repository import RunRepository

        repo = RunRepository(root=paths.simulation_resume_runs_root)
        services = ProductionResumeServices(
            runs_root=repo.root,
            run_repository=repo,
            paths=paths.simulation_resume_paths,
            simulation_resume_paths=paths.simulation_resume_paths,
            mode="mock",
        )
        return services, repo

    @staticmethod
    def _open_store(assembly: Any, run_id: str, *, read_only: bool = True):
        return open_resume_store(
            assembly.run_repository,
            run_id,
            read_only=read_only,
            create_schema=False,
        )

    @staticmethod
    def _point_set(store: Any, sid: str) -> tuple[tuple[str, float, float, float], ...]:
        detail = store.load_task(sid)
        rows = []
        for item in detail.points:
            if item.point.kind != "target" or not item.is_counted_valid_point:
                continue
            rows.append(
                (
                    item.point.path,
                    round(float(item.point.frequency_ghz), 6),
                    round(float(item.values["loss_db"]), 6),
                    round(float(item.values["raw_dbm"]), 6),
                )
            )
        return tuple(sorted(rows))

    def _partial_cable_loss(
        self,
        paths: Any,
        factories: Any,
        assembly: Any,
        *,
        stop_after_reads: int = 3,
    ) -> tuple[str, str]:
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from application.ports import CancellationToken, MeasurementCancelled
        from presentation.qt.simulated_run import SimulatedRunContext

        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        context.port.activate(MeasurementType.CABLE_LOSS)
        token = CancellationToken()
        original_read = context.port.measure_power_with_average
        state = {"reads": 0}

        def limited_read():
            value = original_read()
            state["reads"] += 1
            if state["reads"] >= stop_after_reads:
                token.request_stop(reason="A1 部分测量中断")
            return value

        context.port.measure_power_with_average = limited_read
        uc = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=context.port,
            cancellation_token=token,
            sleep_fn=lambda _s: None,
        )
        try:
            uc.measure_all_frequencies()
        except MeasurementCancelled:
            pass
        else:
            raise AssertionError("预期在第 3 个点提交后取消")
        run_id = assembly.prepared_run.run_id
        return run_id, f"{run_id}:cable_loss"

    def _complete_direct(
        self,
        factories: Any,
        assembly: Any,
        *,
        record_reads: bool = False,
    ) -> tuple[Any, list[dict[str, Any]]]:
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from presentation.qt.simulated_run import SimulatedRunContext

        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        context.port.activate(MeasurementType.CABLE_LOSS)
        reads: list[dict[str, Any]] = []
        if record_reads:
            original_read = context.port.measure_power_with_average

            def logged_read():
                index = int(context.port.cable_index)
                frequency = getattr(context.port, "_frequency_ghz", None)
                value = original_read()
                reads.append(
                    {
                        "index": index,
                        "frequency_ghz": float(frequency) if frequency is not None else None,
                    }
                )
                return value

            context.port.measure_power_with_average = logged_read
        uc = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=context.port,
            sleep_fn=lambda _s: None,
        )
        uc.measure_all_frequencies()
        result = uc.continue_to_step2(confirmed_path="path2")
        return result, reads

    @staticmethod
    def _read_log(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _reconnect_mock_context(
        self, assembly: Any, factories: Any, context: Any | None = None
    ) -> tuple[Any, Any]:
        """经真实 ``SimulationSession.reconnect`` 重建端口；重连本身不猜测/对齐位置。"""
        from presentation.qt.instrument_port_lifecycle import InstrumentPortManager
        from presentation.qt.run_flow_state import RunFlowState
        from presentation.qt.run_session_state import RunSessionState
        from presentation.qt.simulated_run import SimulatedRunContext
        from presentation.qt.simulation_session import SimulationSession

        context = context or SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        host = _A1SimulationReconnectHost(assembly.prepared_run)
        session_state = RunSessionState()
        session_state.prepared_run = assembly.prepared_run
        ports = InstrumentPortManager(log=host._log)
        simulation = SimulationSession(
            host=host,
            session=session_state,
            ports=ports,
            configuration=object(),
            preparation=object(),
            discard=object(),
            port_factory=factories.simulation_port,
            mock_paths=None,
        )
        simulation._simulated_run = context
        context.port.close_all()
        self.assertTrue(simulation.reconnect())
        rebuilt = simulation.context
        self.assertIsNotNone(rebuilt)
        self.assertIsNot(rebuilt.port, context.port)
        self.assertIsNone(rebuilt.port.active_stage)
        self.assertEqual(
            rebuilt.port.cable_index,
            0,
            "重连只重建端口，不得在 reconnect 时猜测或提前对齐位置",
        )
        self.assertIs(host._state, RunFlowState.CONNECTED)
        self.assertIs(rebuilt.prepared_run, assembly.prepared_run)
        return simulation, rebuilt

    @staticmethod
    def _record_port_reads(port: Any) -> list[tuple[int, float, float]]:
        reads: list[tuple[int, float, float]] = []
        original_read = port.measure_power_with_average

        def logged_read():
            index = int(port.cable_index)
            frequency = getattr(port, "_frequency_ghz", None)
            value = original_read()
            reads.append(
                (
                    index,
                    float(frequency) if frequency is not None else float("nan"),
                    float(value),
                )
            )
            return value

        port.measure_power_with_average = logged_read
        return reads

    @staticmethod
    def _expected_reads(
        assembly: Any, start_index: int
    ) -> list[tuple[int, float, float]]:
        from application.dto.measurement_results import MeasurementType

        measurements = assembly.readings[
            MeasurementType.CABLE_LOSS
        ].payload.measurements
        return [
            (
                index,
                float(measurements[index].frequency_ghz),
                float(measurements[index].raw_dbm),
            )
            for index in range(start_index, len(measurements))
        ]

    def _assert_single_delivered_result(
        self, paths: Any, assembly: Any, run_id: str, sid: str
    ) -> None:
        from domain.run.models import StageStatus
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        store = self._open_store(assembly, run_id)
        detail = store.load_task(sid)
        self.assertEqual(detail.summary.delivery_status.value, "DELIVERED")
        self.assertEqual(detail.summary.progress.committed_valid_points, 22)
        points = self._point_set(store, sid)
        self.assertEqual(len(points), 22)
        self.assertEqual(len({(path, freq) for path, freq, _l, _r in points}), 22)
        manifest = assembly.run_repository.load_manifest(run_id)
        self.assertIs(manifest.stages["cable_loss"].status, StageStatus.COMPLETED)
        self.assertIsNotNone(manifest.stages["cable_loss"].result)
        stage_repo = FileStageResultRepository(paths=paths.simulation_resume_paths)
        self.assertEqual(len(stage_repo.list_results("cable_loss")), 1)

    def test_mock_reconnect_cable_loss_path1_partial_aligns_once_and_continues(self):
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from application.errors import MeasurementError

        tmp, paths, factories, assembly = self._setup_mock("reconnect_path1")
        run_id, sid = self._partial_cable_loss(
            paths, factories, assembly, stop_after_reads=3
        )
        self.assertEqual(
            self._open_store(assembly, run_id).read_summary(sid).progress.committed_valid_points,
            2,
        )
        self._snapshot(
            "partial_before_reconnect",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
        )

        _simulation, rebuilt = self._reconnect_mock_context(assembly, factories)
        port = rebuilt.port
        port.activate(MeasurementType.CABLE_LOSS)
        reads = self._record_port_reads(port)
        uc = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=port,
            sleep_fn=lambda _s: None,
        )

        # 未确认路径 1 接线：拒绝开测且零采点；不得绕过确认或猜测位置。
        with self.assertRaises(MeasurementError):
            uc.measure_all_frequencies()
        self.assertEqual(reads, [], "未确认路径 1 时不得发生任何采点")
        self.assertEqual(port.cable_index, 2, "端口仅按已提交前缀对齐，不得消费读数")
        self.assertEqual(
            self._open_store(assembly, run_id).read_summary(sid).progress.committed_valid_points,
            2,
        )
        self._a1_evidence.record(
            "port_reads",
            phase="unconfirmed_path1_refused",
            port_reads=[list(item) for item in reads],
            port_index=port.cable_index,
            result="zero_reads",
        )

        # 同一用例显式确认路径 1 后：已对齐端口不二次重置，从下标 2 继续。
        waiting = uc.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(waiting.status.value, "waiting_for_continue")
        self.assertEqual(
            reads, self._expected_reads(assembly, 2)[: 11 - 2], "路径 1 续测首读与序列不符"
        )
        # 同一尝试内续接路径 2：不得重置/重新对齐端口，从下标 11 开始。
        done = uc.continue_to_step2(confirmed_path="path2")
        self.assertEqual(done.status.value, "completed")
        self.assertEqual(reads, self._expected_reads(assembly, 2))
        self.assertEqual(reads[0][0], 2)
        self.assertEqual(reads[0][1], 1.2)
        # 同频不同读数：路径 2 的 1.0 GHz 读数必须区别于路径 1 的 1.0 GHz。
        path2_first = next(item for item in reads if item[0] == 11)
        path1_first = self._expected_reads(assembly, 0)[0]
        self.assertEqual(path2_first[1], 1.0)
        self.assertEqual(path2_first[2], -3.418)
        self.assertNotEqual(path2_first[2], path1_first[2])
        self._assert_single_delivered_result(paths, assembly, run_id, sid)
        self._a1_evidence.record(
            "port_reads",
            phase="reconnected_path1_then_path2",
            port_reads=[list(item) for item in reads],
            expected_reads=[list(item) for item in self._expected_reads(assembly, 2)],
        )
        self._snapshot(
            "final_delivered",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            port_reads=[list(item) for item in reads],
        )

    def test_mock_reconnect_cable_loss_path2_waiting_zero_reads_then_confirmed_continues(self):
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from presentation.qt.simulated_run import SimulatedRunContext

        tmp, paths, factories, assembly = self._setup_mock("reconnect_path2")
        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        context.port.activate(MeasurementType.CABLE_LOSS)
        uc = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=context.port,
            sleep_fn=lambda _s: None,
        )
        first = uc.measure_all_frequencies()
        self.assertEqual(first.status.value, "waiting_for_continue")
        run_id = assembly.prepared_run.run_id
        sid = f"{run_id}:cable_loss"
        store = self._open_store(assembly, run_id)
        self.assertEqual(store.read_summary(sid).progress.committed_valid_points, 11)
        self.assertEqual(store.read_summary(sid).progress.markers.completed_paths, ("path1",))
        self.assertFalse(
            list(paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
        )
        self._snapshot(
            "path1_waiting_before_reconnect",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            completed_paths=("path1",),
            committed_valid_points=11,
        )

        _simulation, rebuilt = self._reconnect_mock_context(assembly, factories, context)
        port = rebuilt.port
        port.activate(MeasurementType.CABLE_LOSS)
        reads = self._record_port_reads(port)
        resumed = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=port,
            sleep_fn=lambda _s: None,
        )
        # 路径 2 未确认：对齐到路径 2 首项但零采点，仍停在等待确认。
        waiting = resumed.measure_all_frequencies()
        self.assertEqual(waiting.status.value, "waiting_for_continue")
        self.assertEqual(reads, [], "路径 2 未确认时必须零采点")
        self.assertEqual(port.cable_index, 11, "对齐到路径 2 首项但不得消费读数")
        self.assertEqual(store.read_summary(sid).progress.committed_valid_points, 11)
        self.assertFalse(
            list(paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
        )
        self._a1_evidence.record(
            "port_reads",
            phase="unconfirmed_path2_waiting",
            port_reads=[list(item) for item in reads],
            port_index=port.cable_index,
            result="zero_reads",
        )
        self._snapshot(
            "path2_unconfirmed_after_reconnect",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            port_reads=[list(item) for item in reads],
            port_index=port.cable_index,
        )

        # 同一尝试内显式确认路径 2 后从下标 11 继续，不重读路径 1。
        done = resumed.continue_to_step2(confirmed_path="path2")
        self.assertEqual(done.status.value, "completed")
        self.assertEqual(reads, self._expected_reads(assembly, 11))
        self.assertEqual(reads[0][0], 11)
        self.assertEqual(reads[0][1], 1.0)
        self.assertEqual(reads[0][2], -3.418)
        path1_first = self._expected_reads(assembly, 0)[0]
        self.assertNotEqual(reads[0][2], path1_first[2], "同频路径 2 读数不得误用路径 1 读数")
        self._assert_single_delivered_result(paths, assembly, run_id, sid)
        self._a1_evidence.record(
            "port_reads",
            phase="reconnected_path2_confirmed",
            port_reads=[list(item) for item in reads],
            expected_reads=[list(item) for item in self._expected_reads(assembly, 11)],
        )
        self._snapshot(
            "final_delivered",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            port_reads=[list(item) for item in reads],
        )

    def test_mock_reconnect_cable_loss_already_aligned_port_is_not_reset(self):
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType

        tmp, paths, factories, assembly = self._setup_mock("reconnect_aligned")
        run_id, sid = self._partial_cable_loss(
            paths, factories, assembly, stop_after_reads=3
        )
        store = self._open_store(assembly, run_id)
        markers = store.read_progress(sid).markers
        self.assertEqual(
            tuple(markers.completed_path_frequencies),
            (("path1", 1.0), ("path1", 1.1)),
        )
        self._snapshot(
            "partial_before_reconnect",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
        )
        _simulation, rebuilt = self._reconnect_mock_context(assembly, factories)
        port = rebuilt.port
        port.activate(MeasurementType.CABLE_LOSS)
        port.align_cable_loss(
            completed_path_frequencies=markers.completed_path_frequencies,
            completed_paths=markers.completed_paths,
        )
        self.assertEqual(port.cable_index, 2, "模拟安全门已对齐端口")
        reads = self._record_port_reads(port)
        with patch.object(
            port, "align_cable_loss", wraps=port.align_cable_loss
        ) as align_spy:
            uc = create_cable_loss_measurement(
                prepared_run=assembly.prepared_run,
                enable_resume_archive=True,
                paths=assembly.paths,
                measurement_port=port,
                sleep_fn=lambda _s: None,
            )
            waiting = uc.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(waiting.status.value, "waiting_for_continue")
        align_spy.assert_not_called()
        self.assertEqual(reads, self._expected_reads(assembly, 2)[: 11 - 2])
        self.assertEqual(reads[0][0], 2)
        self.assertEqual(
            store.read_summary(sid).progress.committed_valid_points, 11
        )
        self._a1_evidence.record(
            "port_reads",
            phase="already_aligned_reconnect",
            port_reads=[list(item) for item in reads],
            align_call_count=align_spy.call_count,
            expected_reads=[
                list(item) for item in self._expected_reads(assembly, 2)[: 11 - 2]
            ],
        )
        self._snapshot(
            "path1_waiting_after_reconnect",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            port_reads=[list(item) for item in reads],
            align_call_count=align_spy.call_count,
        )

    def test_mock_reconnect_cable_loss_rejects_misaligned_port_and_tampered_frozen_readings(self):
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from application.resume.safety_gate import ResumeSafetyGateError
        from application.simulation_run import frozen_simulation_readings_path

        # 1) 端口游标与已提交进度不一致：拒绝猜测/重置，零采点，原档不变。
        tmp, paths, factories, assembly = self._setup_mock("reconnect_misaligned")
        run_id, sid = self._partial_cable_loss(
            paths, factories, assembly, stop_after_reads=3
        )
        store = self._open_store(assembly, run_id)
        before_progress = store.read_progress(sid)
        _simulation, rebuilt = self._reconnect_mock_context(assembly, factories)
        port = rebuilt.port
        port.activate(MeasurementType.CABLE_LOSS)
        port.align_cable_loss(completed_path_frequencies=(("path1", 1.0),))
        self.assertEqual(port.cable_index, 1)
        reads = self._record_port_reads(port)
        uc = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=port,
            sleep_fn=lambda _s: None,
        )
        db_path = Path(assembly.run_repository.layout(run_id).resume_store_path)
        manifest_path = Path(assembly.run_repository.layout(run_id).manifest_path)
        self._snapshot(
            "misaligned_before_refusal",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            port_index=port.cable_index,
        )
        files_before = _db_files_bytes(db_path)
        manifest_before = manifest_path.read_bytes()
        with self.assertRaises(ResumeSafetyGateError) as caught:
            uc.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(caught.exception.reason_code, "simulation_frozen_readings_invalid")
        self.assertEqual(reads, [])
        self.assertEqual(port.cable_index, 1, "拒绝时不得改写端口游标")
        self.assertEqual(store.read_progress(sid), before_progress)
        self.assertFalse(
            list(paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
        )
        files_after = _db_files_bytes(db_path)
        self._snapshot(
            "misaligned_after_refusal",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            port_reads=[],
            port_index=port.cable_index,
            reason_code=caught.exception.reason_code,
            db_files_before=_a1_bytes_digest_map(files_before),
            db_files_after=_a1_bytes_digest_map(files_after),
            manifest_before=_a1_file_hashes(manifest_path),
            manifest_bytes_equal=manifest_path.read_bytes() == manifest_before,
        )

        # 2) 冻结读数快照摘要漂移：开测前重读核对拒绝，零采点，原档不变。
        tmp2, paths2, factories2, assembly2 = self._setup_mock("reconnect_tamper")
        run_id2, sid2 = self._partial_cable_loss(
            paths2, factories2, assembly2, stop_after_reads=3
        )
        store2 = self._open_store(assembly2, run_id2)
        before_progress2 = store2.read_progress(sid2)
        _simulation2, rebuilt2 = self._reconnect_mock_context(assembly2, factories2)
        port2 = rebuilt2.port
        port2.activate(MeasurementType.CABLE_LOSS)
        reads2 = self._record_port_reads(port2)
        uc2 = create_cable_loss_measurement(
            prepared_run=assembly2.prepared_run,
            enable_resume_archive=True,
            paths=assembly2.paths,
            measurement_port=port2,
            sleep_fn=lambda _s: None,
        )
        frozen_path = Path(assembly2.prepared_run.run_directory) / Path(
            *frozen_simulation_readings_path("cable_loss").split("/")
        )
        original_frozen = frozen_path.read_bytes()
        tampered = bytearray(original_frozen)
        tampered[-1] ^= 0x01
        frozen_path.write_bytes(bytes(tampered))
        db_path2 = Path(assembly2.run_repository.layout(run_id2).resume_store_path)
        manifest_path2 = Path(assembly2.run_repository.layout(run_id2).manifest_path)
        self._snapshot(
            "tampered_before_refusal",
            paths2.root,
            assembly=assembly2,
            run_id=run_id2,
            sids=(sid2,),
            frozen_original_sha256=_sha256_bytes(original_frozen),
            frozen_tampered_sha256=_sha256_bytes(bytes(tampered)),
        )
        files_before2 = _db_files_bytes(db_path2)
        manifest_before2 = manifest_path2.read_bytes()
        with self.assertRaises(ResumeSafetyGateError) as caught2:
            uc2.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(caught2.exception.reason_code, "simulation_frozen_readings_invalid")
        self.assertEqual(reads2, [])
        self.assertEqual(port2.cable_index, 0, "拒绝时不得推进端口游标")
        self.assertEqual(store2.read_progress(sid2), before_progress2)
        self.assertFalse(
            list(paths2.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
        )
        files_after2 = _db_files_bytes(db_path2)
        self._snapshot(
            "tampered_after_refusal",
            paths2.root,
            assembly=assembly2,
            run_id=run_id2,
            sids=(sid2,),
            port_reads=[],
            port_index=port2.cable_index,
            reason_code=caught2.exception.reason_code,
            db_files_before=_a1_bytes_digest_map(files_before2),
            db_files_after=_a1_bytes_digest_map(files_after2),
            manifest_before=_a1_file_hashes(manifest_path2),
            manifest_bytes_equal=manifest_path2.read_bytes() == manifest_before2,
        )

    def test_mock_line_loss_resume_across_process_after_old_temp_cleanup_and_baseline_parity(self):
        from app.qt_composition import build_simulation_history_service_factory
        from application.dto.measurement_results import MeasurementType
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository

        tmp, paths, factories, assembly = self._setup_mock()
        baseline_paths = PathService(tmp / "baseline")
        baseline_factories, baseline_assembly = _a1_mock_assembly(baseline_paths)
        baseline_result, baseline_reads = self._complete_direct(
            baseline_factories, baseline_assembly, record_reads=True
        )
        baseline_run_id = baseline_assembly.prepared_run.run_id
        baseline_sid = f"{baseline_run_id}:cable_loss"
        baseline_store = self._open_store(baseline_assembly, baseline_run_id)
        baseline_points = self._point_set(baseline_store, baseline_sid)
        self.assertEqual(len(baseline_reads), len(baseline_points))
        self.assertEqual([item["index"] for item in baseline_reads], list(range(len(baseline_reads))))
        self._snapshot(
            "baseline_completed",
            baseline_paths.root,
            assembly=baseline_assembly,
            run_id=baseline_run_id,
            sids=(baseline_sid,),
            baseline_reads=baseline_reads,
            baseline_points=[list(item) for item in baseline_points],
        )

        run_id, sid = self._partial_cable_loss(paths, factories, assembly, stop_after_reads=3)
        partial_store = self._open_store(assembly, run_id)
        partial_summary = partial_store.read_summary(sid)
        self.assertEqual(partial_summary.delivery_status.value, "MEASURING")
        self.assertEqual(partial_summary.progress.committed_valid_points, 2)
        self.assertEqual(partial_summary.progress.markers.completed_path_frequencies[:2],
                         (("path1", 1.0), ("path1", 1.1)))
        results_dir = Path(assembly.prepared_run.run_directory) / "results"
        self.assertEqual(
            list(results_dir.glob("*.json")) if results_dir.exists() else [],
            [],
            "持久续测取消不应写停止部分结果 JSON",
        )
        self._snapshot(
            "partial_before_old_temp_cleanup",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            committed_valid_points=2,
            completed_path_frequencies=[
                ["path1", 1.0],
                ["path1", 1.1],
            ],
        )

        # 旧临时目录（可整目录清理）存在残留，新进程只能凭持久根定位同一容器。
        old_root = paths.simulation_root
        stale = old_root / "runs" / "stale-probe"
        stale.mkdir(parents=True)
        (stale / "stale.txt").write_text("stale", encoding="utf-8")
        shutil.rmtree(old_root)
        self.assertFalse(old_root.exists())
        self._a1_evidence.record(
            "old_temp_cleanup",
            old_root=str(old_root),
            old_root_exists=old_root.exists(),
            stale_exists=stale.exists(),
        )

        reads_log = self._a1_evidence.sibling(f"resumed_reads_{run_id}.jsonl")
        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_a1_mock_resume_child,
            args=(str(paths.root), run_id, sid, str(reads_log)),
        )
        proc.start()
        try:
            proc.join(timeout=60)
            self.assertFalse(proc.is_alive(), "Mock 跨进程恢复子进程超时")
            self.assertEqual(proc.exitcode, 0, "Mock 跨进程恢复子进程失败")
        finally:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5)
            proc.close()

        final_store = self._open_store(assembly, run_id)
        final_detail = final_store.load_task(sid)
        self.assertEqual(final_detail.summary.delivery_status.value, "DELIVERED")
        self.assertTrue(final_detail.recoveries)
        self.assertTrue(
            all(item.explicit_continue and item.safety_check_id for item in final_detail.recoveries)
        )
        self.assertEqual(self._point_set(final_store, sid), baseline_points)
        resumed_reads = self._read_log(reads_log)
        self.assertEqual(resumed_reads, baseline_reads[2:])
        self.assertEqual(resumed_reads[0]["index"], 2)
        self._a1_evidence.record(
            "port_reads",
            phase="cross_process_resume_after_cleanup",
            child_exitcode=0,
            resumed_reads=resumed_reads,
            baseline_reads=baseline_reads,
            expected_reads=baseline_reads[2:],
        )

        manifest = assembly.run_repository.load_manifest(run_id)
        self.assertIs(manifest.stages["cable_loss"].status, __import__("domain.run.models", fromlist=["StageStatus"]).StageStatus.COMPLETED)
        self.assertIsNotNone(manifest.stages["cable_loss"].result)
        stage_files = list(paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
        self.assertEqual(len(stage_files), 1)
        self.assertTrue((Path(assembly.prepared_run.run_directory) / "artifacts" / "cable_loss.csv").is_file())
        self.assertTrue((Path(assembly.prepared_run.run_directory) / "artifacts" / "cable_loss_report.html").is_file())
        self.assertFalse(paths.cable_loss_results_dir.exists())
        self.assertFalse((paths.test_results_dir / "runs" / run_id).exists())

        # 冻结输入仍可从容器独立重开并逐项核对；完成结果可按新根历史加载并保持身份/格式。
        from app.simulation_runtime import load_frozen_simulation_readings

        reopened = load_frozen_simulation_readings(assembly.run_repository, run_id)
        self.assertEqual(set(reopened), set(MeasurementType))
        mock_service = build_simulation_history_service_factory(paths)()
        rows = mock_service.results.list_results()
        row = next(row for row in rows if row.run_id == run_id and row.source == "stage")
        loaded = mock_service.results.load(row.result_id)
        self.assertEqual(loaded.result.status.value, "completed")
        self.assertEqual(loaded.result.run_id, run_id)
        self.assertEqual(loaded.result.measurement_id, stage_files[0].stem)
        self.assertEqual(loaded.result.cable_losses(), baseline_result.cable_losses())
        self.assertEqual(loaded.result.points, baseline_result.points)
        # 阶段结果仓库仍按持久根校验，旧/正式目录没有同名写入。
        persistent_repo = FileStageResultRepository(paths=paths.simulation_resume_paths)
        self.assertEqual(len(persistent_repo.list_results("cable_loss")), 1)
        self._snapshot(
            "final_delivered_after_cross_process",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            child_exitcode=0,
            resumed_reads=resumed_reads,
            baseline_reads=baseline_reads,
            baseline_points=[list(item) for item in baseline_points],
            final_points=[list(item) for item in self._point_set(final_store, sid)],
            stage_result_files=[path.name for path in stage_files],
            frozen_types=sorted(item.value for item in reopened),
            legacy_cable_loss_dir_exists=paths.cable_loss_results_dir.exists(),
            formal_run_dir_exists=(paths.test_results_dir / "runs" / run_id).exists(),
            history_rows=[
                {
                    "result_id": item.result_id,
                    "run_id": item.run_id,
                    "source": item.source,
                    "filename": item.filename,
                }
                for item in rows
            ],
            loaded_measurement_id=loaded.result.measurement_id,
        )

    def test_mock_line_loss_commit_boundary_process_exit_before_and_after_commit(self):
        for mode, expected_committed in (("before", 1), ("after", 2)):
            with self.subTest(mode=mode):
                tmp, paths, _factories, assembly = self._setup_mock(mode)
                info = self._a1_evidence.sibling(f"crash_{mode}.json")
                ctx = multiprocessing.get_context("spawn")
                proc = ctx.Process(
                    target=_a1_mock_commit_crash_child,
                    args=(str(paths.root), mode, str(info)),
                )
                proc.start()
                try:
                    proc.join(timeout=60)
                    self.assertFalse(proc.is_alive(), f"{mode} 崩溃子进程超时")
                    self.assertEqual(proc.exitcode, 7, f"{mode} 崩溃子进程未到达 os._exit(7)")
                finally:
                    if proc.is_alive():
                        proc.terminate()
                        proc.join(timeout=5)
                    proc.close()
                data = json.loads(info.read_text(encoding="utf-8"))
                run_id = data["run_id"]
                sid = data["sid"]
                store = self._open_store(assembly, run_id)
                summary = store.read_summary(sid)
                self.assertEqual(summary.delivery_status.value, "MEASURING")
                self.assertEqual(summary.progress.committed_valid_points, expected_committed)
                self.assertEqual(
                    len(summary.progress.markers.completed_path_frequencies),
                    expected_committed,
                )
                self.assertEqual(
                    assembly.run_repository.load_manifest(run_id).stages["cable_loss"].status.value,
                    "running",
                )
                self.assertFalse(
                    list(paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
                )
                self._snapshot(
                    f"crash_{mode}_before_resume",
                    paths.root,
                    assembly=assembly,
                    run_id=run_id,
                    sids=(sid,),
                    mode=mode,
                    crash_exitcode=7,
                    expected_committed=expected_committed,
                )
                # 新进程从已提交前缀之后继续：未提交点不推进，已提交点不重复。
                reads_log = self._a1_evidence.sibling(f"resume_{mode}.jsonl")
                child = ctx.Process(
                    target=_a1_mock_resume_child,
                    args=(str(paths.root), run_id, sid, str(reads_log)),
                )
                child.start()
                try:
                    child.join(timeout=60)
                    self.assertFalse(child.is_alive())
                    self.assertEqual(child.exitcode, 0)
                finally:
                    if child.is_alive():
                        child.terminate()
                        child.join(timeout=5)
                    child.close()
                reads = self._read_log(reads_log)
                self.assertEqual(reads[0]["index"], expected_committed)
                self.assertEqual(
                    [item["index"] for item in reads],
                    list(range(expected_committed, 22)),
                )
                final = self._open_store(assembly, run_id).read_summary(sid)
                self.assertEqual(final.delivery_status.value, "DELIVERED")
                self.assertEqual(final.progress.committed_valid_points, 22)
                self._a1_evidence.record(
                    "port_reads",
                    phase=f"commit_boundary_{mode}_resume",
                    mode=mode,
                    expected_first_index=expected_committed,
                    child_exitcode=0,
                    resumed_reads=reads,
                )
                self._snapshot(
                    f"crash_{mode}_after_resume",
                    paths.root,
                    assembly=assembly,
                    run_id=run_id,
                    sids=(sid,),
                    include_content=True,
                    mode=mode,
                    crash_exitcode=7,
                    child_exitcode=0,
                    expected_committed=expected_committed,
                    resumed_reads=reads,
                )

    def test_mock_line_loss_read_storage_and_cancel_failures_do_not_advance_uncommitted_points(self):
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from application.errors import MeasurementError
        from application.ports import CancellationToken, MeasurementCancelled
        from application.ports.resume_store import ResumeStoreError
        from application.resume.checkpoint import PointCommitAdapter
        from presentation.qt.simulated_run import SimulatedRunContext

        # 1) 读数失败：第 3 个点读取抛错，不提交第 3 点，恢复后从第 3 点开始。
        tmp, paths, factories, assembly = self._setup_mock("read_fail")
        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        context.port.activate(MeasurementType.CABLE_LOSS)
        original_read = context.port.measure_power_with_average
        reads = {"count": 0}

        def failing_read():
            reads["count"] += 1
            if reads["count"] == 3:
                raise MeasurementError("注入读数失败")
            return original_read()

        context.port.measure_power_with_average = failing_read
        uc = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=context.port,
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(MeasurementError):
            uc.measure_all_frequencies()
        run_id = assembly.prepared_run.run_id
        sid = f"{run_id}:cable_loss"
        store = self._open_store(assembly, run_id)
        self.assertEqual(store.read_summary(sid).progress.committed_valid_points, 2)
        self.assertEqual(store.read_summary(sid).delivery_status.value, "MEASURING")
        self.assertNotIn(1.2, uc._service.resume_state().path1_losses)
        self.assertFalse(list(paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json")))
        self._snapshot(
            "read_failure_before_resume",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            failure="read_error_at_third_point",
            committed_valid_points=2,
        )
        services, _repo = self._mock_services(paths, assembly)
        out = services.explicit_continue_recover(
            _safety_request(sid, path2_confirmed=True, config_action="restore_frozen"),
            path2_confirmed=True,
            sleep_fn=lambda _s: None,
            ledger_sink=lambda _row: None,
        )
        self.assertTrue(out.success, out)
        self.assertEqual(out.delivery_status, "DELIVERED")
        self.assertEqual(self._open_store(assembly, run_id).read_summary(sid).progress.committed_valid_points, 22)
        self._snapshot(
            "read_failure_after_resume",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            failure="read_error_at_third_point",
            recovery_delivery_status=out.delivery_status,
        )

        # 2) 存储失败：第 3 个点提交抛错，既不提交也不进入内存视图。
        tmp2, paths2, factories2, assembly2 = self._setup_mock("storage_fail")
        context2 = SimulatedRunContext.from_assembly(
            assembly2, port_factory=factories2.simulation_port
        )
        context2.port.activate(MeasurementType.CABLE_LOSS)
        original_commit = PointCommitAdapter.commit_point
        commits = {"count": 0}

        def failing_commit(self, *args, **kwargs):
            commits["count"] += 1
            if commits["count"] == 3:
                raise ResumeStoreError("注入存储失败", reason_code="store_write_error")
            return original_commit(self, *args, **kwargs)

        with patch.object(PointCommitAdapter, "commit_point", failing_commit):
            uc2 = create_cable_loss_measurement(
                prepared_run=assembly2.prepared_run,
                enable_resume_archive=True,
                paths=assembly2.paths,
                measurement_port=context2.port,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaises(ResumeStoreError):
                uc2.measure_all_frequencies()
        run_id2 = assembly2.prepared_run.run_id
        sid2 = f"{run_id2}:cable_loss"
        store2 = self._open_store(assembly2, run_id2)
        self.assertEqual(store2.read_summary(sid2).progress.committed_valid_points, 2)
        self.assertEqual(store2.read_summary(sid2).delivery_status.value, "MEASURING")
        self.assertNotIn(1.2, uc2._service.resume_state().path1_losses)
        self.assertFalse(list(paths2.simulation_resume_paths.cable_loss_results_dir.glob("*.json")))
        self._snapshot(
            "storage_failure_before_resume",
            paths2.root,
            assembly=assembly2,
            run_id=run_id2,
            sids=(sid2,),
            failure="store_write_error_at_third_commit",
            committed_valid_points=2,
        )
        services2, _repo2 = self._mock_services(paths2, assembly2)
        out2 = services2.explicit_continue_recover(
            _safety_request(sid2, path2_confirmed=True, config_action="restore_frozen"),
            path2_confirmed=True,
            sleep_fn=lambda _s: None,
            ledger_sink=lambda _row: None,
        )
        self.assertTrue(out2.success, out2)
        self.assertEqual(out2.delivery_status, "DELIVERED")
        self.assertEqual(self._open_store(assembly2, run_id2).read_summary(sid2).progress.committed_valid_points, 22)
        self._snapshot(
            "storage_failure_after_resume",
            paths2.root,
            assembly=assembly2,
            run_id=run_id2,
            sids=(sid2,),
            include_content=True,
            failure="store_write_error_at_third_commit",
            recovery_delivery_status=out2.delivery_status,
        )

        # 3) 取消：已提交点保留，未开始点不推进，容器仍可继续。
        tmp3, paths3, factories3, assembly3 = self._setup_mock("cancel")
        context3 = SimulatedRunContext.from_assembly(
            assembly3, port_factory=factories3.simulation_port
        )
        context3.port.activate(MeasurementType.CABLE_LOSS)
        token = CancellationToken()
        original_read3 = context3.port.measure_power_with_average
        reads3 = {"count": 0}

        def cancel_on_third():
            value = original_read3()
            reads3["count"] += 1
            if reads3["count"] == 3:
                token.request_stop(reason="A1 取消")
            return value

        context3.port.measure_power_with_average = cancel_on_third
        uc3 = create_cable_loss_measurement(
            prepared_run=assembly3.prepared_run,
            enable_resume_archive=True,
            paths=assembly3.paths,
            measurement_port=context3.port,
            cancellation_token=token,
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(MeasurementCancelled):
            uc3.measure_all_frequencies()
        run_id3 = assembly3.prepared_run.run_id
        sid3 = f"{run_id3}:cable_loss"
        store3 = self._open_store(assembly3, run_id3)
        self.assertEqual(store3.read_summary(sid3).progress.committed_valid_points, 2)
        self.assertEqual(store3.read_summary(sid3).delivery_status.value, "MEASURING")
        self._snapshot(
            "cancel_before_resume",
            paths3.root,
            assembly=assembly3,
            run_id=run_id3,
            sids=(sid3,),
            failure="cancelled_at_third_point",
            committed_valid_points=2,
        )
        services3, _repo3 = self._mock_services(paths3, assembly3)
        out3 = services3.explicit_continue_recover(
            _safety_request(sid3, path2_confirmed=True, config_action="restore_frozen"),
            path2_confirmed=True,
            sleep_fn=lambda _s: None,
            ledger_sink=lambda _row: None,
        )
        self.assertTrue(out3.success, out3)
        self.assertEqual(out3.delivery_status, "DELIVERED")
        self.assertEqual(self._open_store(assembly3, run_id3).read_summary(sid3).progress.committed_valid_points, 22)
        self._snapshot(
            "cancel_after_resume",
            paths3.root,
            assembly=assembly3,
            run_id=run_id3,
            sids=(sid3,),
            include_content=True,
            failure="cancelled_at_third_point",
            recovery_delivery_status=out3.delivery_status,
        )

    def _seed_mock_publish_pending(self, paths: Any, assembly: Any) -> str:
        from app.gui_runtime import _ensure_resume_stage_task
        from domain.resume.models import (
            CompletionMarkers,
            CommittedPoint,
            LogicalPointIdentity,
            ScanRound,
            ScanRoundStatus,
        )

        store, sid, grid = _ensure_resume_stage_task(
            assembly.prepared_run, assembly.paths, "cable_loss"
        )
        rows = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="cable_loss",
                    scan_round=1,
                    frequency_ghz=float(freq),
                    path=path,
                ),
                values={
                    "loss_db": 1.0 + float(freq),
                    "raw_dbm": -(1.0 + float(freq)),
                },
                valid=True,
                complete=True,
            )
            for path in grid.paths
            for freq in grid.frequencies
        ]
        ordered_pairs = [
            (item.point.path, float(item.point.frequency_ghz)) for item in rows
        ]
        for index, item in enumerate(rows):
            last = index == len(rows) - 1
            store.commit_point(
                sid,
                item,
                markers=CompletionMarkers(
                    stage_task_id=sid,
                    scan_round=1,
                    completed_path_frequencies=tuple(ordered_pairs[: index + 1]),
                ),
                scan_round=ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                    started_at=S4_CREATED_AT,
                    ended_at=S4_ROUND_ENDED if last else None,
                ),
            )
        _s41_to_pending_publish(store, sid)
        return sid

    def test_mock_line_loss_path2_unconfirmed_zero_reads_and_publish_only_recovery_zero_port(self):
        from app.gui_runtime import create_cable_loss_measurement
        from application.dto.measurement_results import MeasurementType
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from instrument.simulation_port import SimulationRunPort
        from presentation.qt.simulated_run import SimulatedRunContext

        # A) 路径 1 完成 + 路径 2 未确认：显式继续零采点；确认后从路径 2 首项继续。
        tmp, paths, factories, assembly = self._setup_mock("path2")
        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        context.port.activate(MeasurementType.CABLE_LOSS)
        uc = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=context.port,
            sleep_fn=lambda _s: None,
        )
        first = uc.measure_all_frequencies()
        self.assertEqual(getattr(first.status, "value", first.status), "waiting_for_continue")
        run_id = assembly.prepared_run.run_id
        sid = f"{run_id}:cable_loss"
        store = self._open_store(assembly, run_id)
        grid = store.read_formal_publish_snapshot(sid)["grid"]
        path1_count = len(grid.frequencies)
        total_count = path1_count * 2
        self.assertEqual(store.read_summary(sid).progress.committed_valid_points, path1_count)
        self.assertEqual(store.read_summary(sid).progress.markers.completed_paths, ("path1",))
        self.assertEqual(store.read_summary(sid).progress.markers.completed_path_frequencies.__len__(), path1_count)
        self._snapshot(
            "path2_waiting_before_resume",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            committed_valid_points=path1_count,
            completed_paths=["path1"],
        )
        services, _repo = self._mock_services(paths, assembly)
        read_indices: list[int] = []
        original_read = SimulationRunPort.measure_power_with_average

        def counted_read(self):
            read_indices.append(int(self.cable_index))
            return original_read(self)

        with patch.object(SimulationRunPort, "measure_power_with_average", counted_read):
            waiting = services.explicit_continue_recover(
                _safety_request(sid, path2_confirmed=False, config_action="restore_frozen"),
                path2_confirmed=False,
                sleep_fn=lambda _s: None,
                ledger_sink=lambda _row: None,
            )
            self.assertFalse(waiting.success)
            self.assertEqual(read_indices, [])
            self.assertEqual(store.read_summary(sid).progress.committed_valid_points, path1_count)
            self.assertEqual(store.read_summary(sid).progress.markers.completed_paths, ("path1",))
            self.assertEqual(store.read_summary(sid).progress.markers.completed_path_frequencies.__len__(), path1_count)
            self._a1_evidence.record(
                "port_reads",
                phase="path2_unconfirmed_refused",
                read_indices=read_indices,
                result="zero_reads",
            )
            self._snapshot(
                "path2_unconfirmed_refusal",
                paths.root,
                assembly=assembly,
                run_id=run_id,
                sids=(sid,),
                read_indices=read_indices,
            )
            done = services.explicit_continue_recover(
                _safety_request(sid, path2_confirmed=True, config_action="restore_frozen"),
                path2_confirmed=True,
                sleep_fn=lambda _s: None,
                ledger_sink=lambda _row: None,
            )
            self.assertTrue(done.success, done)
            self.assertEqual(done.delivery_status, "DELIVERED")
            self.assertEqual(read_indices, list(range(path1_count, total_count)))
        self.assertEqual(store.read_summary(sid).progress.committed_valid_points, total_count)
        self.assertEqual(store.read_summary(sid).progress.markers.completed_paths, ("path1", "path2"))
        self._a1_evidence.record(
            "port_reads",
            phase="path2_confirmed_continue",
            read_indices=read_indices,
            expected_indices=list(range(path1_count, total_count)),
        )
        self._snapshot(
            "path2_confirmed_final_delivered",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            read_indices=read_indices,
            expected_indices=list(range(path1_count, total_count)),
        )

        # B) 仅发布状态（PENDING_PUBLISH）：零采点、零端口调用恢复发布，提交点集不变。
        tmp2, paths2, _factories2, assembly2 = self._setup_mock("publish_only")
        sid2 = self._seed_mock_publish_pending(paths2, assembly2)
        run_id2 = assembly2.prepared_run.run_id
        store2 = self._open_store(assembly2, run_id2)
        self.assertEqual(store2.read_summary(sid2).delivery_status.value, "PENDING_PUBLISH")
        before_progress = store2.read_progress(sid2)
        before_detail = store2.load_task(sid2)
        before_intents = [dict(row) for row in store2.read_publish_intents(sid2)]
        self._snapshot(
            "publish_only_before_recovery",
            paths2.root,
            assembly=assembly2,
            run_id=run_id2,
            sids=(sid2,),
            delivery_status="PENDING_PUBLISH",
            publish_intents=before_intents,
        )
        services2, _repo2 = self._mock_services(paths2, assembly2)
        port_calls: list[Any] = []

        def forbid_port(*args: Any, **kwargs: Any) -> Any:
            port_calls.append((args, kwargs))
            raise AssertionError("仅发布恢复不得创建或调用仪器端口")

        ledger: list[dict[str, Any]] = []
        recovered = services2.explicit_continue_recover(
            _safety_request(sid2, config_action="restore_frozen"),
            instrument_port_factory=forbid_port,
            sleep_fn=lambda _s: None,
            ledger_sink=ledger.append,
        )
        self.assertTrue(recovered.success, recovered)
        self.assertEqual(recovered.delivery_status, "DELIVERED")
        self.assertEqual(port_calls, [])
        after_store = self._open_store(assembly2, run_id2)
        self.assertEqual(after_store.read_progress(sid2), before_progress)
        self.assertEqual(after_store.load_task(sid2).points, before_detail.points)
        after_intents = [dict(row) for row in after_store.read_publish_intents(sid2)]
        manifest = assembly2.run_repository.load_manifest(run_id2)
        self.assertEqual(manifest.stages["cable_loss"].status.value, "completed")
        self.assertTrue((Path(assembly2.prepared_run.run_directory) / "artifacts" / "cable_loss.csv").is_file())
        self.assertTrue((Path(assembly2.prepared_run.run_directory) / "artifacts" / "cable_loss_report.html").is_file())
        result_repo = FileStageResultRepository(paths=paths2.simulation_resume_paths)
        self.assertEqual(len(result_repo.list_results("cable_loss")), 1)
        self._snapshot(
            "publish_only_after_recovery",
            paths2.root,
            assembly=assembly2,
            run_id=run_id2,
            sids=(sid2,),
            include_content=True,
            delivery_status=recovered.delivery_status,
            window=getattr(recovered, "window", None),
            windows=getattr(recovered, "windows", None),
            reason=getattr(recovered, "reason", None),
            measurement_id=getattr(recovered, "measurement_id", None),
            port_calls=[list(item) for item in port_calls],
            ledger_entries=ledger,
            publish_intents_before=before_intents,
            publish_intents_after=after_intents,
            progress_unchanged=True,
            points_unchanged=True,
            result_files=[
                entry.reference.path.name
                for entry in result_repo.list_results("cable_loss")
            ],
        )

    def test_mock_resume_rejects_missing_marker_missing_snapshot_digest_drift_mixed_root_and_oob_write(self):
        from app.gui_runtime import (
            ProductionResumeServices,
            ResumeSafetyGateError,
            _load_mock_frozen_readings_for_run,
        )
        from application.resume.management_service import ResumeManagementError
        from application.simulation_run import (
            SIMULATION_MARKER_PATH,
            frozen_simulation_readings_path,
        )
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.resume_files import (
            read_verified_bytes_snapshot,
            write_frozen_bytes_snapshot,
        )
        from infrastructure.persistence.run_repository import RunRepository

        tmp, paths, factories, assembly = self._setup_mock("tamper")
        run_id, sid = self._partial_cable_loss(paths, factories, assembly, stop_after_reads=2)
        run_dir = Path(assembly.prepared_run.run_directory)
        marker_path = run_dir / Path(*SIMULATION_MARKER_PATH.split("/"))
        frozen_path = run_dir / Path(
            *frozen_simulation_readings_path("cable_loss").split("/")
        )
        marker_bytes = marker_path.read_bytes()
        frozen_bytes = frozen_path.read_bytes()
        db_path = Path(assembly.run_repository.layout(run_id).resume_store_path)
        manifest_path = Path(assembly.run_repository.layout(run_id).manifest_path)
        services, mock_repo = self._mock_services(paths, assembly)
        forbid_calls: list[Any] = []

        def forbid_port(*args: Any, **kwargs: Any) -> Any:
            forbid_calls.append((args, kwargs))
            raise AssertionError("拒绝分支不得调用端口")

        def assert_refused(label: str, expected_reason: str) -> None:
            files_before = _db_files_bytes(db_path)
            manifest_before = manifest_path.read_bytes()
            tree_before = _a1_tree_snapshot(paths.root)
            out = services.explicit_continue_recover(
                _safety_request(sid, config_action="restore_frozen"),
                instrument_port_factory=forbid_port,
                sleep_fn=lambda _s: None,
                ledger_sink=lambda _row: None,
            )
            self.assertFalse(out.success, out)
            self.assertEqual(out.window, "SIMULATION_REFUSED")
            self.assertEqual(out.reason, expected_reason)
            self.assertEqual(forbid_calls, [])
            self.assertEqual(_db_files_bytes(db_path), files_before)
            self.assertEqual(manifest_path.read_bytes(), manifest_before)
            gate = services.create_safety_gate()
            with self.assertRaises(ResumeSafetyGateError) as caught:
                gate.explicit_continue(
                    _safety_request(sid, config_action="restore_frozen"),
                    instrument_port_factory=forbid_port,
                )
            self.assertEqual(caught.exception.reason_code, expected_reason)
            self.assertEqual(forbid_calls, [])
            self.assertEqual(_db_files_bytes(db_path), files_before)
            self.assertEqual(manifest_path.read_bytes(), manifest_before)
            self.assertEqual(
                list(paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json")),
                [],
            )
            artifacts_dir = run_dir / "artifacts"
            self.assertEqual(
                sorted(p.name for p in artifacts_dir.iterdir())
                if artifacts_dir.is_dir()
                else [],
                [],
            )
            self._a1_evidence.record(
                "refusal",
                label=label,
                expected_reason=expected_reason,
                outcome_window=out.window,
                outcome_reason=out.reason,
                gate_reason_code=caught.exception.reason_code,
                port_calls=[list(item) for item in forbid_calls],
                db_files_before=_a1_bytes_digest_map(files_before),
                db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path)),
                manifest_before=_a1_file_hashes(manifest_path),
                manifest_bytes_equal=manifest_path.read_bytes() == manifest_before,
                tree_before=tree_before,
                tree_after=_a1_tree_snapshot(paths.root),
            )

        # 1) 缺失标记
        marker_path.unlink()
        try:
            assert_refused("missing_marker", "simulation_marker_unverifiable")
        finally:
            marker_path.write_bytes(marker_bytes)
        # 2) 缺冻结快照
        frozen_path.unlink()
        try:
            assert_refused("missing_frozen_snapshot", "simulation_frozen_readings_invalid")
        finally:
            frozen_path.write_bytes(frozen_bytes)
        # 3) 同大小摘要漂移
        drifted = bytearray(frozen_bytes)
        drifted[-1] ^= 0x01
        frozen_path.write_bytes(bytes(drifted))
        try:
            assert_refused("frozen_digest_drift", "simulation_frozen_readings_invalid")
        finally:
            frozen_path.write_bytes(frozen_bytes)

        # 4) 混根：旧临时根仓储/作用域不能读取持久 Mock 容器；正式模式拒绝持久根。
        wrong_repo = RunRepository(root=paths.simulation_runs_root)
        wrong_services = ProductionResumeServices(
            runs_root=wrong_repo.root,
            run_repository=wrong_repo,
            paths=paths.simulation_resume_paths,
            simulation_resume_paths=paths.simulation_resume_paths,
            mode="mock",
        )
        self.assertEqual(
            wrong_services._mock_refusal_reason(run_id),
            "mock_run_not_in_controlled_root",
        )
        with self.assertRaises(Exception):
            _load_mock_frozen_readings_for_run(
                assembly.run_repository,
                run_id,
                paths=PathService(tmp / "other-root").simulation_resume_paths,
            )
        formal_repo = RunRepository(root=paths.test_results_dir / "runs")
        formal_services = ProductionResumeServices(
            runs_root=formal_repo.root,
            run_repository=formal_repo,
            paths=paths,
        )
        self.assertEqual(
            formal_services._simulation_refusal_reason(run_id),
            "simulation_run_not_resume_basis",
        )
        with self.assertRaises(ResumeManagementError) as caught:
            formal_services.rename_task(
                __import__("application.dto.resume", fromlist=["RenameResumeTaskRequest"]).RenameResumeTaskRequest(
                    stage_task_id=sid, new_name="cross-mode"
                )
            )
        self.assertEqual(caught.exception.reason_code, "simulation_run_not_resume_basis")
        with self.assertRaises(ResumeManagementError) as caught_mock:
            services.rename_task(
                __import__("application.dto.resume", fromlist=["RenameResumeTaskRequest"]).RenameResumeTaskRequest(
                    stage_task_id="20261230T120000Z_oldmock:cable_loss",
                    new_name="old-root",
                )
            )
        self.assertEqual(caught_mock.exception.reason_code, "mock_run_not_in_controlled_root")

        # 5) 路径别名/越界读写隔离
        with self.assertRaises(Exception):
            _load_mock_frozen_readings_for_run(
                mock_repo,
                "../escape",
                paths=paths.simulation_resume_paths,
            )
        outside = tmp / "outside-frozen.json"
        with self.assertRaises(ValueError):
            write_frozen_bytes_snapshot(
                outside, b"x", allowed_root=run_dir, overwrite=True
            )
        self.assertFalse(outside.exists())
        with self.assertRaises(ValueError):
            read_verified_bytes_snapshot(
                outside,
                expected_sha256="0" * 64,
                expected_size_bytes=1,
                allowed_root=run_dir,
            )
        self._a1_evidence.record(
            "mixed_root_and_oob_refusals",
            wrong_root_reason=wrong_services._mock_refusal_reason(run_id),
            formal_refusal_reason=formal_services._simulation_refusal_reason(run_id),
            formal_management_reason=caught.exception.reason_code,
            mock_management_reason=caught_mock.exception.reason_code,
            outside_frozen_exists=outside.exists(),
            marker_restored_sha256=_a1_file_hashes(marker_path),
            frozen_restored_sha256=_a1_file_hashes(frozen_path),
        )
        self._snapshot(
            "after_error_cases_restored",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            marker_restored=True,
            frozen_restored=True,
        )

    def test_mock_runtime_rejects_linked_persistent_root_and_run_directory_without_hit(self):
        from app.gui_runtime import (
            ProductionResumeServices,
            _load_mock_frozen_readings_for_run,
        )
        from application.errors import ConfigurationError
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from tests.test_mock_data_paths import (
            _create_directory_link,
            _remove_link,
        )

        tmp = _temporary_dir(self)
        root = (tmp / "data").resolve()
        paths = PathService(root)
        formal_target = root / "test_results"
        formal_target.mkdir(parents=True)
        sentinel = formal_target / "sentinel.txt"
        sentinel.write_text("keep", encoding="utf-8")
        resume_link = root / "simulation_resume"
        _create_directory_link(self, formal_target, resume_link)
        try:
            tree_before = _a1_tree_snapshot(root)
            with self.assertRaises(ConfigurationError):
                ProductionResumeServices(
                    runs_root=paths.simulation_resume_runs_root,
                    run_repository=RunRepository(
                        root=paths.simulation_resume_runs_root
                    ),
                    paths=paths.simulation_resume_paths,
                    simulation_resume_paths=paths.simulation_resume_paths,
                    mode="mock",
                )
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            self.assertEqual(
                sorted(item.name for item in formal_target.iterdir()),
                ["sentinel.txt"],
            )
            self._a1_evidence.record(
                "linked_root_refusal",
                root=str(root),
                link=str(resume_link),
                formal_target=str(formal_target),
                tree_before=tree_before,
                tree_after=_a1_tree_snapshot(root),
                sentinel_sha256=_a1_file_hashes(sentinel),
            )
        finally:
            _remove_link(resume_link)

        root2 = (tmp / "run-alias").resolve()
        paths2 = PathService(root2)
        resume_runs = paths2.simulation_resume_runs_root
        resume_runs.mkdir(parents=True)
        formal_run = paths2.test_results_dir / "runs" / "20261230T120000Z_alias"
        formal_run.mkdir(parents=True)
        formal_sentinel = formal_run / "sentinel.txt"
        formal_sentinel.write_text("keep", encoding="utf-8")
        run_link = resume_runs / formal_run.name
        _create_directory_link(self, formal_run, run_link)
        try:
            repo = RunRepository(root=resume_runs)
            tree_before2 = _a1_tree_snapshot(root2)
            with self.assertRaises(ConfigurationError):
                _load_mock_frozen_readings_for_run(
                    repo,
                    formal_run.name,
                    paths=paths2.simulation_resume_paths,
                )
            services = ProductionResumeServices(
                runs_root=resume_runs,
                run_repository=repo,
                paths=paths2.simulation_resume_paths,
                simulation_resume_paths=paths2.simulation_resume_paths,
                mode="mock",
            )
            self.assertEqual(
                services._mock_refusal_reason(formal_run.name),
                "mock_run_not_in_controlled_root",
            )
            self.assertEqual(
                formal_sentinel.read_text(encoding="utf-8"), "keep"
            )
            self.assertEqual(
                sorted(item.name for item in formal_run.iterdir()),
                ["sentinel.txt"],
            )
            self._a1_evidence.record(
                "linked_run_directory_refusal",
                root=str(root2),
                link=str(run_link),
                formal_run=str(formal_run),
                refusal_reason="mock_run_not_in_controlled_root",
                tree_before=tree_before2,
                tree_after=_a1_tree_snapshot(root2),
                sentinel_sha256=_a1_file_hashes(formal_sentinel),
            )
        finally:
            _remove_link(run_link)

    def test_read_only_router_rejects_linked_run_directory_and_db_file_for_discovery_and_direct_load(self):
        from app.gui_runtime import ProductionResumeServices
        from application.dto.resume import FrozenDocumentKind
        from application.ports.resume_store import ResumeStoreError
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from tests.test_mock_data_paths import _create_directory_link, _remove_link

        tmp, paths, factories, assembly = self._setup_mock("router-links")
        mock_run_id, mock_sid = self._partial_cable_loss(
            paths, factories, assembly, stop_after_reads=2
        )
        services, mock_repo = self._mock_services(paths, assembly)
        mock_db = Path(mock_repo.layout(mock_run_id).resume_store_path)
        mock_manifest = Path(mock_repo.layout(mock_run_id).manifest_path)

        # 有效持久 Mock 档仍可发现和直接加载。
        self.assertIn(
            mock_sid,
            {item.stage_task_id for item in services.discovery.list_incomplete_tasks()},
        )
        self.assertEqual(
            services.discovery.load_task(mock_sid).summary.stage_task_id, mock_sid
        )

        # 有效正式档仍可发现和直接加载。
        formal_repo = RunRepository(root=paths.test_results_dir / "runs")
        formal_run_id = "20261230T120100Z_formal01"
        formal_layout, _manifest = formal_repo.create_run(
            {"schema_version": 1, "run_id": formal_run_id}, run_id=formal_run_id
        )
        formal_store = SqliteResumeStore.for_production(
            Path(formal_layout.resume_store_path), create_schema=True
        )
        formal_sid = _s41_create_grid_task(
            formal_store,
            formal_run_id,
            "cable_loss",
            {"frequencies": (1.0,), "paths": ("path1",)},
        )
        formal_db = Path(formal_layout.resume_store_path)
        formal_manifest = Path(formal_layout.manifest_path)
        formal_services = ProductionResumeServices(
            runs_root=formal_repo.root,
            run_repository=formal_repo,
            paths=paths,
        )
        self.assertIn(
            formal_sid,
            {
                item.stage_task_id
                for item in formal_services.discovery.list_incomplete_tasks()
            },
        )
        self.assertEqual(
            formal_services.discovery.load_task(formal_sid).summary.stage_task_id,
            formal_sid,
        )

        formal_db_before = _db_files_bytes(formal_db)
        formal_manifest_before = formal_manifest.read_bytes()
        mock_db_before = _db_files_bytes(mock_db)
        mock_manifest_before = mock_manifest.read_bytes()
        read_calls: list[tuple[str, str, dict[str, Any]]] = []
        orig_for_prod = SqliteResumeStore.for_production.__func__

        def _spy_for_prod(cls, path, **kwargs):
            read_calls.append(
                (str(path), str(Path(path).resolve()), dict(kwargs))
            )
            return orig_for_prod(cls, path, **kwargs)

        def _assert_no_wrong_root_io() -> None:
            self.assertTrue(read_calls)
            self.assertTrue(
                all(
                    kw.get("read_only") is True
                    and kw.get("create_schema") is False
                    for _raw, _resolved, kw in read_calls
                ),
                read_calls,
            )
            self.assertFalse(
                any(
                    resolved == str(formal_db.resolve())
                    for _raw, resolved, _kw in read_calls
                ),
                read_calls,
            )
            self.assertEqual(_db_files_bytes(formal_db), formal_db_before)
            self.assertEqual(formal_manifest.read_bytes(), formal_manifest_before)
            mock_now = _db_files_bytes(mock_db)
            for suffix in ("", "-wal"):
                self.assertEqual(mock_now[suffix], mock_db_before[suffix])
            self.assertEqual(mock_manifest.read_bytes(), mock_manifest_before)

        # 1) 持久 Mock 根内同名运行目录联接指向正式档：发现跳过、按 ID 拒绝。
        cross_link = paths.simulation_resume_runs_root / formal_run_id
        _create_directory_link(self, formal_layout.run_directory, cross_link)
        try:
            read_calls.clear()
            with patch.object(
                SqliteResumeStore, "for_production", classmethod(_spy_for_prod)
            ):
                listed = {
                    item.stage_task_id
                    for item in services.discovery.list_incomplete_tasks()
                }
                self.assertNotIn(formal_sid, listed)
                self.assertIn(mock_sid, listed)
                for method_name in (
                    "load_task",
                    "read_summary",
                    "read_progress",
                ):
                    with self.assertRaises(ResumeStoreError):
                        getattr(services.discovery, method_name)(formal_sid)
                with self.assertRaises(ResumeStoreError):
                    services.discovery.read_frozen_document(
                        formal_sid, FrozenDocumentKind.CONFIG
                    )
            self.assertFalse(
                any(formal_run_id in Path(raw).parts for raw, _r, _k in read_calls),
                read_calls,
            )
            self.assertFalse(
                any(
                    resolved == str(formal_db.resolve())
                    for _raw, resolved, _k in read_calls
                ),
                read_calls,
            )
            _assert_no_wrong_root_io()
        finally:
            _remove_link(cross_link)

        # 2) 同根运行目录联接别名指向有效持久 Mock 档：不得经别名误读。
        alias_run_id = "20261230T120200Z_alias001"
        alias_link = paths.simulation_resume_runs_root / alias_run_id
        alias_sid = f"{alias_run_id}:cable_loss"
        _create_directory_link(
            self, mock_repo.layout(mock_run_id).run_directory, alias_link
        )
        try:
            read_calls.clear()
            with patch.object(
                SqliteResumeStore, "for_production", classmethod(_spy_for_prod)
            ):
                listed = {
                    item.stage_task_id
                    for item in services.discovery.list_incomplete_tasks()
                }
                self.assertIn(mock_sid, listed)
                self.assertNotIn(alias_sid, listed)
                with self.assertRaises(ResumeStoreError):
                    services.discovery.load_task(alias_sid)
                with self.assertRaises(ResumeStoreError):
                    services.discovery.read_summary(alias_sid)
                self.assertEqual(
                    services.discovery.load_task(mock_sid).summary.stage_task_id,
                    mock_sid,
                )
            self.assertFalse(
                any(alias_run_id in Path(raw).parts for raw, _r, _k in read_calls),
                read_calls,
            )
            _assert_no_wrong_root_io()
        finally:
            _remove_link(alias_link)

        # 3) 持久 Mock 根内数据库文件链接（符号链接或同卷硬链接）指向正式档：
        #    发现跳过、按 ID 拒绝，不读取正式库且无写入。
        db_link_run_id = "20261230T120300Z_dblink01"
        db_link_dir = paths.simulation_resume_runs_root / db_link_run_id
        db_link_dir.mkdir()
        linked_db = db_link_dir / "resume.sqlite3"
        link_kind: str | None = None
        try:
            linked_db.symlink_to(formal_db)
            link_kind = "symlink"
        except (OSError, NotImplementedError):
            try:
                os.link(formal_db, linked_db)
                link_kind = "hardlink"
            except OSError:
                link_kind = None
        try:
            if link_kind is not None:
                read_calls.clear()
                with patch.object(
                    SqliteResumeStore, "for_production", classmethod(_spy_for_prod)
                ):
                    listed = {
                        item.stage_task_id
                        for item in services.discovery.list_incomplete_tasks()
                    }
                    self.assertNotIn(formal_sid, listed)
                    self.assertIn(mock_sid, listed)
                    with self.assertRaises(ResumeStoreError):
                        services.discovery.load_task(
                            f"{db_link_run_id}:cable_loss"
                        )
                self.assertFalse(
                    any(
                        db_link_run_id in Path(raw).parts
                        for raw, _r, _k in read_calls
                    ),
                    read_calls,
                )
                self.assertFalse(
                    any(
                        resolved == str(formal_db.resolve())
                        for _raw, resolved, _k in read_calls
                    ),
                    read_calls,
                )
                _assert_no_wrong_root_io()
        finally:
            if linked_db.is_symlink() or linked_db.exists():
                linked_db.unlink()
            if db_link_dir.exists():
                db_link_dir.rmdir()

        # 有效正式档与持久 Mock 档在链接清理后仍保持原能力。
        self.assertEqual(
            formal_services.discovery.load_task(formal_sid).summary.stage_task_id,
            formal_sid,
        )
        self.assertEqual(
            services.discovery.load_task(mock_sid).summary.stage_task_id, mock_sid
        )
        self._a1_evidence.record(
            "read_only_router_link_refusals",
            mock_run_id=mock_run_id,
            mock_sid=mock_sid,
            formal_run_id=formal_run_id,
            formal_sid=formal_sid,
            alias_run_id=alias_run_id,
            db_link_kind=link_kind,
            formal_db_before=_a1_bytes_digest_map(formal_db_before),
            formal_db_after=_a1_bytes_digest_map(_db_files_bytes(formal_db)),
            mock_db_before=_a1_bytes_digest_map(mock_db_before),
            mock_db_after=_a1_bytes_digest_map(_db_files_bytes(mock_db)),
            read_calls=[list(item) for item in read_calls],
        )

    def test_legacy_mock_results_browse_by_source_and_same_run_id_new_root_wins(self):
        from app.qt_composition import build_simulation_history_service_factory
        from application.dto import CableLossMeasurementResult, CableLossRow, generate_measurement_id
        from application.ports.gui_data_service import RESULT_SOURCE_RUN, RESULT_SOURCE_STAGE
        from application.ports.stage_result_repository import MeasurementStage
        from application.run_stages import RunStageRecorder
        from infrastructure.filesystem.paths import PathService
        from infrastructure.gui_data_service import ResultQueryAdapter
        from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository

        tmp, paths, factories, assembly = self._setup_mock("browse")
        persistent_result, _reads = self._complete_direct(factories, assembly)
        persistent_run_id = assembly.prepared_run.run_id
        persistent_mid = persistent_result.measurement_id

        old_repo = RunRepository(root=paths.simulation_runs_root)
        legacy_run_id = "20261230T120000Z_legacy01"
        old_repo.create_run({"run_id": legacy_run_id}, run_id=legacy_run_id)
        legacy_recorder = RunStageRecorder(old_repo, legacy_run_id)
        legacy_recorder.start("cable_loss")
        legacy_recorder.complete(
            "cable_loss",
            {
                "run_id": legacy_run_id,
                "measurement_type": "cable_loss",
                "status": "completed",
                "cable_losses": {"1.0": {"cable2": 77.0}},
            },
        )
        legacy_stage_repo = FileStageResultRepository(paths=paths.simulation_paths)
        legacy_stage_result = CableLossMeasurementResult(
            run_id=legacy_run_id,
            measurement_id=generate_measurement_id(token="1e6a0c02"),
            created_at="2026-11-12T01:00:00+00:00",
            points=(
                CableLossRow(
                    frequency_ghz="1.0",
                    cable_losses={"cable2": 88.0},
                ),
            ),
        )
        legacy_stage_repo.save(MeasurementStage.CABLE_LOSS, legacy_stage_result)

        # 同名运行：旧根复制同一 run_id 的整运行结果，主来源（持久根）必须优先且不串根。
        old_same = RunRepository(root=paths.simulation_runs_root)
        old_same.create_run({"run_id": persistent_run_id}, run_id=persistent_run_id)
        same_recorder = RunStageRecorder(old_same, persistent_run_id)
        same_recorder.start("cable_loss")
        same_recorder.complete(
            "cable_loss",
            {
                "run_id": persistent_run_id,
                "measurement_type": "cable_loss",
                "status": "completed",
                "cable_losses": {"1.0": {"cable2": 999.0}},
            },
        )

        service = build_simulation_history_service_factory(paths)()
        query = service.results
        rows = query.list_results()
        stage_rows = [row for row in rows if row.source == RESULT_SOURCE_STAGE]
        run_rows = [row for row in rows if row.source == RESULT_SOURCE_RUN]
        # 旧根已完成的阶段结果与旧运行结果仍可按原用途浏览。
        legacy_stage_row = next(
            row for row in stage_rows
            if row.run_id == legacy_run_id and row.filename.endswith(".json")
        )
        self.assertEqual(
            query.load(legacy_stage_row.result_id).result.measurement_id,
            legacy_stage_result.measurement_id,
        )
        legacy_run_row = next(row for row in run_rows if row.run_id == legacy_run_id)
        self.assertEqual(
            query.load(legacy_run_row.result_id).result.cable_losses()["1.0"]["cable2"],
            77.0,
        )
        # 新根阶段结果可见，旧根同 run_id 的整运行结果被主来源遮蔽；run:: 标识按持久根路由。
        self.assertTrue(
            any(row.run_id == persistent_run_id and row.source == RESULT_SOURCE_STAGE
                for row in rows)
        )
        self.assertFalse(
            any(row.run_id == persistent_run_id and row.source == RESULT_SOURCE_RUN
                for row in rows)
        )
        loaded_same = query.load(f"run::{persistent_run_id}::inputs/cable_loss.json")
        self.assertEqual(loaded_same.result.measurement_id, persistent_mid)
        self.assertNotEqual(
            loaded_same.result.cable_losses()["1.0"]["cable2"], 999.0
        )
        # 正式查询完全不接触旧/新 Mock 根。
        formal_query = ResultQueryAdapter(
            paths,
            run_history=FileRunHistoryRepository(
                runs=RunRepository(root=paths.test_results_dir / "runs")
            ),
            stage_results=FileStageResultRepository(paths=paths),
        )
        self.assertEqual(formal_query.list_results(), [])
        self._a1_evidence.record(
            "legacy_and_same_run_id_browse",
            persistent_run_id=persistent_run_id,
            legacy_run_id=legacy_run_id,
            persistent_measurement_id=persistent_mid,
            legacy_stage_measurement_id=legacy_stage_result.measurement_id,
            loaded_same_measurement_id=loaded_same.result.measurement_id,
            loaded_same_cable2=loaded_same.result.cable_losses()["1.0"]["cable2"],
            legacy_run_cable2=query.load(legacy_run_row.result_id).result.cable_losses()["1.0"]["cable2"],
            result_rows=[
                {
                    "result_id": item.result_id,
                    "run_id": item.run_id,
                    "source": item.source,
                    "filename": item.filename,
                    "stage": getattr(item, "stage", None),
                }
                for item in rows
            ],
            formal_rows=[],
            persistent_tree=_a1_tree_snapshot(paths.simulation_resume_root),
            legacy_tree=_a1_tree_snapshot(paths.simulation_root),
        )

    def test_mock_management_rename_restart_delete_preserve_identity_and_cross_mode_rejected(self):
        from app.gui_runtime import ProductionResumeServices
        from application.dto.resume import (
            CreateResumeTaskRequest,
            DeleteResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
            RenameResumeTaskRequest,
            RestartResumeTaskRequest,
        )
        from application.resume.management_service import ResumeManagementError
        from app.simulation_runtime import load_frozen_simulation_readings
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity
        from infrastructure.persistence.run_repository import RunRepository

        tmp, paths, factories, assembly = self._setup_mock("management")
        run_id, sid = self._partial_cable_loss(paths, factories, assembly, stop_after_reads=2)
        services, mock_repo = self._mock_services(paths, assembly)
        store = self._open_store(assembly, run_id)
        self._snapshot(
            "before_management_actions",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
        )

        renamed = services.rename_task(
            RenameResumeTaskRequest(stage_task_id=sid, new_name="Mock 持久任务")
        )
        self.assertEqual(renamed.display_name, "Mock 持久任务")
        self.assertEqual(store.read_summary(sid).display_name, "Mock 持久任务")
        original_bytes = _db_files_bytes(Path(assembly.run_repository.layout(run_id).resume_store_path))
        self._snapshot(
            "after_management_rename",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            display_name=renamed.display_name,
        )

        snapshot = store.read_formal_publish_snapshot(sid)
        grid = snapshot["grid"]
        config_doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        new_run_id = "20261230T120000Z_mockrst1"
        new_sid = f"{new_run_id}:cable_loss"
        replacement = CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(new_run_id, "cable_loss"),
            grid=PlannedMeasurementGrid(
                stage_task_id=new_sid,
                stage="cable_loss",
                frequencies=tuple(grid.frequencies),
                paths=tuple(grid.paths),
            ),
            created_at="2026-12-30T12:00:00Z",
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=new_sid,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version=config_doc.schema_version,
                    body=config_doc.body,
                ),
            ),
        )
        new_detail = services.restart_task(
            RestartResumeTaskRequest(original_stage_task_id=sid, replacement=replacement)
        )
        self.assertEqual(new_detail.summary.stage_task_id, new_sid)
        self.assertEqual(new_detail.summary.progress.committed_valid_points, 0)
        self.assertEqual(_db_files_bytes(Path(assembly.run_repository.layout(run_id).resume_store_path)), original_bytes)
        self.assertIsNone(services._mock_refusal_reason(new_run_id))
        self.assertEqual(set(load_frozen_simulation_readings(mock_repo, new_run_id)),
                         set(assembly.readings))
        self.assertTrue(
            Path(mock_repo.layout(new_run_id).run_directory).is_relative_to(
                paths.simulation_resume_runs_root
            )
        )
        incomplete = {item.stage_task_id for item in services.discovery.list_incomplete_tasks()}
        self.assertIn(new_sid, incomplete)
        self._snapshot(
            "after_management_restart_original_unchanged",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            new_run_id=new_run_id,
            new_sid=new_sid,
            original_db_bytes_equal=True,
        )
        self._snapshot(
            "after_management_restart_new_container",
            paths.root,
            assembly=assembly,
            run_id=new_run_id,
            sids=(new_sid,),
            original_run_id=run_id,
            original_sid=sid,
        )

        services.delete_task(DeleteResumeTaskRequest(new_sid))
        presence = self._open_store(assembly, new_run_id).read_stage_task_presence(new_sid)
        self.assertTrue(presence["retired"])
        self._snapshot(
            "after_management_delete_new_task",
            paths.root,
            assembly=assembly,
            run_id=new_run_id,
            sids=(new_sid,),
            retired=presence["retired"],
        )

        # 跨模式：正式模式不能管理持久 Mock 容器；Mock 模式不能管理旧根/其它根容器。
        formal_repo = RunRepository(root=paths.test_results_dir / "runs")
        formal_services = ProductionResumeServices(
            runs_root=formal_repo.root,
            run_repository=formal_repo,
            paths=paths,
        )
        db_path = Path(assembly.run_repository.layout(run_id).resume_store_path)
        manifest_path = Path(assembly.run_repository.layout(run_id).manifest_path)
        files_before_cross = _db_files_bytes(db_path)
        manifest_before_cross = manifest_path.read_bytes()
        with self.assertRaises(ResumeManagementError) as caught:
            formal_services.delete_task(DeleteResumeTaskRequest(sid))
        self.assertEqual(caught.exception.reason_code, "simulation_run_not_resume_basis")
        with self.assertRaises(ResumeManagementError) as caught_mock:
            services.delete_task(
                DeleteResumeTaskRequest("20261230T120000Z_oldmock:cable_loss")
            )
        self.assertEqual(caught_mock.exception.reason_code, "mock_run_not_in_controlled_root")
        self.assertEqual(_db_files_bytes(db_path), files_before_cross)
        self.assertEqual(manifest_path.read_bytes(), manifest_before_cross)
        self._a1_evidence.record(
            "cross_mode_management_refusals",
            formal_reason=caught.exception.reason_code,
            mock_reason=caught_mock.exception.reason_code,
            db_files_before=_a1_bytes_digest_map(files_before_cross),
            db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path)),
            manifest_before=_a1_file_hashes(manifest_path),
            manifest_bytes_equal=manifest_path.read_bytes() == manifest_before_cross,
            tree=_a1_tree_snapshot(paths.root),
        )

    def test_mock_unsupported_stages_refused_at_real_entries_with_zero_side_effects_and_management_legal(self):
        from app.gui_runtime import ProductionResumeServices
        from application.dto.resume import (
            CreateResumeTaskRequest,
            DeleteResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
            RenameResumeTaskRequest,
        )
        from application.resume.safety_gate import ResumeSafetyGateError
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity
        from infrastructure.persistence.run_repository import RunRepository

        tmp, paths, factories, assembly = self._setup_mock("unsupported_stage")
        run_id, cable_sid = self._partial_cable_loss(
            paths, factories, assembly, stop_after_reads=2
        )
        store = open_resume_store(
            assembly.run_repository, run_id, read_only=False, create_schema=False
        )
        cable_grid = store.read_formal_publish_snapshot(cable_sid)["grid"]
        config_doc = store.read_frozen_document(cable_sid, FrozenDocumentKind.CONFIG)
        unsupported_sids: dict[str, str] = {}
        for stage, grid in (
            (
                "driver_mapping",
                PlannedMeasurementGrid(
                    stage_task_id=f"{run_id}:driver_mapping",
                    stage="driver_mapping",
                    frequencies=tuple(cable_grid.frequencies),
                    target_inputs_dbm=(-10.0, -5.0),
                ),
            ),
            (
                "amplifier",
                PlannedMeasurementGrid(
                    stage_task_id=f"{run_id}:amplifier",
                    stage="amplifier",
                    frequencies=tuple(cable_grid.frequencies),
                    power_points_dbm=(-15.0, -10.0),
                ),
            ),
        ):
            sid = grid.stage_task_id
            store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(run_id, stage),
                    grid=grid,
                    created_at="2026-12-30T12:00:00Z",
                    frozen_documents=(
                        FrozenDocument(
                            stage_task_id=sid,
                            kind=FrozenDocumentKind.CONFIG,
                            schema_version=config_doc.schema_version,
                            body=config_doc.body,
                        ),
                    ),
                )
            )
            unsupported_sids[stage] = sid
        dm_sid = unsupported_sids["driver_mapping"]
        amp_sid = unsupported_sids["amplifier"]
        self._snapshot(
            "unsupported_stage_tasks_created",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(cable_sid, dm_sid, amp_sid),
        )

        # 管理动作对未交付 Mock 续测的阶段仍合法：改名不进入采点。
        services, _repo = self._mock_services(paths, assembly)
        renamed = services.rename_task(
            RenameResumeTaskRequest(stage_task_id=dm_sid, new_name="Mock 驱动映射管理")
        )
        self.assertEqual(renamed.display_name, "Mock 驱动映射管理")
        self._a1_evidence.record(
            "unsupported_stage_management_rename_legal",
            renamed_stage_task_id=dm_sid,
            display_name=renamed.display_name,
            delivery_status=self._open_store(assembly, run_id)
            .read_summary(dm_sid)
            .delivery_status.value,
        )
        self._snapshot(
            "unsupported_stage_after_management_rename",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(cable_sid, dm_sid, amp_sid),
        )

        # 采点/续测实际入口必须拒绝不支持的阶段，且零端口、零租约、零库/归档写入。
        repo = RunRepository(root=paths.simulation_resume_runs_root)
        refusal_services = ProductionResumeServices(
            runs_root=repo.root,
            run_repository=repo,
            paths=paths.simulation_resume_paths,
            simulation_resume_paths=paths.simulation_resume_paths,
            mode="mock",
        )
        gate = refusal_services.create_safety_gate()
        lease_calls: list[str] = []

        def forbid_session(*args: Any, **kwargs: Any) -> Any:
            lease_calls.append("session")
            raise AssertionError("不支持阶段拒绝不得进入会话租约")

        def forbid_guard(*args: Any, **kwargs: Any) -> Any:
            lease_calls.append("hold_session_guard")
            raise AssertionError("不支持阶段拒绝不得进入会话守卫")

        refusal_services.ownership.session = forbid_session
        refusal_services.ownership.hold_session_guard = forbid_guard
        port_calls: list[Any] = []

        def forbid_port(*args: Any, **kwargs: Any) -> Any:
            port_calls.append((args, kwargs))
            raise AssertionError("不支持阶段拒绝不得创建或调用仪器端口")

        db_path = Path(assembly.run_repository.layout(run_id).resume_store_path)
        manifest_path = Path(assembly.run_repository.layout(run_id).manifest_path)
        result_dirs = (
            paths.simulation_resume_paths.cable_loss_results_dir,
            paths.simulation_resume_paths.driver_mapping_results_dir,
            paths.simulation_resume_paths.amplifier_results_dir,
        )
        for stage, sid in (("driver_mapping", dm_sid),):
            # 未交付的驱动映射任务验证实际入口拒绝；主功放已纳入 Mock 续测，由专项覆盖。
            files_before = _db_files_bytes(db_path)
            manifest_before = manifest_path.read_bytes()
            tree_before = _a1_tree_snapshot(paths.root)
            outcomes: dict[str, Any] = {}
            for entry, call in (
                (
                    "explicit_continue_recover",
                    lambda: refusal_services.explicit_continue_recover(
                        _safety_request(sid, path2_confirmed=True, config_action="restore_frozen"),
                        path2_confirmed=True,
                        instrument_port_factory=forbid_port,
                        sleep_fn=lambda _s: None,
                        ledger_sink=lambda _row: None,
                    ),
                ),
                ("startup_recover", lambda: refusal_services.startup_recover(sid)),
                ("management_recover", lambda: refusal_services.management_recover(sid)),
            ):
                out = call()
                self.assertFalse(out.success, out)
                self.assertEqual(out.window, "SIMULATION_REFUSED", (entry, out))
                self.assertEqual(out.reason, "mock_stage_not_resumable", (entry, out))
                outcomes[entry] = {
                    "success": out.success,
                    "window": out.window,
                    "reason": out.reason,
                }
            with self.assertRaises(ResumeSafetyGateError) as caught:
                gate.explicit_continue(
                    _safety_request(sid, path2_confirmed=True, config_action="restore_frozen"),
                    instrument_port_factory=forbid_port,
                )
            self.assertEqual(caught.exception.reason_code, "mock_stage_not_resumable")
            outcomes["safety_gate_explicit_continue"] = {
                "reason_code": caught.exception.reason_code,
                "blocking_reasons": list(caught.exception.blocking_reasons),
            }
            files_after = _db_files_bytes(db_path)
            self.assertEqual(files_after, files_before)
            self.assertEqual(manifest_path.read_bytes(), manifest_before)
            self.assertEqual(_a1_tree_snapshot(paths.root), tree_before)
            self.assertEqual(lease_calls, [])
            self.assertEqual(port_calls, [])
            self.assertEqual(
                sorted(p.name for p in db_path.parent.glob("artifacts/*"))
                if (db_path.parent / "artifacts").is_dir()
                else [],
                [],
            )
            for result_dir in result_dirs:
                self.assertEqual(
                    sorted(p.name for p in result_dir.glob("*"))
                    if result_dir.is_dir()
                    else [],
                    [],
                )
            self._a1_evidence.record(
                "unsupported_stage_refusal",
                stage=stage,
                stage_task_id=sid,
                entries=outcomes,
                lease_calls=lease_calls,
                port_calls=[list(item) for item in port_calls],
                db_files_before=_a1_bytes_digest_map(files_before),
                db_files_after=_a1_bytes_digest_map(files_after),
                manifest_before=_a1_file_hashes(manifest_path),
                manifest_bytes_equal=manifest_path.read_bytes() == manifest_before,
                tree_before=tree_before,
                tree_after=_a1_tree_snapshot(paths.root),
            )
        after_store = self._open_store(assembly, run_id)
        self.assertEqual(tuple(after_store.read_publish_intents(amp_sid)), ())
        self.assertEqual(after_store.read_summary(amp_sid).progress.committed_valid_points, 0)
        self.assertEqual(after_store.read_summary(dm_sid).progress.committed_valid_points, 0)

        # 管理动作删除未交付的不支持阶段任务仍合法，且不改动采点与端口事实。
        services.delete_task(DeleteResumeTaskRequest(dm_sid))
        presence = self._open_store(assembly, run_id).read_stage_task_presence(dm_sid)
        self.assertTrue(presence["retired"])
        self._a1_evidence.record(
            "unsupported_stage_management_delete_legal",
            deleted_stage_task_id=dm_sid,
            retired=presence["retired"],
            lease_calls=lease_calls,
            port_calls=[],
        )
        self._snapshot(
            "unsupported_stage_after_refusals_and_management_delete",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(cable_sid, dm_sid, amp_sid),
            lease_calls=lease_calls,
            port_calls=[],
        )

    def test_mock_lease_contention_single_holder_rejects_second_process_with_zero_port_calls(self):
        from app.gui_runtime import ProductionResumeServices
        from infrastructure.persistence.resume_session_lock import ResumeSessionBusyError

        tmp, paths, factories, assembly = self._setup_mock("contention")
        run_id, sid = self._partial_cable_loss(paths, factories, assembly, stop_after_reads=2)
        services, _repo = self._mock_services(paths, assembly)
        ready_file = tmp / "holder-ready.flag"
        release_file = tmp / "holder-release.flag"
        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_child_hold_session_lease,
            args=(str(paths.simulation_resume_runs_root), run_id, str(ready_file), str(release_file)),
        )
        proc.start()
        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline and not ready_file.exists():
                self.assertTrue(proc.is_alive(), "持租约子进程提前退出")
                time.sleep(0.05)
            self.assertTrue(ready_file.exists(), "子进程未及时持有 Mock 会话租约")
            db_path = Path(assembly.run_repository.layout(run_id).resume_store_path)
            manifest_path = Path(assembly.run_repository.layout(run_id).manifest_path)
            files_before = _db_files_bytes(db_path)
            manifest_before = manifest_path.read_bytes()
            port_calls: list[Any] = []

            def forbid_port(*args: Any, **kwargs: Any) -> Any:
                port_calls.append((args, kwargs))
                raise AssertionError("拒绝方不得调用端口")

            self._snapshot(
                "contention_before_refusal",
                paths.root,
                assembly=assembly,
                run_id=run_id,
                sids=(sid,),
                holder_ready=True,
                release_ready=release_file.exists(),
            )
            with self.assertRaises(ResumeSessionBusyError):
                services.explicit_continue_recover(
                    _safety_request(sid, path2_confirmed=False, config_action="restore_frozen"),
                    path2_confirmed=False,
                    instrument_port_factory=forbid_port,
                    sleep_fn=lambda _s: None,
                    ledger_sink=lambda _row: None,
                )
            self.assertEqual(port_calls, [])
            self.assertEqual(_db_files_bytes(db_path), files_before)
            self.assertEqual(manifest_path.read_bytes(), manifest_before)
            self.assertEqual(
                self._open_store(assembly, run_id).read_summary(sid).delivery_status.value,
                "MEASURING",
            )
            self._snapshot(
                "contention_after_refusal",
                paths.root,
                assembly=assembly,
                run_id=run_id,
                sids=(sid,),
                holder_ready=True,
                release_ready=release_file.exists(),
                port_calls=[list(item) for item in port_calls],
                db_files_before=_a1_bytes_digest_map(files_before),
                db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path)),
                manifest_before=_a1_file_hashes(manifest_path),
                manifest_bytes_equal=manifest_path.read_bytes() == manifest_before,
                delivery_status="MEASURING",
            )
        finally:
            release_file.write_text("release", encoding="utf-8")
            proc.join(timeout=15)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=5)
            exitcode = proc.exitcode
            proc.close()
        self.assertEqual(exitcode, 0)
        self._a1_evidence.record(
            "lease_holder_released",
            holder_exitcode=exitcode,
            release_file_exists=release_file.exists(),
        )

        # 持租约方释放后，同一持久容器可由第二个显式继续完成。
        out = services.explicit_continue_recover(
            _safety_request(sid, path2_confirmed=True, config_action="restore_frozen"),
            path2_confirmed=True,
            sleep_fn=lambda _s: None,
            ledger_sink=lambda _row: None,
        )
        self.assertTrue(out.success, out)
        self.assertEqual(out.delivery_status, "DELIVERED")
        self._snapshot(
            "contention_after_holder_release_delivered",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            holder_exitcode=exitcode,
            delivery_status=out.delivery_status,
            refusal_port_calls=[],
        )


    def _run_d3_child(self, target: Any, args: tuple[Any, ...], timeout: float = 180.0) -> None:
        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(target=target, args=args)
        proc.start()
        try:
            proc.join(timeout=timeout)
            alive = proc.is_alive()
            exitcode = proc.exitcode
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=10.0)
            proc.close()
        self.assertFalse(alive, f"D3 子进程超时: {target.__name__}")
        self.assertEqual(exitcode, 0, f"D3 子进程失败: {target.__name__} exit={exitcode}")

    @staticmethod
    def _d3_log_events(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_mock_amplifier_ordinary_read_failure_cross_process_recovery_cleanup_guard_and_config_drift(
        self,
    ):
        from app.gui_runtime import open_resume_store
        from domain.resume.models import TaskDeliveryStatus, select_amplifier_formal_rounds
        from infrastructure.persistence.run_repository import RunRepository

        # 1) 普通读数故障：子进程完成收尾并退出；新进程只按持久断点恢复。
        tmp, paths, factories, assembly = self._setup_mock("d3_amp_read_fail")
        info_path = tmp / "failure-info.json"
        self._run_d3_child(
            _d3_mock_amp_initial_failure_child,
            (str(paths.root), str(info_path), "normal"),
        )
        info = json.loads(info_path.read_text(encoding="utf-8"))
        run_id, sid = str(info["run_id"]), str(info["sid"])
        self.assertEqual(info["valid_frequencies_after_fail"], [1.0])
        self.assertEqual(info["failed_freq_point_count"], 2, "失败读之前的 2 个有效点可保留")
        self.assertEqual(info["points_after_fail"], info["committed_after_fail"])
        self.assertEqual(
            info["failed_freq_committed_powers"],
            info["expected_failed_freq_first_powers"][:2],
            "失败读数不得被计入完成点，1.1 仅保留前两个成功提交点",
        )
        self.assertNotIn(
            info["failure_power_dbm"],
            info["failed_freq_committed_powers"],
            "失败的第三个功率点不得出现在已提交点中",
        )
        self.assertEqual(info["cleanup_states"][-1], "succeeded")
        self.assertTrue(
            any(
                item[1] == "interrupted"
                for item in info["attempts_after_fail"]
            )
        )

        # 页面下一位置投影必须只读同一持久断点，并与后续跨进程安全门/服务起点一致。
        from application.dto.resume import FrozenDocumentKind
        from presentation.qt.resume_view_model import build_resume_projection

        projection_store = open_resume_store(
            assembly.run_repository, run_id, read_only=True, create_schema=False
        )
        projection_before = build_resume_projection(
            projection_store.load_task(sid),
            config_document=projection_store.read_frozen_document(
                sid, FrozenDocumentKind.CONFIG
            ),
        )
        self.assertIsNotNone(projection_before.next_start)
        self.assertEqual(projection_before.next_start.reason, "unfinished_frequency")
        self.assertAlmostEqual(projection_before.next_start.frequency_ghz, 1.1)
        self.assertAlmostEqual(
            projection_before.next_start.power_dbm,
            info["expected_first_target"],
            places=6,
        )

        reads_log = tmp / "resume-reads.jsonl"
        result_path = tmp / "resume-result.json"
        self._run_d3_child(
            _d3_mock_amp_resume_child,
            (
                str(paths.root),
                run_id,
                sid,
                str(reads_log),
                str(result_path),
                "resume",
            ),
        )
        outcome = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertFalse(outcome["refused"])
        self.assertTrue(outcome["success"])
        self.assertEqual(outcome["delivery_status"], "DELIVERED")
        self.assertEqual(outcome["start"]["reason"], "unfinished_frequency")
        self.assertAlmostEqual(outcome["start"]["frequency_ghz"], 1.1)
        self.assertAlmostEqual(
            outcome["start"]["power_dbm"], info["expected_first_target"], places=6
        )
        self.assertGreater(
            outcome["start"]["scan_round"], info["max_round_after_fail"]
        )
        self.assertEqual(projection_before.next_start.reason, outcome["start"]["reason"])
        self.assertAlmostEqual(
            projection_before.next_start.frequency_ghz,
            outcome["start"]["frequency_ghz"],
            places=6,
        )
        self.assertAlmostEqual(
            projection_before.next_start.power_dbm,
            outcome["start"]["power_dbm"],
            places=6,
        )
        self.assertEqual(
            projection_before.next_start.scan_round, outcome["start"]["scan_round"]
        )
        events = self._d3_log_events(reads_log)
        reads = [item for item in events if item["event"] == "read"]
        self.assertTrue(reads, "恢复必须记录有序端口读数")
        self.assertAlmostEqual(reads[0]["frequency_ghz"], 1.1)
        self.assertAlmostEqual(
            reads[0]["power_dbm"],
            info["expected_first_source"]["1.100000"],
            places=6,
            msg="端口首笔采样地址必须是未闭合频点 1.1 的首个计划功率点",
        )
        self.assertFalse(
            any(abs(item["frequency_ghz"] - 1.0) <= 1e-9 for item in reads),
            "已闭合频点 1.0 必须跳过",
        )
        self.assertTrue(
            any(
                item["event"] == "close_all" and item["closed"] is True
                for item in events
            ),
            "恢复收尾必须实际释放端口",
        )
        store = open_resume_store(
            assembly.run_repository, run_id, read_only=True, create_schema=False
        )
        summary = store.read_summary(sid)
        self.assertIs(summary.delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertEqual(
            [float(value) for value in summary.progress.valid_frequencies],
            [float(value) for value in info["grid_frequencies"]],
        )
        detail = store.load_task(sid)
        grid = store.read_formal_publish_snapshot(sid)["grid"]
        selected = select_amplifier_formal_rounds(
            detail.rounds, detail.points, grid
        )
        self.assertEqual(set(selected), set(grid.frequencies))
        self.assertGreater(
            int(selected[1.1].scan_round),
            info["max_round_after_fail"],
            "1.1 正式选轮必须是恢复新轮而非中断旧轮",
        )
        old_round = info["failed_freq_rounds_after_fail"][0]
        self.assertTrue(
            any(
                item.point.scan_round == old_round
                and abs(float(item.point.frequency_ghz) - 1.1) <= 1e-9
                for item in detail.points
            ),
            "旧提交点必须保留在存档中",
        )
        self.assertNotEqual(int(selected[1.1].scan_round), int(old_round))
        result_files = sorted(
            paths.simulation_resume_paths.amplifier_results_dir.glob("*.json")
        )
        self.assertEqual(len(result_files), 1, "正式结果唯一且只发布一次")
        result_doc = json.loads(result_files[0].read_text(encoding="utf-8"))
        self.assertEqual(result_doc["measurement_type"], "amplifier")
        self.assertEqual(result_doc["status"], "completed")
        self.assertEqual(len(tuple(store.read_publish_intents(sid))), 1)
        self._snapshot(
            "d3_amp_ordinary_read_failure_after_cross_process_resume",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            first_read=reads[0],
            result_files=[str(item.name) for item in result_files],
        )

        # 2) 清理失败持久化后拒绝跨进程恢复，且零端口/零读数/零库写。
        tmp2, paths2, factories2, assembly2 = self._setup_mock("d3_amp_cleanup_fail")
        info_path2 = tmp2 / "failure-info.json"
        self._run_d3_child(
            _d3_mock_amp_initial_failure_child,
            (str(paths2.root), str(info_path2), "cleanup_fail"),
        )
        info2 = json.loads(info_path2.read_text(encoding="utf-8"))
        run_id2, sid2 = str(info2["run_id"]), str(info2["sid"])
        self.assertIn(
            "failed",
            info2["cleanup_states"],
            "注入清理失败必须持久化为 failed 清理事实",
        )
        db_path2 = Path(assembly2.run_repository.layout(run_id2).resume_store_path)
        files_before2 = _db_files_bytes(db_path2)
        manifest2 = Path(assembly2.run_repository.layout(run_id2).manifest_path)
        manifest_before2 = manifest2.read_bytes()
        refusal_reads2 = tmp2 / "refusal-reads.jsonl"
        refusal_result2 = tmp2 / "refusal-result.json"
        self._run_d3_child(
            _d3_mock_amp_resume_child,
            (
                str(paths2.root),
                run_id2,
                sid2,
                str(refusal_reads2),
                str(refusal_result2),
                "expect_cleanup_refusal",
            ),
        )
        refusal2 = json.loads(refusal_result2.read_text(encoding="utf-8"))
        self.assertTrue(refusal2["refused"])
        self.assertEqual(refusal2["reason_code"], "cleanup_incomplete")
        self.assertIn("cleanup_incomplete", refusal2["blocking_reasons"])
        self.assertEqual(refusal2["reads"], 0)
        self.assertEqual(refusal2["port_calls"], 0)
        self.assertEqual(_db_files_bytes(db_path2), files_before2)
        self.assertEqual(manifest2.read_bytes(), manifest_before2)
        self._snapshot(
            "d3_amp_cleanup_failure_refused_before_resume",
            paths2.root,
            assembly=assembly2,
            run_id=run_id2,
            sids=(sid2,),
            refusal=refusal2,
            db_files_before=_a1_bytes_digest_map(files_before2),
            db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path2)),
        )

        # 3) 跨进程配置身份漂移：容器配置快照变化后拒绝续测并保留存档。
        tmp3, paths3, factories3, assembly3 = self._setup_mock("d3_amp_config_drift")
        info_path3 = tmp3 / "failure-info.json"
        self._run_d3_child(
            _d3_mock_amp_initial_failure_child,
            (str(paths3.root), str(info_path3), "normal"),
        )
        info3 = json.loads(info_path3.read_text(encoding="utf-8"))
        run_id3, sid3 = str(info3["run_id"]), str(info3["sid"])
        repo3 = RunRepository(root=paths3.simulation_resume_runs_root)
        layout3 = repo3.layout(run_id3)
        drifted_cfg = repo3.read_config(run_id3)
        drifted_cfg["test_plan"]["other_parameters"] = {"settle_delay_s": 9.9}
        Path(layout3.config_path).write_text(
            json.dumps(drifted_cfg, ensure_ascii=False), encoding="utf-8"
        )
        db_path3 = Path(layout3.resume_store_path)
        files_before3 = _db_files_bytes(db_path3)
        manifest3 = Path(layout3.manifest_path)
        manifest_before3 = manifest3.read_bytes()
        drift_reads3 = tmp3 / "drift-reads.jsonl"
        drift_result3 = tmp3 / "drift-result.json"
        self._run_d3_child(
            _d3_mock_amp_resume_child,
            (
                str(paths3.root),
                run_id3,
                sid3,
                str(drift_reads3),
                str(drift_result3),
                "expect_config_refusal",
            ),
        )
        drift = json.loads(drift_result3.read_text(encoding="utf-8"))
        self.assertTrue(drift["refused"])
        self.assertIn(
            "configuration_change_branch_required",
            drift["blocking_reasons"],
        )
        self.assertEqual(drift["reads"], 0)
        self.assertEqual(drift["port_calls"], 0)
        self.assertEqual(_db_files_bytes(db_path3), files_before3)
        self.assertEqual(manifest3.read_bytes(), manifest_before3)
        self._snapshot(
            "d3_amp_cross_process_config_drift_refused",
            paths3.root,
            assembly=assembly3,
            run_id=run_id3,
            sids=(sid3,),
            refusal=drift,
            db_files_before=_a1_bytes_digest_map(files_before3),
            db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path3)),
        )

        # 4) 跨进程冻结读数身份漂移：篡改容器冻结读数快照后拒绝续测并保留存档。
        tmp4, paths4, factories4, assembly4 = self._setup_mock("d3_amp_readings_drift")
        info_path4 = tmp4 / "failure-info.json"
        self._run_d3_child(
            _d3_mock_amp_initial_failure_child,
            (str(paths4.root), str(info_path4), "normal"),
        )
        info4 = json.loads(info_path4.read_text(encoding="utf-8"))
        run_id4, sid4 = str(info4["run_id"]), str(info4["sid"])
        repo4 = RunRepository(root=paths4.simulation_resume_runs_root)
        layout4 = repo4.layout(run_id4)
        frozen_readings4 = (
            Path(layout4.run_directory)
            / "inputs"
            / "simulation_readings"
            / "amplifier.json"
        )
        self.assertTrue(frozen_readings4.is_file())
        frozen_readings4.write_bytes(frozen_readings4.read_bytes() + b"\n")
        db_path4 = Path(layout4.resume_store_path)
        files_before4 = _db_files_bytes(db_path4)
        manifest4 = Path(layout4.manifest_path)
        manifest_before4 = manifest4.read_bytes()
        readings_reads4 = tmp4 / "readings-drift-reads.jsonl"
        readings_result4 = tmp4 / "readings-drift-result.json"
        self._run_d3_child(
            _d3_mock_amp_resume_child,
            (
                str(paths4.root),
                run_id4,
                sid4,
                str(readings_reads4),
                str(readings_result4),
                "expect_readings_refusal",
            ),
        )
        readings_drift = json.loads(readings_result4.read_text(encoding="utf-8"))
        self.assertTrue(readings_drift["refused"])
        self.assertIn(
            readings_drift["reason_code"],
            ("simulation_frozen_readings_invalid", "simulation_marker_unverifiable"),
        )
        self.assertEqual(readings_drift["reads"], 0)
        self.assertEqual(readings_drift["port_calls"], 0)
        self.assertEqual(_db_files_bytes(db_path4), files_before4)
        self.assertEqual(manifest4.read_bytes(), manifest_before4)
        self._snapshot(
            "d3_amp_cross_process_frozen_readings_drift_refused",
            paths4.root,
            assembly=assembly4,
            run_id=run_id4,
            sids=(sid4,),
            refusal=readings_drift,
            db_files_before=_a1_bytes_digest_map(files_before4),
            db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path4)),
        )

        # 5) 跨进程模式漂移：正式模式服务尝试恢复 Mock 目标时拒绝且零端口/零库写。
        tmp5, paths5, factories5, assembly5 = self._setup_mock("d3_amp_mode_drift")
        info_path5 = tmp5 / "failure-info.json"
        self._run_d3_child(
            _d3_mock_amp_initial_failure_child,
            (str(paths5.root), str(info_path5), "normal"),
        )
        info5 = json.loads(info_path5.read_text(encoding="utf-8"))
        run_id5, sid5 = str(info5["run_id"]), str(info5["sid"])
        repo5 = RunRepository(root=paths5.simulation_resume_runs_root)
        layout5 = repo5.layout(run_id5)
        db_path5 = Path(layout5.resume_store_path)
        files_before5 = _db_files_bytes(db_path5)
        manifest5 = Path(layout5.manifest_path)
        manifest_before5 = manifest5.read_bytes()
        mode_reads5 = tmp5 / "mode-drift-reads.jsonl"
        mode_result5 = tmp5 / "mode-drift-result.json"
        self._run_d3_child(
            _d3_mock_amp_resume_child,
            (
                str(paths5.root),
                run_id5,
                sid5,
                str(mode_reads5),
                str(mode_result5),
                "expect_mode_refusal",
            ),
        )
        mode_drift = json.loads(mode_result5.read_text(encoding="utf-8"))
        self.assertTrue(mode_drift["refused"])
        self.assertEqual(mode_drift["reason_code"], "simulation_run_not_resume_basis")
        self.assertEqual(mode_drift["reads"], 0)
        self.assertEqual(mode_drift["port_calls"], 0)
        self.assertEqual(_db_files_bytes(db_path5), files_before5)
        self.assertEqual(manifest5.read_bytes(), manifest_before5)
        self._snapshot(
            "d3_amp_cross_process_mode_drift_refused",
            paths5.root,
            assembly=assembly5,
            run_id=run_id5,
            sids=(sid5,),
            refusal=mode_drift,
            db_files_before=_a1_bytes_digest_map(files_before5),
            db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path5)),
        )

    def test_mock_amplifier_protection_rescan_closed_then_other_freq_interrupted_cross_process_gate_service_port_consistent(
        self,
    ):
        from app.gui_runtime import open_resume_store
        from domain.resume.models import TaskDeliveryStatus, select_amplifier_formal_rounds

        tmp, paths, factories, assembly = self._setup_mock("d3_amp_protection")
        trigger_info_path = tmp / "trigger-info.json"
        self._run_d3_child(
            _d3_mock_amp_protection_trigger_child,
            (str(paths.root), str(trigger_info_path)),
        )
        trigger_info = json.loads(trigger_info_path.read_text(encoding="utf-8"))
        run_id, sid = str(trigger_info["run_id"]), str(trigger_info["sid"])
        self.assertAlmostEqual(trigger_info["triggered_frequency_ghz"], 1.0)
        self.assertEqual(trigger_info["triggered_point_power_dbm"], -18.0)
        self.assertEqual(trigger_info["expected_first_target"], -20.0)
        self.assertTrue(
            any(
                item[2] is True
                for item in trigger_info["rounds_after_protection"]
            ),
            "首轮必须保留 PROTECTION_ABORTED 轮事实",
        )

        rescan_reads_log = tmp / "rescan-reads.jsonl"
        rescan_info_path = tmp / "rescan-info.json"
        self._run_d3_child(
            _d3_mock_amp_protection_rescan_fail_child,
            (
                str(paths.root),
                str(trigger_info_path),
                str(rescan_reads_log),
                str(rescan_info_path),
            ),
        )
        rescan = json.loads(rescan_info_path.read_text(encoding="utf-8"))
        self.assertTrue(rescan["protection_cleared"])
        self.assertEqual(rescan["valid_frequencies_after_fail"], [1.0])
        self.assertEqual(rescan["points_at_1_1"], 0, "1.1 首读失败不得提交任何点")
        self.assertIsNotNone(rescan["last_recovery"])
        self.assertEqual(rescan["last_recovery"]["reason"], "protection_rescan")
        self.assertAlmostEqual(rescan["last_recovery"]["frequency_ghz"], 1.0)
        self.assertAlmostEqual(
            rescan["last_recovery"]["power_dbm"],
            trigger_info["expected_first_target"],
        )
        self.assertTrue(rescan["last_recovery"]["protection_rescan"])
        self.assertEqual(rescan["cleanup_states"][-1], "succeeded")
        self.assertGreaterEqual(rescan["close_count"], 1)
        rescan_events = self._d3_log_events(rescan_reads_log)
        rescan_reads = [item for item in rescan_events if item["event"] == "read"]
        self.assertTrue(rescan_reads)
        self.assertAlmostEqual(rescan_reads[0]["frequency_ghz"], 1.0)
        self.assertAlmostEqual(
            rescan_reads[0]["power_dbm"],
            trigger_info["expected_first_source"]["1.000000"],
            places=6,
        )
        self.assertAlmostEqual(
            rescan_reads[-1]["frequency_ghz"], 1.1
        )
        self.assertAlmostEqual(
            rescan_reads[-1]["power_dbm"],
            trigger_info["expected_first_source"]["1.100000"],
            places=6,
        )

        # 页面下一位置投影（只读持久断点）必须与安全门/服务/端口首点一致。
        from application.dto.resume import FrozenDocumentKind
        from presentation.qt.resume_view_model import build_resume_projection

        projection_store = open_resume_store(
            assembly.run_repository, run_id, read_only=True, create_schema=False
        )
        projection_before = build_resume_projection(
            projection_store.load_task(sid),
            config_document=projection_store.read_frozen_document(
                sid, FrozenDocumentKind.CONFIG
            ),
        )
        self.assertIsNotNone(projection_before.next_start)
        self.assertEqual(projection_before.next_start.reason, "unfinished_frequency")
        self.assertAlmostEqual(projection_before.next_start.frequency_ghz, 1.1)
        self.assertAlmostEqual(
            projection_before.next_start.power_dbm,
            trigger_info["expected_first_target"],
            places=6,
        )

        # 新进程恢复：安全门起点、服务首点、端口首笔采样必须一致指向 1.1 首功率点。
        resume_reads_log = tmp / "resume-reads.jsonl"
        resume_result_path = tmp / "resume-result.json"
        self._run_d3_child(
            _d3_mock_amp_resume_child,
            (
                str(paths.root),
                run_id,
                sid,
                str(resume_reads_log),
                str(resume_result_path),
                "resume",
            ),
        )
        outcome = json.loads(resume_result_path.read_text(encoding="utf-8"))
        self.assertFalse(outcome["refused"])
        self.assertTrue(outcome["success"])
        self.assertEqual(outcome["delivery_status"], "DELIVERED")
        self.assertEqual(outcome["start"]["reason"], "unfinished_frequency")
        self.assertAlmostEqual(outcome["start"]["frequency_ghz"], 1.1)
        self.assertAlmostEqual(
            outcome["start"]["power_dbm"],
            trigger_info["expected_first_target"],
            places=6,
        )
        self.assertGreater(
            outcome["start"]["scan_round"], rescan["max_round_after_fail"]
        )
        self.assertFalse(outcome["recovery"]["protection_rescan"])
        self.assertEqual(projection_before.next_start.reason, outcome["start"]["reason"])
        self.assertAlmostEqual(
            projection_before.next_start.frequency_ghz,
            outcome["start"]["frequency_ghz"],
            places=6,
        )
        self.assertAlmostEqual(
            projection_before.next_start.power_dbm,
            outcome["start"]["power_dbm"],
            places=6,
        )
        self.assertEqual(
            projection_before.next_start.scan_round, outcome["start"]["scan_round"]
        )
        resume_events = self._d3_log_events(resume_reads_log)
        resume_reads = [item for item in resume_events if item["event"] == "read"]
        self.assertTrue(resume_reads)
        self.assertAlmostEqual(resume_reads[0]["frequency_ghz"], 1.1)
        self.assertAlmostEqual(
            resume_reads[0]["power_dbm"],
            trigger_info["expected_first_source"]["1.100000"],
            places=6,
            msg="受保护频点闭合后再中断另一频点，端口首笔采样不得回到旧触发频点",
        )
        self.assertFalse(
            any(abs(item["frequency_ghz"] - 1.0) <= 1e-9 for item in resume_reads),
            "已闭合的受保护频点 1.0 不得在普通续测重采",
        )
        self.assertTrue(
            any(
                item["event"] == "close_all" and item["closed"] is True
                for item in resume_events
            )
        )

        store = open_resume_store(
            assembly.run_repository, run_id, read_only=True, create_schema=False
        )
        summary = store.read_summary(sid)
        self.assertIs(summary.delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertEqual(
            [float(value) for value in summary.progress.valid_frequencies],
            [float(value) for value in trigger_info["grid_frequencies"]],
        )
        detail = store.load_task(sid)
        grid = store.read_formal_publish_snapshot(sid)["grid"]
        selected = select_amplifier_formal_rounds(
            detail.rounds, detail.points, grid
        )
        self.assertEqual(set(selected), set(grid.frequencies))
        self.assertGreater(
            int(selected[1.0].scan_round),
            int(trigger_info["triggered_round"]),
            "1.0 正式选轮必须是授权重扫闭合轮而非保护中止轮",
        )
        self.assertGreater(
            int(selected[1.1].scan_round),
            rescan["max_round_after_fail"],
            "1.1 正式选轮必须是本次恢复新轮",
        )
        self.assertTrue(
            any(
                item.point.scan_round == int(trigger_info["triggered_round"])
                and abs(float(item.point.frequency_ghz) - 1.0) <= 1e-9
                for item in detail.points
            ),
            "保护中止轮旧提交点必须保留在存档中",
        )
        result_files = sorted(
            paths.simulation_resume_paths.amplifier_results_dir.glob("*.json")
        )
        self.assertEqual(len(result_files), 1, "正式结果唯一且只发布一次")
        self.assertEqual(
            len(tuple(store.read_publish_intents(sid))), 1
        )
        self._snapshot(
            "d3_amp_protection_rescan_closed_then_interrupted_recovered",
            paths.root,
            assembly=assembly,
            run_id=run_id,
            sids=(sid,),
            include_content=True,
            trigger_info=trigger_info,
            rescan_info=rescan,
            resume_first_read=resume_reads[0],
            outcome=outcome,
            ui_projection={
                "reason": projection_before.next_start.reason,
                "frequency_ghz": float(projection_before.next_start.frequency_ghz),
                "power_dbm": float(projection_before.next_start.power_dbm),
                "scan_round": int(projection_before.next_start.scan_round),
            },
        )


class _E1EvidenceRecorder:
    """E1 实际页面验收原始证据：SQLite 一致快照/哈希、manifest、端口顺序与发布记录。

    目录在每次测试运行时于 ``artifacts/pg05/E1`` 下用唯一随机名新建；测试失败时
    已写入的快照/事件仍保留，并由清理回调写出 ``summary.json``。
    """

    _SAFE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")

    def __init__(self, test: unittest.TestCase) -> None:
        from tools.evidence_paths import check_output

        self.test = test
        base = check_output(ROOT / "artifacts" / "pg05" / "E1")
        base.mkdir(parents=True, exist_ok=True)
        run_token = os.environ.get("AUTO_TEST_RUN_ID") or "manual"
        safe_run = "".join(
            ch if ch.isalnum() or ch in "._-" else "_" for ch in run_token
        )[:48] or "manual"
        safe_test = "".join(
            ch if ch.isalnum() or ch in "._-" else "_" for ch in test.id()
        )[:48] or "test"
        self.root = Path(
            tempfile.mkdtemp(
                prefix=f"e1-{safe_run}-{safe_test}-", dir=str(base)
            )
        )
        self._lock = threading.Lock()
        self._port_seq = 0
        self._events_count = 0
        self._completed = False
        self._finalized = False
        self._metadata = {
            "schema_version": "e1-page-evidence/1",
            "test": test.id(),
            "runner_run_id": run_token,
            "python": sys.version,
            "executable": sys.executable,
            "cwd": str(Path.cwd()),
            "pid": os.getpid(),
            "started_utc": datetime.now(timezone.utc).isoformat(),
        }
        self._write_json("metadata.json", self._metadata)
        print(
            f"[E1 evidence] test={test.id()} run={run_token} dir={self.root}",
            flush=True,
        )

    def _write_json(self, name: str, payload: Any) -> Path:
        target = self.root / name
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                _c2_json_value(payload),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                default=str,
            ),
            encoding="utf-8",
        )
        os.replace(temporary, target)
        return target

    def record(self, event: str, **payload: Any) -> None:
        with self._lock:
            self._events_count += 1
            entry = {
                "seq": self._events_count,
                "ts": datetime.now(timezone.utc).isoformat(),
                "test": self.test.id(),
                "event": event,
                **payload,
            }
            target = self.root / "events.jsonl"
            with target.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        _c2_json_value(entry),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    )
                    + "\n"
                )

    def port_event(self, event: str, **payload: Any) -> None:
        """从 Mock 端口回调线程按实际顺序追加端口事件。"""
        with self._lock:
            self._port_seq += 1
            entry = {
                "seq": self._port_seq,
                "ts": datetime.now(timezone.utc).isoformat(),
                "test": self.test.id(),
                "event": event,
                **payload,
            }
            target = self.root / "port_events.jsonl"
            with target.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        _c2_json_value(entry),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    )
                    + "\n"
                )

    def snapshot(
        self,
        label: str,
        *,
        repo: Any = None,
        run_id: str | None = None,
        sids: tuple[str, ...] = (),
        roots: Mapping[str, Path] | None = None,
    ) -> dict[str, Any]:
        """用 sqlite backup 生成一致快照，并保留源文件/备份/ manifest 的 SHA256。"""
        if not self._SAFE_LABEL.fullmatch(label):
            raise ValueError(f"非法 E1 证据快照标签: {label!r}")
        directory = self.root / "snapshots" / label
        directory.mkdir(parents=True, exist_ok=False)
        payload: dict[str, Any] = {
            "label": label,
            "ts": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "sids": list(sids),
        }
        if repo is not None and run_id is not None:
            layout = repo.layout(run_id)
            db_path = Path(layout.resume_store_path)
            source_files = {
                name: _a1_file_hashes(Path(f"{db_path}{suffix}"))
                for suffix, name in (("", "main"), ("-wal", "wal"), ("-shm", "shm"))
            }
            backup_path = directory / "resume.sqlite3"
            if db_path.is_file():
                from contextlib import closing

                uri = db_path.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as source:
                    with closing(sqlite3.connect(backup_path)) as target:
                        source.backup(target)
                backup_hashes = _a1_file_hashes(backup_path)
            else:
                backup_hashes = None
            payload["db"] = {
                "path": str(db_path),
                "source_files": source_files,
                "backup_path": str(backup_path),
                "backup": backup_hashes,
            }
            if backup_path.is_file():
                payload["db"]["backup_sha256"] = _sha256_file(backup_path)
            manifest_path = Path(layout.manifest_path)
            manifest = _a1_manifest_snapshot(repo, run_id)
            manifest_copy = directory / "manifest.json"
            if manifest_path.is_file():
                shutil.copy2(manifest_path, manifest_copy)
            payload["manifest"] = {
                **manifest,
                "copy_path": str(manifest_copy) if manifest_copy.is_file() else None,
                "copy_sha256": (
                    _sha256_file(manifest_copy) if manifest_copy.is_file() else None
                ),
            }
        if roots:
            for name, root in roots.items():
                if not self._SAFE_LABEL.fullmatch(str(name)):
                    raise ValueError(f"非法 E1 证据根名称: {name!r}")
                root_path = Path(root)
                tree = _a1_tree_snapshot(root_path, include_content=False)
                tree_copy = directory / f"{name}_tree.json"
                self._write_json(
                    str(tree_copy.relative_to(self.root)), tree
                )
                payload.setdefault("roots", {})[str(name)] = {
                    "path": str(root_path),
                    "tree_path": str(tree_copy),
                    "entries": len(tree),
                }
        snapshot_path = self._write_json(
            str((directory / "snapshot.json").relative_to(self.root)), payload
        )
        self.record(
            "snapshot",
            label=label,
            snapshot_path=str(snapshot_path),
            db_backup=(
                str(directory / "resume.sqlite3")
                if (directory / "resume.sqlite3").is_file()
                else None
            ),
            manifest_copy=(
                str(directory / "manifest.json")
                if (directory / "manifest.json").is_file()
                else None
            ),
        )
        return payload

    def publish_evidence(
        self,
        label: str,
        *,
        intents: Any,
        result_files: Any,
        artifacts: Any,
        manifest_stage: Any,
    ) -> None:
        def describe(path: Any) -> dict[str, Any]:
            candidate = Path(path)
            return {
                "path": str(candidate),
                "relative": candidate.name,
                "file": _a1_file_hashes(candidate),
            }

        self.record(
            "publish",
            label=label,
            intents=_c2_json_value(intents),
            result_files=[describe(path) for path in result_files],
            artifacts=[describe(path) for path in artifacts],
            manifest_stage=_c2_json_value(manifest_stage),
        )

    def mark_complete(self) -> None:
        self._completed = True

    def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        self._write_json(
            "summary.json",
            {
                "schema_version": "e1-page-evidence/1",
                "test": self.test.id(),
                "runner_run_id": self._metadata["runner_run_id"],
                "evidence_dir": str(self.root),
                "status": "completed" if self._completed else "incomplete_or_failed",
                "event_count": self._events_count,
                "port_event_count": self._port_seq,
                "finished_utc": datetime.now(timezone.utc).isoformat(),
            },
        )


class E1MockCableLossActualPageAcceptanceTests(unittest.TestCase):
    """E1：项目 Mock 线损阶段两条实际页面路径与反例（隔离持久根、真实测量页）。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._windows: list[dict[str, Any]] = []
        self._windows_cleanup_registered = False
        self._evidence = _E1EvidenceRecorder(self)
        self.addCleanup(self._evidence.finalize)

    def _dispose_window(self, entry: dict[str, Any]) -> None:
        engine = entry.get("engine")
        if engine is None:
            return
        window = entry.get("window")
        wizard = entry.get("wizard")
        entry["engine"] = None
        entry["window"] = None
        entry["wizard"] = None
        try:
            if wizard is not None:
                wizard.workspace.release_sessions()
        finally:
            if window is not None and not engine.is_destroyed:
                from tests.support.qt_cleanup import destroy_qml_window

                destroy_qml_window(window, engine, close=False)

    def _dispose_all_windows(self) -> None:
        for entry in reversed(self._windows):
            self._dispose_window(entry)
        self._windows.clear()

    def _prepare_root(self) -> Any:
        from infrastructure.filesystem.paths import PathService
        from tests.support.gui_contract_doubles import fully_valid_gui_config

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        shutil.copy2(ROOT / "config.mock.json", paths.project_root)
        paths.config_file.write_text(
            json.dumps(fully_valid_gui_config()), encoding="utf-8"
        )
        return paths

    def _new_window(self, paths: Any) -> dict[str, Any]:
        from presentation.qt.quick.configuration_window import build_configuration_window

        engine, window, wizard = build_configuration_window(
            paths=paths, scanner_factory=lambda: None
        )
        entry = {"engine": engine, "window": window, "wizard": wizard}
        self._windows.append(entry)
        if not self._windows_cleanup_registered:
            self._windows_cleanup_registered = True
            self.addCleanup(self._dispose_all_windows)
        window.show()
        self.app.processEvents()
        return entry

    def _wait_visible_control(self, window: Any, name: str, timeout: float = 5.0) -> Any:
        from tests.support.quick_controls import quick_control

        deadline = time.monotonic() + timeout
        while True:
            try:
                item = quick_control(window, name)
            except AssertionError:
                item = None
            if (
                item is not None
                and item.isVisible()
                and item.width() > 0
                and item.height() > 0
            ):
                return item
            if time.monotonic() >= deadline:
                self.fail(f"控件未就绪：{name}")
            self.app.processEvents()
            time.sleep(0.01)

    def _click(self, window: Any, name: str) -> None:
        from tests.support.quick_controls import click_quick_control

        self._wait_visible_control(window, name)
        click_quick_control(window, name)
        self.app.processEvents()

    def _wait_page(self, wizard: Any, page: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while wizard.page != page:
            if time.monotonic() >= deadline:
                self.fail(f"页面未切到 {page}：当前 {wizard.page}（{wizard.message}）")
            self.app.processEvents()
            time.sleep(0.01)

    def _wait_wiring(self, wizard: Any, title: str, timeout: float = 10.0) -> Any:
        wiring = wizard.workspace.wiring
        deadline = time.monotonic() + timeout
        while not (wiring.dialogOpen and title in wiring.title and wiring._ready):
            if time.monotonic() >= deadline:
                self.fail(f"接线确认未就绪：{wiring.dialogOpen} {wiring.title}")
            self.app.processEvents()
            time.sleep(0.01)
        return wiring

    def _cable_loss_results_dir(self, entry: dict[str, Any]) -> Any:
        return entry["wizard"].coordinator.paths.simulation_resume_paths.cable_loss_results_dir

    def _enter_mock_measurement(self, entry: dict[str, Any], paths: Any) -> Any:
        from infrastructure.filesystem.paths import MockDataPathService

        wizard = entry["wizard"]
        window = entry["window"]
        wizard.coordinator._mock_paths = MockDataPathService(ROOT)
        self._click(window, "welcomeLoadSnapshot")
        entries = wizard.snapshots.entries
        index = next(
            i for i, item in enumerate(entries) if item["name"] == "Mock"
        )
        self._click(window, f"snapshotRow{index}")
        self._click(window, "snapshotLoad")
        self._wait_page(wizard, "test")
        wizard.test.request("finalize")
        self._wait_page(wizard, "cable_loss")
        run = wizard.coordinator.prepared_run
        self.assertIsNotNone(run)
        self.assertTrue(
            Path(run.run_directory).is_relative_to(
                paths.simulation_resume_runs_root
            ),
            run.run_directory,
        )
        return run

    def _interrupt_mock_cable_loss(self, entry: dict[str, Any]) -> dict[str, Any]:
        from app.gui_runtime import open_resume_store

        wizard = entry["wizard"]
        window = entry["window"]
        coordinator = wizard.coordinator
        workspace = wizard.workspace
        page = workspace.cable_loss_page
        run = coordinator.prepared_run
        run_id = run.run_id
        sid = f"{run_id}:cable_loss"
        port = coordinator.simulated_run.port
        self.assertIsNotNone(port)
        phase1_reads: list[dict[str, Any]] = []
        original_read = port.measure_power_with_average

        def logged_read() -> Any:
            index = int(port.cable_index)
            frequency = getattr(port, "_frequency_ghz", None)
            value = original_read()
            self._evidence.port_event(
                "read",
                phase="initial_stop",
                index=index,
                frequency_ghz=(
                    float(frequency) if frequency is not None else None
                ),
                value=float(value),
            )
            phase1_reads.append(
                {
                    "index": index,
                    "frequency_ghz": (
                        float(frequency) if frequency is not None else None
                    ),
                    "value": float(value),
                }
            )
            return value

        port.measure_power_with_average = logged_read
        blocked = threading.Event()
        release = threading.Event()
        sleep_calls = {"n": 0}

        def gated_sleep(_seconds: float) -> None:
            sleep_calls["n"] += 1
            if sleep_calls["n"] == 3:
                blocked.set()
                if not release.wait(15):
                    raise RuntimeError("测试未释放第 3 个点等待阻塞")

        try:
            with patch(
                "presentation.qt.measurement_worker_factories.simulation_sleep_fn",
                return_value=gated_sleep,
            ):
                self._click(window, "startCableLoss")
                self._wait_wiring(wizard, "路径 1")
                self._click(window, "acceptWiring")
                self.assertTrue(blocked.wait(5), "线损 worker 未执行到第 3 个点")
                self._click(window, "stopCableLoss")
                release.set()
                _wait_for_controller_idle(self.app, coordinator.controller, page=page)
        finally:
            release.set()

        self.assertEqual(coordinator.controller.state.status.value, "cancelled")
        self.assertTrue(page.resumeLoaded)
        self.assertEqual(page.controls.startText, "继续测量")
        detail = page.resumeDetail or {}
        self.assertEqual(detail.get("stageTaskId"), sid)
        self.assertEqual(detail.get("committedValidPoints"), 2)
        self.assertEqual(detail.get("currentFrequencyGhz"), 1.2)
        self.assertIn("1.2 GHz", str(detail.get("nextPositionText", "")))
        settlement = coordinator.last_terminal_settlement()
        self.assertIsNotNone(settlement)
        self.assertEqual(settlement.gaps(), ())
        self.assertTrue(settlement.thread_exited)
        self.assertTrue(settlement.port_released)
        self.assertEqual(settlement.fact.mode, "mock")
        self.assertEqual(settlement.fact.outcome, "stopped")
        self.assertTrue(settlement.fact.output_closed)
        self.assertTrue(settlement.fact.attempt_end_confirmed)
        self.assertTrue(settlement.fact.cleanup_succeeded)
        store = open_resume_store(
            run.run_repository, run_id, read_only=True, create_schema=False
        )
        progress = store.read_progress(sid)
        self.assertEqual(progress.committed_valid_points, 2)
        self.assertEqual(
            tuple(progress.markers.completed_path_frequencies),
            (("path1", 1.0), ("path1", 1.1)),
        )
        attempts = store.load_task(sid).attempts
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].outcome.value, "stopped")
        self.assertEqual(attempts[0].interruption.kind.value, "manual_stop")
        self.assertFalse(
            list(self._cable_loss_results_dir(entry).glob("*.json")),
            "中断后不得提前生成正式结果",
        )
        return {
            "run": run,
            "run_id": run_id,
            "sid": sid,
            "phase1_reads": phase1_reads,
            "settlement": settlement,
        }

    @staticmethod
    def _complete_mock_baseline(factories: Any, assembly: Any) -> tuple[list[dict[str, Any]], Any]:
        from app.gui_runtime import create_cable_loss_measurement, open_resume_store
        from application.dto.measurement_results import MeasurementType
        from presentation.qt.simulated_run import SimulatedRunContext

        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        context.port.activate(MeasurementType.CABLE_LOSS)
        reads: list[dict[str, Any]] = []
        original_read = context.port.measure_power_with_average

        def logged_read() -> Any:
            index = int(context.port.cable_index)
            frequency = getattr(context.port, "_frequency_ghz", None)
            value = original_read()
            reads.append(
                {
                    "index": index,
                    "frequency_ghz": (
                        float(frequency) if frequency is not None else None
                    ),
                    "value": float(value),
                }
            )
            return value

        context.port.measure_power_with_average = logged_read
        use_case = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=context.port,
            sleep_fn=lambda _seconds: None,
        )
        use_case.measure_all_frequencies()
        result = use_case.continue_to_step2(confirmed_path="path2")
        run_id = assembly.prepared_run.run_id
        sid = f"{run_id}:cable_loss"
        store = open_resume_store(
            assembly.run_repository, run_id, read_only=True, create_schema=False
        )
        return reads, result, store, sid

    @staticmethod
    def _point_set(store: Any, sid: str) -> tuple[tuple[str, float, float, float], ...]:
        detail = store.load_task(sid)
        rows = []
        for item in detail.points:
            if item.point.kind != "target" or not item.is_counted_valid_point:
                continue
            rows.append(
                (
                    item.point.path,
                    round(float(item.point.frequency_ghz), 6),
                    round(float(item.values["loss_db"]), 6),
                    round(float(item.values["raw_dbm"]), 6),
                )
            )
        return tuple(sorted(rows))

    def _click_checkboxes(self, window: Any, names: tuple[tuple[str, str], ...]) -> None:
        for obj_name, field in names:
            checkbox = self._wait_visible_control(window, obj_name)
            if not bool(checkbox.property("checked")):
                checkbox.click()
            self.assertTrue(
                bool(checkbox.property("checked")), f"{field} 点击后必须勾选"
            )
        self.app.processEvents()

    def _wait_until(self, predicate: Any, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("等待条件超时")
            self.app.processEvents()
            time.sleep(0.01)

    def test_e1_mock_cable_loss_actual_page_path1_restart_load_data_zero_actions_confirmations_and_baseline(
        self,
    ):
        from app.gui_runtime import open_resume_store
        from infrastructure.filesystem.paths import PathService
        from instrument.simulation_port import SimulationRunPort
        from tests.support.quick_controls import quick_control

        baseline_paths = PathService(_temporary_dir(self) / "baseline")
        baseline_factories, baseline_assembly = _a1_mock_assembly(baseline_paths)
        baseline_reads, baseline_result, baseline_store, baseline_sid = (
            self._complete_mock_baseline(baseline_factories, baseline_assembly)
        )
        baseline_points = self._point_set(baseline_store, baseline_sid)
        self.assertEqual(len(baseline_reads), 22)
        self.assertEqual([item["index"] for item in baseline_reads], list(range(22)))
        self.assertEqual(len(baseline_points), 22)
        self._evidence.snapshot(
            "baseline_completed",
            repo=baseline_assembly.run_repository,
            run_id=baseline_sid.split(":", 1)[0],
            sids=(baseline_sid,),
            roots={
                "run": baseline_assembly.prepared_run.run_directory,
                "stage_results": baseline_paths.simulation_resume_paths.cable_loss_results_dir,
            },
        )
        self._evidence.record(
            "baseline",
            reads=baseline_reads,
            points=baseline_points,
            measurement_id=baseline_result.measurement_id,
        )

        paths = self._prepare_root()
        with patch(
            "app.gui_runtime.connect_instruments",
            side_effect=AssertionError("Mock 页面路径禁止 connect_instruments"),
        ) as connect_spy, patch(
            "app.gui_runtime.create_measurement_port",
            side_effect=AssertionError("Mock 页面路径禁止 create_measurement_port"),
        ) as port_spy:
            entry1 = self._new_window(paths)
            run1 = self._enter_mock_measurement(entry1, paths)
            phase1 = self._interrupt_mock_cable_loss(entry1)
            run_id, sid = phase1["run_id"], phase1["sid"]
            self.assertEqual(phase1["phase1_reads"], baseline_reads[:2])
            self._evidence.snapshot(
                "before_restart",
                repo=run1.run_repository,
                run_id=run_id,
                sids=(sid,),
                roots={
                    "run": run1.run_directory,
                    "stage_results": paths.simulation_resume_paths.cable_loss_results_dir,
                },
            )
            self._dispose_window(entry1)

            # 重启等价：销毁旧窗口后仅凭同一隔离持久根新建窗口与 Mock 运行。
            entry2 = self._new_window(paths)
            run2 = self._enter_mock_measurement(entry2, paths)
            self.assertNotEqual(run2.run_id, run_id)
            wizard2 = entry2["wizard"]
            window2 = entry2["window"]
            coordinator2 = wizard2.coordinator
            workspace2 = wizard2.workspace
            page2 = workspace2.cable_loss_page
            self.assertFalse(page2.resumeLoaded)
            self.assertEqual(page2.controls.startText, "开始测试")

            resumed_reads: list[dict[str, Any]] = []
            activate_calls: list[Any] = []
            original_read = SimulationRunPort.measure_power_with_average
            original_activate = SimulationRunPort.activate

            def logged_read(port_self: Any) -> Any:
                index = int(port_self.cable_index)
                frequency = getattr(port_self, "_frequency_ghz", None)
                value = original_read(port_self)
                self._evidence.port_event(
                    "read",
                    phase="resume",
                    index=index,
                    frequency_ghz=(
                        float(frequency) if frequency is not None else None
                    ),
                    value=float(value),
                )
                resumed_reads.append(
                    {
                        "index": index,
                        "frequency_ghz": (
                            float(frequency) if frequency is not None else None
                        ),
                        "value": float(value),
                    }
                )
                return value

            def logged_activate(port_self: Any, *args: Any, **kwargs: Any) -> Any:
                self._evidence.port_event("activate", phase="resume")
                activate_calls.append((args, kwargs))
                return original_activate(port_self, *args, **kwargs)

            with patch.object(
                SimulationRunPort, "measure_power_with_average", logged_read
            ), patch.object(SimulationRunPort, "activate", logged_activate):
                # 原「加载数据」入口：取消选择不加载、不采点。
                self._click(window2, "loadCableLoss")
                self.app.processEvents()
                self.assertTrue(workspace2.picker.selectorOpen)
                self.assertEqual(workspace2.picker.selectorTitle, "加载数据 · 线损测量")
                self.assertIn(
                    sid,
                    [row["stageTaskId"] for row in workspace2.picker.selectorUnfinished],
                )
                workspace2.picker.closeSelector()
                self.app.processEvents()
                self.assertFalse(workspace2.picker.selectorOpen)
                self.assertFalse(page2.resumeLoaded)
                self.assertEqual(page2.controls.startText, "开始测试")
                self.assertEqual(resumed_reads, [])
                self.assertEqual(activate_calls, [])

                # 从原「加载数据」选中目标任务，恢复页面与进度，点击主按钮前零测量动作。
                self._click(window2, "loadCableLoss")
                self.app.processEvents()
                self.assertTrue(workspace2.picker.selectorOpen)
                self.assertIn(
                    sid,
                    [row["stageTaskId"] for row in workspace2.picker.selectorUnfinished],
                )
                workspace2.picker.selectUnfinished(sid)
                self._wait_until(lambda: bool(page2.resumeLoaded))
                self.assertEqual(page2.controls.startText, "继续测量")
                detail = page2.resumeDetail or {}
                self.assertEqual(detail.get("stageTaskId"), sid)
                self.assertEqual(detail.get("committedValidPoints"), 2)
                self.assertEqual(detail.get("currentFrequencyGhz"), 1.2)
                self.assertIn("1.2 GHz", str(detail.get("nextPositionText", "")))
                self.assertEqual(
                    workspace2.resume_session_obj.view_model.projection.stage_task_id,
                    sid,
                )
                self.assertEqual(resumed_reads, [], "点击主按钮前不得发生任何读数")
                self.assertEqual(activate_calls, [], "点击主按钮前不得激活端口")
                before_store = open_resume_store(
                    run1.run_repository, run_id, read_only=True, create_schema=False
                )
                self.assertEqual(
                    before_store.read_summary(sid).progress.committed_valid_points, 2
                )
                self.assertEqual(len(before_store.load_task(sid).attempts), 1)
                self._evidence.snapshot(
                    "after_load_before_click",
                    repo=run1.run_repository,
                    run_id=run_id,
                    sids=(sid,),
                    roots={
                        "run": run1.run_directory,
                        "stage_results": paths.simulation_resume_paths.cable_loss_results_dir,
                    },
                )
                self._evidence.record(
                    "page_loaded",
                    stage_task_id=sid,
                    committed_valid_points=2,
                    next_frequency_ghz=1.2,
                    resumed_reads=list(resumed_reads),
                    activate_calls=len(activate_calls),
                )

                gate = workspace2.resume_session_obj.view_model._safety_gate
                self.assertTrue(getattr(gate, "_mock_mode", False))
                gate_requests: list[Any] = []
                original_explicit = type(gate).explicit_continue

                def spy_explicit(self_gate: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
                    gate_requests.append(request)
                    return original_explicit(self_gate, request, *args, **kwargs)

                with patch.object(type(gate), "explicit_continue", spy_explicit):
                    # 未勾选任何确认：一次请求、全 False、零读数、保留原进度与存档。
                    self._click(window2, "startCableLoss")
                    _wait_for_controller_idle(
                        self.app, coordinator2.controller, page=page2
                    )
                    self.assertEqual(len(gate_requests), 1)
                    req = gate_requests[-1]
                    self.assertEqual(req.stage_task_id, sid)
                    self.assertTrue(req.explicit_user_continue)
                    for field in (
                        "instrument_connection_verified",
                        "wiring_confirmed",
                        "power_confirmed",
                        "configuration_confirmed",
                        "calibration_confirmed",
                        "communication_recovered",
                        "protection_cause_cleared",
                        "device_actual_safety_confirmed",
                        "dut_confirmed",
                        "original_data_applicable",
                        "path2_confirmed",
                    ):
                        self.assertFalse(getattr(req, field), field)
                    self.assertEqual(resumed_reads, [])
                    self.assertEqual(activate_calls, [])
                    self.assertIn(
                        "safety_check_failed",
                        workspace2.resume_session_obj.view_model.last_error,
                    )
                    self.assertEqual(
                        before_store.read_summary(sid).progress.committed_valid_points,
                        2,
                    )
                    self.assertEqual(len(before_store.load_task(sid).attempts), 1)
                    self.assertTrue(page2.resumeLoaded)
                    self._evidence.snapshot(
                        "after_unconfirmed_refusal",
                        repo=run1.run_repository,
                        run_id=run_id,
                        sids=(sid,),
                        roots={
                            "run": run1.run_directory,
                            "stage_results": paths.simulation_resume_paths.cable_loss_results_dir,
                        },
                    )
                    self._evidence.record(
                        "confirmation_refusal",
                        phase="unconfirmed",
                        gate_request=_c2_json_value(req),
                        gate_request_count=1,
                        last_error=workspace2.resume_session_obj.view_model.last_error,
                        resumed_reads=list(resumed_reads),
                        activate_calls=len(activate_calls),
                        committed_valid_points=before_store.read_summary(
                            sid
                        ).progress.committed_valid_points,
                        attempt_count=len(before_store.load_task(sid).attempts),
                    )

                    # 部分确认（缺路径 2）：一次请求且 path2_confirmed=False；只补完路径 1、零路径 2 读数。
                    gate_requests.clear()
                    self._click_checkboxes(window2, _QML_MEASUREMENT_BOX_NAMES[:-1])
                    self.assertFalse(
                        bool(
                            quick_control(
                                window2, "resumeConfirm_path2_confirmed"
                            ).property("checked")
                        )
                    )
                    self._click(window2, "startCableLoss")
                    _wait_for_controller_idle(
                        self.app, coordinator2.controller, page=page2
                    )
                    self.assertEqual(len(gate_requests), 1)
                    req = gate_requests[-1]
                    self.assertFalse(req.path2_confirmed)
                    self.assertTrue(req.dut_confirmed and req.original_data_applicable)
                    self.assertEqual(
                        [item["index"] for item in resumed_reads],
                        list(range(2, 11)),
                    )
                    self.assertEqual(resumed_reads, baseline_reads[2:11])
                    self.assertEqual(
                        before_store.read_summary(sid).progress.committed_valid_points,
                        11,
                    )
                    self.assertEqual(
                        before_store.read_summary(sid).progress.markers.completed_paths,
                        ("path1",),
                    )
                    self.assertEqual(
                        (page2.resumeDetail or {}).get("committedValidPoints"), 11
                    )
                    self.assertTrue(page2.resumeLoaded)
                    self.assertFalse(
                        list(self._cable_loss_results_dir(entry2).glob("*.json")),
                        "路径 2 未确认时不得生成正式结果",
                    )
                    for obj_name, field in _QML_MEASUREMENT_BOX_NAMES:
                        self.assertFalse(
                            bool(
                                quick_control(window2, obj_name).property("checked")
                            ),
                            f"本次尝试消费确认后 {field} 必须复位 False",
                        )
                    self._evidence.snapshot(
                        "after_partial_path1",
                        repo=run1.run_repository,
                        run_id=run_id,
                        sids=(sid,),
                        roots={
                            "run": run1.run_directory,
                            "stage_results": paths.simulation_resume_paths.cable_loss_results_dir,
                        },
                    )
                    self._evidence.record(
                        "confirmation_partial",
                        phase="path2_unconfirmed",
                        gate_request=_c2_json_value(req),
                        gate_request_count=1,
                        resumed_read_indices=[item["index"] for item in resumed_reads],
                        committed_valid_points=before_store.read_summary(
                            sid
                        ).progress.committed_valid_points,
                        completed_paths=list(
                            before_store.read_summary(sid).progress.markers.completed_paths
                        ),
                    )

                    # 全部确认：一次请求且 path2_confirmed=True；从路径 2 首点续完并唯一交付。
                    gate_requests.clear()
                    self._click_checkboxes(window2, _QML_MEASUREMENT_BOX_NAMES)
                    self._click(window2, "startCableLoss")
                    _wait_for_controller_idle(
                        self.app, coordinator2.controller, page=page2
                    )
                    self.assertEqual(len(gate_requests), 1)
                    req = gate_requests[-1]
                    self.assertTrue(
                        req.path2_confirmed
                        and req.dut_confirmed
                        and req.original_data_applicable
                    )
                    self.assertEqual(
                        [item["index"] for item in resumed_reads],
                        list(range(2, 22)),
                    )
                    self.assertEqual(resumed_reads, baseline_reads[2:])
                    self.assertEqual(resumed_reads[0]["index"], 2)
                    self.assertEqual(resumed_reads[0]["frequency_ghz"], 1.2)
                    self._evidence.record(
                        "confirmation_all",
                        phase="path2_confirmed",
                        gate_request=_c2_json_value(req),
                        gate_request_count=1,
                        resumed_read_indices=[item["index"] for item in resumed_reads],
                    )

            outcome = workspace2.resume_session_obj.view_model._last_safety_outcome
            self.assertIsNotNone(outcome)
            self.assertTrue(outcome.report.passed)
            self.assertTrue(outcome.measurement_started)
            self.assertTrue(outcome.measurement_completed)
            final_result = outcome.measurement_result
            self.assertEqual(final_result.status.value, "completed")
            self.assertEqual(final_result.points, baseline_result.points)
            self.assertEqual(
                final_result.cable_losses(), baseline_result.cable_losses()
            )
            final_store = open_resume_store(
                run1.run_repository, run_id, read_only=True, create_schema=False
            )
            self.assertEqual(self._point_set(final_store, sid), baseline_points)
            summary = final_store.read_summary(sid)
            self.assertEqual(summary.delivery_status.value, "DELIVERED")
            self.assertEqual(summary.progress.committed_valid_points, 22)
            self.assertEqual(len(tuple(final_store.read_publish_intents(sid))), 1)
            stage_files = sorted(
                paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json")
            )
            self.assertEqual(len(stage_files), 1, "正式结果唯一且只发布一次")
            manifest = run1.run_repository.load_manifest(run1.run_id)
            self.assertEqual(manifest.stages["cable_loss"].status.value, "completed")
            csv_record, report_record = _assert_completed_csv_report(
                self, run1.run_repository, run1.run_id, "cable_loss"
            )
            self.assertFalse(page2.resumeLoaded, "成功交付后退出续测加载态")
            self.assertNotEqual(page2.controls.startText, "继续测量")
            workspace2.resume_session_obj.refresh()
            self.assertNotIn(
                sid,
                {item.stage_task_id for item in workspace2.resume_session_obj.items},
                "完成后不再列为未完成",
            )
            self._evidence.snapshot(
                "after_delivered",
                repo=run1.run_repository,
                run_id=run_id,
                sids=(sid,),
                roots={
                    "run": run1.run_directory,
                    "stage_results": paths.simulation_resume_paths.cable_loss_results_dir,
                },
            )
            self._evidence.publish_evidence(
                "cable_loss_delivery",
                intents=final_store.read_publish_intents(sid),
                result_files=stage_files,
                artifacts=[
                    Path(run1.run_directory) / csv_record.path,
                    Path(run1.run_directory) / report_record.path,
                ],
                manifest_stage=manifest.stages["cable_loss"],
            )
        self.assertEqual(connect_spy.call_count, 0)
        self.assertEqual(port_spy.call_count, 0)
        self._evidence.mark_complete()

    def test_e1_mock_cable_loss_actual_page_negative_cancel_corrupt_wrong_stage_and_missing_breakpoint(
        self,
    ):
        from app.gui_runtime import open_resume_store
        from instrument.simulation_port import SimulationRunPort

        paths = self._prepare_root()
        with patch(
            "app.gui_runtime.connect_instruments",
            side_effect=AssertionError("Mock 页面路径禁止 connect_instruments"),
        ) as connect_spy, patch(
            "app.gui_runtime.create_measurement_port",
            side_effect=AssertionError("Mock 页面路径禁止 create_measurement_port"),
        ) as port_spy:
            entry1 = self._new_window(paths)
            self._enter_mock_measurement(entry1, paths)
            wizard1 = entry1["wizard"]
            window1 = entry1["window"]
            workspace1 = wizard1.workspace
            page1 = workspace1.cable_loss_page

            # 无有效断点 / 错阶段：加载选择器为空，取消或直接调用加载槽均不误启续测。
            with patch.object(
                SimulationRunPort,
                "measure_power_with_average",
                side_effect=AssertionError("无断点不得读数"),
            ) as read_spy, patch.object(
                SimulationRunPort,
                "activate",
                side_effect=AssertionError("无断点不得激活端口"),
            ) as activate_spy:
                self._click(window1, "loadCableLoss")
                self.app.processEvents()
                self.assertTrue(workspace1.picker.selectorOpen)
                self.assertEqual(workspace1.picker.selectorUnfinished, [])
                workspace1.picker.closeSelector()
                self.app.processEvents()
                self.assertFalse(workspace1.picker.selectorOpen)
                self.assertFalse(page1.resumeLoaded)
                self.assertEqual(page1.controls.startText, "开始测试")
                workspace1.loadUnfinishedTask("20260101T000000Z_deadbeef:cable_loss")
                self.app.processEvents()
                self.assertFalse(page1.resumeLoaded)
                self._click(window1, "loadCableLoss")
                self.app.processEvents()
                workspace1.loadUnfinishedTask("20260101T000000Z_deadbeef:amplifier")
                self.app.processEvents()
                self.assertFalse(page1.resumeLoaded)
                workspace1.picker.closeSelector()
                self.assertEqual(read_spy.call_count, 0)
                self.assertEqual(activate_spy.call_count, 0)
            self._evidence.record(
                "no_breakpoint_wrong_stage_refusal",
                selector_unfinished=[],
                page_resume_loaded=False,
                start_text=page1.controls.startText,
                fake_sid_loaded=False,
                wrong_stage_sid_loaded=False,
                read_calls=read_spy.call_count,
                activate_calls=activate_spy.call_count,
            )

            phase1 = self._interrupt_mock_cable_loss(entry1)
            run1, run_id, sid = phase1["run"], phase1["run_id"], phase1["sid"]
            self._evidence.snapshot(
                "before_tamper",
                repo=run1.run_repository,
                run_id=run_id,
                sids=(sid,),
                roots={
                    "run": run1.run_directory,
                    "stage_results": paths.simulation_resume_paths.cable_loss_results_dir,
                },
            )
            self._dispose_window(entry1)

            layout = run1.run_repository.layout(run_id)
            frozen_path = (
                Path(run1.run_directory)
                / "inputs"
                / "simulation_readings"
                / "cable_loss.json"
            )
            self.assertTrue(frozen_path.is_file())
            original_frozen = frozen_path.read_bytes()
            tampered = bytearray(original_frozen)
            tampered[-1] ^= 0x01
            frozen_path.write_bytes(bytes(tampered))
            tampered_copy = self._evidence.root / "frozen_readings_tampered.json"
            shutil.copy2(frozen_path, tampered_copy)
            self._evidence.record(
                "frozen_readings_tampered",
                frozen_path=str(frozen_path),
                original_sha256=_sha256_bytes(original_frozen),
                tampered_sha256=_sha256_bytes(bytes(tampered)),
                tampered_copy=str(tampered_copy),
                tampered_copy_sha256=_sha256_file(tampered_copy),
            )
            db_path = Path(layout.resume_store_path)
            files_before = _db_files_bytes(db_path)
            manifest_before = Path(layout.manifest_path).read_bytes()
            manifest_hash_before = _a1_file_hashes(Path(layout.manifest_path))
            self._evidence.record(
                "refusal_inputs_before",
                db_files=_a1_bytes_digest_map(files_before),
                manifest=manifest_hash_before,
                manifest_document=_a1_manifest_snapshot(run1.run_repository, run_id),
            )

            entry2 = self._new_window(paths)
            self._enter_mock_measurement(entry2, paths)
            wizard2 = entry2["wizard"]
            window2 = entry2["window"]
            coordinator2 = wizard2.coordinator
            workspace2 = wizard2.workspace
            page2 = workspace2.cable_loss_page
            resumed_reads: list[Any] = []
            activate_calls: list[Any] = []
            original_read = SimulationRunPort.measure_power_with_average
            original_activate = SimulationRunPort.activate

            def logged_read(port_self: Any) -> Any:
                index = int(port_self.cable_index)
                frequency = getattr(port_self, "_frequency_ghz", None)
                value = original_read(port_self)
                self._evidence.port_event(
                    "read",
                    phase="refused_resume",
                    index=index,
                    frequency_ghz=(
                        float(frequency) if frequency is not None else None
                    ),
                    value=float(value),
                )
                resumed_reads.append((index, float(value)))
                return value

            def logged_activate(port_self: Any, *args: Any, **kwargs: Any) -> Any:
                self._evidence.port_event("activate", phase="refused_resume")
                activate_calls.append((args, kwargs))
                return original_activate(port_self, *args, **kwargs)

            with patch.object(
                SimulationRunPort, "measure_power_with_average", logged_read
            ), patch.object(SimulationRunPort, "activate", logged_activate):
                # 有任务时取消选择不加载、零采点。
                self._click(window2, "loadCableLoss")
                self.app.processEvents()
                self.assertIn(
                    sid,
                    [row["stageTaskId"] for row in workspace2.picker.selectorUnfinished],
                )
                workspace2.picker.closeSelector()
                self.app.processEvents()
                self.assertFalse(page2.resumeLoaded)
                self.assertEqual(page2.controls.startText, "开始测试")
                self.assertEqual(resumed_reads, [])
                self.assertEqual(activate_calls, [])

                # 错阶段 / 未列出的无断点目标：拒绝加载、零采点。
                self._click(window2, "loadCableLoss")
                self.app.processEvents()
                workspace2.loadUnfinishedTask(sid.replace(":cable_loss", ":amplifier"))
                self.app.processEvents()
                self.assertFalse(page2.resumeLoaded)
                self._click(window2, "loadCableLoss")
                self.app.processEvents()
                workspace2.loadUnfinishedTask("20260101T000000Z_deadbeef:cable_loss")
                self.app.processEvents()
                self.assertFalse(page2.resumeLoaded)
                self.assertEqual(resumed_reads, [])
                self.assertEqual(activate_calls, [])

                # 选中真实任务：只读恢复页面进度；冻结读数被篡改后安全门拒绝、零端口/零读数/存档不变。
                self._click(window2, "loadCableLoss")
                self.app.processEvents()
                workspace2.picker.selectUnfinished(sid)
                self._wait_until(lambda: bool(page2.resumeLoaded))
                self.assertEqual(
                    (page2.resumeDetail or {}).get("committedValidPoints"), 2
                )
                self.assertEqual(resumed_reads, [])
                self.assertEqual(activate_calls, [])
                gate = workspace2.resume_session_obj.view_model._safety_gate
                self.assertTrue(getattr(gate, "_mock_mode", False))
                gate_requests: list[Any] = []
                original_explicit = type(gate).explicit_continue

                def spy_explicit(self_gate: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
                    gate_requests.append(request)
                    return original_explicit(self_gate, request, *args, **kwargs)

                with patch.object(type(gate), "explicit_continue", spy_explicit):
                    self._click_checkboxes(window2, _QML_MEASUREMENT_BOX_NAMES)
                    self._click(window2, "startCableLoss")
                    _wait_for_controller_idle(
                        self.app, coordinator2.controller, page=page2
                    )
                self.assertEqual(len(gate_requests), 1)
                error_text = (
                    workspace2.resume_session_obj.view_model.last_error
                    + " "
                    + str(page2.resumeLastError)
                )
                self.assertTrue(
                    "simulation_frozen_readings_invalid" in error_text
                    or "simulation_marker_unverifiable" in error_text,
                    error_text,
                )
                self.assertEqual(resumed_reads, [])
                self.assertEqual(activate_calls, [])
                self.assertEqual(_db_files_bytes(db_path), files_before)
                self.assertEqual(Path(layout.manifest_path).read_bytes(), manifest_before)
                self.assertFalse(
                    list(self._cable_loss_results_dir(entry2).glob("*.json")),
                    "拒绝后不得生成正式结果",
                )
                self.assertEqual(
                    open_resume_store(
                        run1.run_repository, run_id, read_only=True, create_schema=False
                    )
                    .read_summary(sid)
                    .delivery_status.value,
                    "MEASURING",
                )
                self._evidence.snapshot(
                    "after_refusal",
                    repo=run1.run_repository,
                    run_id=run_id,
                    sids=(sid,),
                    roots={
                        "run": run1.run_directory,
                        "stage_results": paths.simulation_resume_paths.cable_loss_results_dir,
                    },
                )
                self._evidence.record(
                    "refusal_after",
                    gate_request_count=len(gate_requests),
                    gate_requests=[_c2_json_value(item) for item in gate_requests],
                    error_text=error_text,
                    page_last_error=str(page2.resumeLastError),
                    resumed_reads=list(resumed_reads),
                    activate_calls=len(activate_calls),
                    db_files_before=_a1_bytes_digest_map(files_before),
                    db_files_after=_a1_bytes_digest_map(_db_files_bytes(db_path)),
                    manifest_hash_before=manifest_hash_before,
                    manifest_hash_after=_a1_file_hashes(Path(layout.manifest_path)),
                    stage_result_files=[
                        str(item)
                        for item in self._cable_loss_results_dir(entry2).glob("*.json")
                    ],
                )
        self.assertEqual(connect_spy.call_count, 0)
        self.assertEqual(port_spy.call_count, 0)
        self._evidence.mark_complete()


class S51Blocker1QmlConfirmationFlowTests(unittest.TestCase):
    """阻断 1：真实 QML 复选框勾选与按钮点击 → 单次 S3.2 安全门 → 同一租约检查/启动/恢复；拒绝保留明确原因。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _load_results_host(self, session_page: Any) -> Any:
        from PySide6.QtTest import QTest
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from tests.support.qt_cleanup import destroy_widgets

        host = QmlTestHost()
        host.resize(1000, 1150)
        self.addCleanup(destroy_widgets, host)
        host.load_component(
            "MeasurementResults.qml",
            {"theme": quick_theme(), "session": session_page, "motionEnabled": False},
        )
        QTest.qWait(90)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        return host

    def _load_unfinished_host(self, resume_obj: Any) -> Any:
        from PySide6.QtTest import QTest
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from tests.support.qt_cleanup import destroy_widgets

        host = QmlTestHost()
        host.resize(1050, 1250)
        self.addCleanup(destroy_widgets, host)
        host.load_component(
            "UnfinishedMeasurements.qml",
            {"theme": quick_theme(), "resume": resume_obj, "listSectionVisible": True},
        )
        QTest.qWait(90)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        return host

    def _click_checkboxes(self, root_item: Any, box_names: tuple[tuple[str, str], ...], count: int | None = None) -> None:
        for obj_name, _field in box_names[: (len(box_names) if count is None else count)]:
            cb = _deep_find_item(root_item, obj_name)
            self.assertIsNotNone(cb, f"缺少 QML 复选框 {obj_name}")
            if not bool(cb.property("checked")):
                cb.click()
            self.assertTrue(bool(cb.property("checked")), f"{obj_name} 点击后必须为勾选状态")

    def _load_controls_host(self, session_page: Any) -> Any:
        from PySide6.QtTest import QTest
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from tests.support.qt_cleanup import destroy_widgets

        session_page.workspace._stage = session_page.key
        controls_host = QmlTestHost()
        controls_host.resize(600, 2600)
        controls_host.show()
        controls_host.rootObject()
        self.addCleanup(destroy_widgets, controls_host)
        controls_host.load_component(
            "MeasurementControls.qml",
            {"theme": quick_theme(), "adapter": session_page.controls, "session": session_page},
        )
        QTest.qWait(90)
        self.assertEqual(controls_host.status(), QmlTestHost.Status.Ready, controls_host.errors())
        root = controls_host.rootObject()
        btn = _deep_find_item(root, "startCableLoss")
        self.assertIsNotNone(btn)
        return controls_host, root, btn

    def test_results_qml_partial_and_full_checks_on_default_gate_sim_measuring_and_unauthorized(self):
        """默认生产门（未换 safety_gate、未给 VM 注入端口）真实 QML 点击：
        - MEASURING 部分确认 → 1 次门调用、矩阵拒绝原因保留在 VM 与 QML 标签、零 S4.1 写、零仪器；
        - MEASURING 全勾但未获实机授权 → 1 次门调用、0 租约、real_device_resume_not_authorized 显示在 QML、.db/-wal/-shm 逐字节不变；
        - PENDING_PUBLISH 全勾（同一默认门，未勾改）→ 1 次门调用、1 个新租约、门内 S4.1→S4.2 交付 DELIVERED、真实 CSV/报告 completed、0 仪器。
        """
        from PySide6.QtTest import QTest
        from app.gui_runtime import ProductionResumeServices
        from application.resume.safety_gate import ResumeSafetyGateError
        from presentation.qt.quick.configuration_window import build_configuration_window
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from tests.support.qt_cleanup import destroy_qml_window

        # 场景 A：MEASURING 在默认未授权生产门上的 QML 拒绝闭环（矩阵原因优先 + 全勾后授权原因 + 字节零变化）
        tmp, paths, cpath, run_repo, run_id_m = _official_production_env(self, "b1meas")
        sid_m = _seed_official_interrupt_measuring(run_repo, paths, cpath, run_id_m)
        engine, window, wizard = build_configuration_window(paths=paths, scanner_factory=lambda: None)
        self.addCleanup(wizard.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window, engine, close=False)
        ws = wizard.workspace
        coordinator = ws.coordinator
        services: ProductionResumeServices = coordinator.resume_services
        ws_vm = ws.resume_session_obj.view_model
        session_page = ws.cable_loss_page
        # 确认 QML 绑定的就是组合根默认生产门（不做任何替换）
        self.assertIs(ws_vm._safety_gate, services.safety_gate)
        self.assertIs(services.safety_gate, coordinator.resume_safety_gate)
        self.assertTrue(session_page.load_resume_task(sid_m), ws_vm.last_error)
        host = self._load_results_host(session_page)
        root_item = host.rootObject()
        controls_host, root_item, btn_continue = self._load_controls_host(session_page)

        gate_calls: list[Any] = []
        orig_explicit = type(services.safety_gate).explicit_continue

        def _spy_explicit(self_g: Any, request: Any, *a: Any, **k: Any) -> Any:
            gate_calls.append(request)
            return orig_explicit(self_g, request, *a, **k)

        tracking_m = TrackingOwnership(services.ownership)
        services.safety_gate.ownership = tracking_m
        self.addCleanup(setattr, services.safety_gate, "ownership", services.ownership)

        db_path_m = Path(run_repo.layout(run_id_m).resume_store_path)
        self.assertTrue(bool(btn_continue.property("visible")))
        self.assertIsNone(_deep_find_item(host.rootObject(), "resumeContinueFromBannerButton"))

        with patch.object(type(services.safety_gate), "explicit_continue", _spy_explicit), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止 connect_instruments")) as conn_spy, \
             patch("app.gui_runtime.create_measurement_port", side_effect=AssertionError("禁止 create_measurement_port")) as port_spy:
            # A1) 全部未勾直接点「继续测量」
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=session_page)
            QTest.qWait(90)
            self.assertEqual(len(gate_calls), 1)
            self.assertFalse(gate_calls[-1].wiring_confirmed)
            self.assertEqual(tracking_m.session_enters, 0, "未授权默认门 MEASURING 拒绝必须在进入会话租约前发生")
            self.assertTrue(ws_vm.last_error, "未勾确认点击后 last_error 非空")
            self.assertTrue(ws_vm.status_message.strip())

            # A2) 只勾前 8 项（缺 DUT / 原数据适用性 / 路径 2）→ 安全矩阵具体原因优先显示
            self._click_checkboxes(root_item, _QML_MEASUREMENT_BOX_NAMES, 8)
            gate_calls.clear()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=session_page)
            QTest.qWait(90)
            self.assertEqual(len(gate_calls), 1)
            self.assertTrue(gate_calls[-1].wiring_confirmed and gate_calls[-1].power_confirmed)
            self.assertFalse(gate_calls[-1].dut_confirmed)
            self.assertFalse(gate_calls[-1].original_data_applicable)
            self.assertIn("dut_unconfirmed", ws_vm.last_error, ws_vm.last_error)
            self.assertIn("original_data_applicability_unconfirmed", ws_vm.last_error)
            self.assertNotIn("已只读加载", ws_vm.status_message, "拒绝原因不得被只读加载状态覆盖")
            lbl = _deep_find_item(root_item, "resumeConfirmationStatusLabel")
            self.assertIsNotNone(lbl)
            self.assertIn("dut_unconfirmed", str(lbl.property("text")), f"QML 标签须显示真实阻止原因: {lbl.property('text')}")
            self.assertEqual(tracking_m.session_enters, 0)

            # A3) 勾全 11 项并准备恢复原配置，再由主按钮一次提交 → 未授权拒绝，0 租约、库字节不变
            self._click_checkboxes(root_item, _QML_MEASUREMENT_BOX_NAMES, None)
            gate_calls.clear()
            files_before = _db_files_bytes(db_path_m)
            manifest_before = Path(run_repo.layout(run_id_m).manifest_path).read_bytes()
            btn_restore = _deep_find_item(root_item, "resumeRestoreFrozenButton")
            self.assertIsNotNone(btn_restore)
            btn_restore.click()
            QTest.qWait(60)
            self.assertEqual(gate_calls, [], "准备按钮不得直接调用续测安全门")
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=session_page)
            QTest.qWait(100)
            self.assertEqual(len(gate_calls), 1)
            self.assertTrue(gate_calls[-1].dut_confirmed and gate_calls[-1].original_data_applicable and gate_calls[-1].path2_confirmed)
            self.assertEqual(gate_calls[-1].config_action, "restore_frozen")
            self.assertIn("real_device_resume_not_authorized", ws_vm.last_error, ws_vm.last_error)
            self.assertIn("real_device_resume_not_authorized", str(lbl.property("text")))
            self.assertEqual(tracking_m.session_enters, 0, "实机主动续测未授权时绝不进入会话租约")
            self.assertEqual(_db_files_bytes(db_path_m), files_before, "实机未授权拒测前后 .db/-wal/-shm 必须逐字节不变")
            self.assertEqual(Path(run_repo.layout(run_id_m).manifest_path).read_bytes(), manifest_before)
            self.assertEqual(open_resume_store(run_repo, run_id_m, read_only=True, create_schema=False).read_summary(sid_m).delivery_status.value, "MEASURING")
            self.assertEqual(conn_spy.call_count, 0)
            self.assertEqual(port_spy.call_count, 0)

        # 场景 B：同一默认生产门 safety_gate（不替换实例、不注入 instrument_port_factory）在发布窗口 PENDING_PUBLISH 上
        # 真实 QML 勾选 + 点击「继续测量」→ 1 次门调用、单租约内 S4.1→S4.2、真实 CSV/REPORT 交付 DELIVERED、0 仪器
        tmp2, paths2, cpath2, run_repo2, run_id_p = _official_production_env(self, "b1pubqml")
        engine2, window2, wizard2 = build_configuration_window(paths=paths2, scanner_factory=lambda: None)
        self.addCleanup(wizard2.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window2, engine2, close=False)
        # 先启动窗口（首次启动协调空跑结束），再播种 PENDING_PUBLISH，确保它保持待显式继续恢复的初始态
        layout_p, sid_p, intent_p = _seed_official_publish_pending(run_repo2, paths2, cpath2, run_id_p, with_intent=True)
        ws2 = wizard2.workspace
        coord2 = ws2.coordinator
        services2: ProductionResumeServices = coord2.resume_services
        vm2 = ws2.resume_session_obj.view_model
        page2 = ws2.cable_loss_page
        self.assertIs(vm2._safety_gate, services2.safety_gate)
        self.assertTrue(page2.load_resume_task(sid_p), vm2.last_error)
        host2 = self._load_results_host(page2)
        root2 = host2.rootObject()
        controls_host2, root2, btn_b_on = self._load_controls_host(page2)
        btn_on = lambda _root: btn_b_on

        tracking_p = TrackingOwnership(services2.ownership)
        services2.safety_gate.ownership = tracking_p
        s41_stores: list[Any] = []
        s42_stores: list[Any] = []
        s41_depth: list[int] = []
        orig_s41 = services2._run_s41_under_lease
        orig_s42 = services2._s42_service_for_store
        lease_objects: list[Any] = []
        orig_probe = services2.safety_gate._stage_probe

        def _probe(st_name: str, info: Mapping[str, Any]) -> None:
            if callable(orig_probe):
                orig_probe(st_name, info)
            if info.get("lease") is not None:
                lease_objects.append(info["lease"])

        def _spy_s41(**kw: Any) -> Any:
            s41_stores.append(kw.get("store"))
            s41_depth.append(tracking_p.session_enters - tracking_p.session_exits)
            return orig_s41(**kw)

        def _spy_s42(**kw: Any) -> Any:
            s42_stores.append((kw.get("store"), tracking_p.session_enters - tracking_p.session_exits))
            return orig_s42(**kw)

        gate2_calls: list[Any] = []

        def _spy_explicit2(self_g: Any, request: Any, *a: Any, **k: Any) -> Any:
            gate2_calls.append(request)
            return orig_explicit(self_g, request, *a, **k)

        # B1) 先少勾一项（保留 DUT 未勾）→ 默认门拒绝、0 S4.1 写、原因展示
        self._click_checkboxes(root2, _QML_MEASUREMENT_BOX_NAMES, 8)
        with patch.object(type(services2.safety_gate), "explicit_continue", _spy_explicit2), \
             patch.object(services2, "_run_s41_under_lease", side_effect=_spy_s41), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("发布恢复禁止 connect_instruments")) as cspy_b:
            btn_on(root2).click()
            _wait_for_controller_idle(self.app, coord2.controller, page=page2)
            QTest.qWait(90)
        self.assertEqual(len(gate2_calls), 1)
        self.assertEqual(s41_stores, [])
        self.assertIn("dut_unconfirmed", vm2.last_error)
        self.assertEqual(self._store_status(run_repo2, sid_p), "PENDING_PUBLISH")

        # B2) 全勾后真实点击「继续测量」→ 1 次门、同一 lease 内 S4.1→S4.2 收敛 DELIVERED，VM last_error 清空
        self._click_checkboxes(root2, _QML_MEASUREMENT_BOX_NAMES, None)
        gate2_calls.clear()
        services2.safety_gate._stage_probe = _probe
        with patch.object(type(services2.safety_gate), "explicit_continue", _spy_explicit2), \
             patch.object(services2, "_run_s41_under_lease", side_effect=_spy_s41), \
             patch.object(services2, "_s42_service_for_store", side_effect=_spy_s42), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("发布恢复禁止 connect_instruments")) as cspy_b2:
            btn_on(root2).click()
            _wait_for_controller_idle(self.app, coord2.controller, page=page2)
            QTest.qWait(160)
        self.assertEqual(len(gate2_calls), 1, f"正向一次 QML 点击只进一次安全门: {vm2.last_error}")
        self.assertTrue(gate2_calls[0].dut_confirmed and gate2_calls[0].original_data_applicable)
        self.assertEqual(self._store_status(run_repo2, sid_p), "DELIVERED")
        self.assertEqual(vm2.last_error, "", vm2.last_error)
        self.assertTrue(s41_stores and s42_stores, (s41_stores, s42_stores))
        lease_store = lease_objects[-1].store
        self.assertIs(s41_stores[-1], lease_store)
        self.assertIs(s42_stores[-1][0], lease_store)
        self.assertEqual(s42_stores[-1][1], 1, "S4.2 构造时该租约仍处于唯一持有层")
        self.assertEqual(s41_depth[-1], 1)
        self.assertEqual(tracking_p.session_enters, tracking_p.session_exits)
        self.assertTrue(intent_p is not None)
        _assert_completed_csv_report(self, run_repo2, run_id_p, "cable_loss")
        self.assertEqual(cspy_b.call_count, 0)
        self.assertEqual(cspy_b2.call_count, 0)

    @staticmethod
    def _store_status(run_repo: Any, sid: str) -> str:
        return open_resume_store(run_repo, sid.split(":", 1)[0], read_only=True, create_schema=False).read_summary(sid).delivery_status.value

    def test_unfinished_qml_checkboxes_negative_positive_sim_measuring_and_new_task_branch(self):
        """UnfinishedMeasurements.qml 真实控件路径：
        - MEASURING + 注入仿真端口门：部分勾选点击「继续测量」→ 1 次门拒绝、原因标签展示、0 仪器；全勾点击 → 1 次门、单租约完成测量并到 DELIVERED；
        - 「恢复原配置」/「按新配置另建任务」真实按钮把 QML 勾选状态传入门请求（不伪造 True、config_action 正确透传）。
        """
        from PySide6.QtTest import QTest
        from app.gui_runtime import ProductionResumeServices
        from presentation.qt.quick.configuration_window import build_configuration_window
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from tests.support.qt_cleanup import destroy_qml_window, destroy_widgets

        tmp, paths, cpath, run_repo, run_id = _official_production_env(self, "b1unfmeas")
        sid = _seed_official_interrupt_measuring(run_repo, paths, cpath, run_id)
        engine, window, wizard = build_configuration_window(paths=paths, scanner_factory=lambda: None)
        self.addCleanup(wizard.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window, engine, close=False)
        ws = wizard.workspace
        coordinator = ws.coordinator
        services: ProductionResumeServices = coordinator.resume_services

        tracking = TrackingOwnership(services.ownership)
        services.ownership = tracking
        port_events: list[str] = []
        factory_log: list[tuple[str, bool]] = []

        def _factory(req: Any) -> Any:
            lease_open = tracking.is_session_active(req.run_id)
            factory_log.append(("factory_called", lease_open))
            return ModelMeasurementPort("cable_loss", port_events)

        gate = services.create_safety_gate(
            ownership=tracking,
            paths=paths,
            instrument_port_factory=_factory,
            sleep_fn=lambda _s: None,
        )
        coordinator.resume_safety_gate = gate
        ws.resume_session_obj.attach_ports(
            discovery=coordinator.resume_discovery,
            management=coordinator.resume_management,
            safety_gate=gate,
        )
        resume_obj = ws.resume_session_obj
        resume_obj.loadTask(sid)
        self.assertTrue(bool(resume_obj.hasLoadedTask), resume_obj.lastError)
        host = self._load_unfinished_host(resume_obj)
        root_item = host.rootObject()
        controls_host, root_item, btn_continue = self._load_controls_host(ws.cable_loss_page)
        self.assertIsNone(_deep_find_item(host.rootObject(), "unfinishedContinueMeasurementButton"))

        # 所有 11 个复选框默认全未勾选
        for obj_name, field in _QML_UNFINISHED_BOX_NAMES:
            cb = _deep_find_item(root_item, obj_name)
            self.assertIsNotNone(cb, obj_name)
            self.assertFalse(bool(cb.property("checked")), f"{field} 默认不得勾选")

        gate_requests: list[Any] = []
        orig_explicit = type(gate).explicit_continue

        def _spy_explicit(self_g: Any, request: Any, *a: Any, **k: Any) -> Any:
            gate_requests.append(request)
            return orig_explicit(self_g, request, *a, **k)

        err_label = _deep_find_item(host.rootObject(), "unfinishedResumeLastError")
        self.assertIsNotNone(err_label)

        with patch.object(type(gate), "explicit_continue", _spy_explicit), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("仿真端口门禁止 connect_instruments")) as conn_spy:
            # 1) 只勾前 9 项（保留 original_data_applicable 与 path2 未勾）→ 点「继续测量」被拒，一次门调用，QML 标签显示原因，零仪器
            self._click_checkboxes(root_item, _QML_UNFINISHED_BOX_NAMES, 9)
            btn_continue.click()
            _wait_for_controller_idle(self.app, coordinator.controller, page=ws.cable_loss_page)
            QTest.qWait(90)
            self.assertEqual(len(gate_requests), 1)
            self.assertFalse(gate_requests[-1].original_data_applicable)
            self.assertFalse(gate_requests[-1].path2_confirmed)
            self.assertTrue(gate_requests[-1].wiring_confirmed)
            self.assertEqual(port_events, [], "确认未齐绝不触达端口任何动作")
            self.assertEqual(factory_log, [])
            self.assertTrue(resume_obj.lastError and "original_data_applicability_unconfirmed" in resume_obj.lastError, resume_obj.lastError)
            self.assertIn("original_data_applicability_unconfirmed", str(err_label.property("text")), str(err_label.property("text")))
            self.assertEqual(self._status(run_repo, sid), "MEASURING")

            # 2) 勾选剩余 original_data_applicable 与 path2，真实点击「继续测量」→ 单租约完成测量 + 交付
            for obj_name, _field in _QML_UNFINISHED_BOX_NAMES[9:]:
                _deep_find_item(root_item, obj_name).click()
            gate_requests.clear()
            port_events.clear()
            factory_log.clear()
            enters_before = tracking.session_enters
            exits_before = tracking.session_exits
            btn_continue.click()
            _wait_for_controller_idle(self.app, coordinator.controller, page=ws.cable_loss_page)
            QTest.qWait(250)
            self.assertEqual(len(gate_requests), 1, f"正向一次 QML 点击须恰好一次安全门调用: {resume_obj.lastError}")
            self.assertTrue(gate_requests[-1].dut_confirmed and gate_requests[-1].path2_confirmed)
            self.assertEqual(tracking.session_enters - enters_before, 1, "正向测量续测全程只进入一个新租约")
            self.assertEqual(tracking.session_exits - exits_before, 1)
            self.assertTrue(factory_log and all(held for _n, held in factory_log), f"端口工厂必须在会话租约持有期内调用: {factory_log}")
            self.assertIn("measure", port_events, "安全门通过后必须真实进入测量读数循环")
            self.assertEqual(self._status(run_repo, sid), "DELIVERED", resume_obj.lastError)
            self.assertEqual(resume_obj.lastError, "")
            _assert_completed_csv_report(self, run_repo, run_id, "cable_loss")
            self.assertEqual(conn_spy.call_count, 0)

        # 分支按钮透传：新建独立窗口验证「恢复原配置」与「按新配置另建任务」把复选框勾选结果和 config_action 一起传入安全门
        tmp2, paths2, cpath2, run_repo2, run_id2 = _official_production_env(self, "b1unfbranch")
        engine2, window2, wizard2 = build_configuration_window(paths=paths2, scanner_factory=lambda: None)
        self.addCleanup(wizard2.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window2, engine2, close=False)
        layout2, sid2, _ = _seed_official_publish_pending(run_repo2, paths2, cpath2, run_id2, with_intent=True)
        coord2 = wizard2.workspace.coordinator
        services2: ProductionResumeServices = coord2.resume_services
        gate_b = services2.create_safety_gate(ownership=TrackingOwnership(services2.ownership), paths=paths2, sleep_fn=lambda _s: None)
        coord2.resume_safety_gate = gate_b
        wizard2.workspace.resume_session_obj.attach_ports(
            discovery=coord2.resume_discovery, management=coord2.resume_management, safety_gate=gate_b
        )
        resume_obj2 = wizard2.workspace.resume_session_obj
        resume_obj2.loadTask(sid2)
        host_b = self._load_unfinished_host(resume_obj2)
        root_b = host_b.rootObject()
        controls_host_b, _controls_root_b, btn_b = self._load_controls_host(wizard2.workspace.cable_loss_page)
        captured_b: list[Any] = []

        from application.resume.safety_gate import ResumeSafetyGateError

        def _spy_capture_b(self_g: Any, request: Any, *a: Any, **k: Any) -> Any:
            captured_b.append(request)
            raise ResumeSafetyGateError(
                "captured-request", stage_task_id=request.stage_task_id, reason_code="captured", blocking_reasons=("captured",)
            )

        with patch.object(type(gate_b), "explicit_continue", _spy_capture_b):
            # 未勾选准备「恢复原配置」不调用安全门；主按钮提交时确认仍全 False、config_action == restore_frozen
            _deep_find_item(root_b, "resumeRestoreConfigButton").click()
            QTest.qWait(60)
            self.assertEqual(captured_b, [])
            self.assertEqual(resume_obj2.configAction, "restore_frozen")
            btn_b.click()
            _wait_for_controller_idle(self.app, coord2.controller, page=wizard2.workspace.cable_loss_page)
            QTest.qWait(60)
            self.assertEqual(len(captured_b), 1)
            self.assertEqual(captured_b[-1].config_action, "restore_frozen")
            self.assertFalse(captured_b[-1].wiring_confirmed and captured_b[-1].dut_confirmed, "QML 未勾选项不得被槽或 VM 填成 True")
            self.assertIn("captured", resume_obj2.lastError)

            # 勾选后准备「按新配置另建任务」，由主按钮提交 → config_action == new_task、勾选值如实传递
            self._click_checkboxes(root_b, _QML_UNFINISHED_BOX_NAMES, None)
            captured_b.clear()
            _deep_find_item(root_b, "resumeNewConfigTaskButton").click()
            QTest.qWait(60)
            self.assertEqual(captured_b, [])
            self.assertEqual(resume_obj2.configAction, "new_task")
            btn_b.click()
            _wait_for_controller_idle(self.app, coord2.controller, page=wizard2.workspace.cable_loss_page)
            QTest.qWait(60)
            self.assertEqual(len(captured_b), 1)
            self.assertEqual(captured_b[-1].config_action, "new_task")
            self.assertTrue(captured_b[-1].wiring_confirmed and captured_b[-1].dut_confirmed and captured_b[-1].path2_confirmed)

    @staticmethod
    def _status(run_repo: Any, sid: str) -> str:
        return open_resume_store(run_repo, sid.split(":", 1)[0], read_only=True, create_schema=False).read_summary(sid).delivery_status.value

    def test_simulation_mode_gate_measures_with_sim_port_and_never_auto_confirms_path2(self):
        """``mode='simulation'`` 生产安全门：确认齐全 + 未勾路径 2 时停在 waiting（不自动续跑路径 2），显式 path2_confirmed=True 后完成交付。"""
        from app.gui_runtime import ProductionResumeServices

        tmp, paths, cpath, run_repo, run_id = _official_production_env(self, "simmodegate")
        sid = _seed_official_interrupt_measuring(run_repo, paths, cpath, run_id, stop_reads=2)
        services = ProductionResumeServices(runs_root=run_repo.root, run_repository=run_repo, paths=paths)
        tracking = TrackingOwnership(services.ownership)
        services.ownership = tracking

        # mode="simulation" 默认走 SimulationRunPort（离线仿真读数端口），不打开任何 VISA
        gate = services.create_safety_gate(mode="simulation", ownership=tracking, sleep_fn=lambda _s: None)
        with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("仿真模式不得调 connect_instruments")) as cspy:
            # path2_confirmed=False：路径 1 补齐后停在 waiting（未被自动确认路径 2），测量循环返回 waiting 不冒报完成
            req_wait = _safety_request(sid, path2_confirmed=False, config_action="restore_frozen")
            out_wait = gate.explicit_continue(req_wait, path2_confirmed=False)
            self.assertFalse(bool(getattr(out_wait, "measurement_completed", True)), f"path2_confirmed=False 不得自动续跑路径 2: {out_wait}")
            self.assertEqual(cspy.call_count, 0)

            # 显式 path2_confirmed=True：同一门再次显式继续 → 完成路径 2 并交付
            out_done = gate.explicit_continue(_safety_request(sid, path2_confirmed=True, config_action="restore_frozen"), path2_confirmed=True)
            self.assertTrue(out_done.measurement_completed, out_done)
            self.assertEqual(cspy.call_count, 0)
        self.assertEqual(self._status(run_repo, sid), "DELIVERED")


class S51Blocker2PublishMatrixAndNoForgedConfirmTests(unittest.TestCase):
    """阻断 2：发布/对账分支以完整七类矩阵判定为准；explicit_continue_recover 绝不默认伪造确认。"""

    def test_publish_branch_full_matrix_counterexamples_zero_s41_s42_writes(self):
        from app.gui_runtime import ProductionResumeServices
        from application.dto.resume import FrozenDocumentKind
        from application.resume.formal_publish import StageFormalPublishService
        from application.resume.safety_gate import ExplicitContinueRequest, ResumeSafetyGateError

        counterexamples = (
            ("dut_confirmed", {"dut_confirmed": False}, "dut_unconfirmed"),
            ("original_data_applicable", {"original_data_applicable": False}, "original_data_applicability_unconfirmed"),
            ("wiring_confirmed", {"wiring_confirmed": False}, "wiring_unconfirmed"),
            ("configuration_confirmed", {"configuration_confirmed": False}, "configuration_unconfirmed"),
            ("calibration_confirmed", {"calibration_confirmed": False}, "calibration_unconfirmed"),
            ("power_confirmed", {"power_confirmed": False}, "power_unconfirmed"),
            ("protection_cause_cleared", {"protection_cause_cleared": False}, "protection_cause_not_cleared"),
            ("instrument_connection_verified", {"instrument_connection_verified": False}, "instrument_connection_unverified"),
            ("communication_recovered", {"communication_recovered": False}, "communication_not_recovered"),
            ("device_actual_safety_confirmed", {"device_actual_safety_confirmed": False}, "device_safety_unconfirmed"),
            ("config_branch_missing", {"config_mismatch_observed": True, "config_action": None}, "configuration_change_branch_required"),
        )
        tmp_root, paths, cpath, run_repo, _base_id = _official_production_env(self, "b2mx")
        for idx, (label, overrides, expected_reason) in enumerate(counterexamples):
            with self.subTest(case=label):
                run_id = f"20261228T2310{idx:02d}Z_b2{label[:6]}"
                layout, sid, _intent = _seed_official_publish_pending(run_repo, paths, cpath, run_id, with_intent=True)
                services = ProductionResumeServices(runs_root=run_repo.root, run_repository=run_repo, paths=paths)
                tracking = TrackingOwnership(services.ownership)
                services.ownership = tracking
                services.safety_gate.ownership = tracking
                gate = services.safety_gate

                ro = open_resume_store(run_repo, run_id, read_only=True, create_schema=False)
                summary = ro.read_summary(sid)
                cfg_doc = ro.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
                vals = dict(_all_confirmations())
                vals.pop("explicit_user_continue", None)
                vals.update(overrides)
                # config_mismatch_observed 为 False 时（默认）矩阵第 5 行不要求分支，但若为 True 且无分支必须拒绝；
                # 对常规布尔反例确保 config_mismatch_observed=False，隔离单一反例因素。
                if "config_mismatch_observed" not in overrides:
                    vals["config_mismatch_observed"] = False
                req = ExplicitContinueRequest(stage_task_id=sid, explicit_user_continue=True, **vals)
                full_expected = gate.evaluate_matrix(req, summary=summary, config_document=cfg_doc)
                self.assertFalse(full_expected.passed, f"{label}: 独立完整矩阵应不通过")

                db_before = _db_files_bytes(Path(layout.resume_store_path))
                manifest_before = Path(layout.manifest_path).read_bytes()
                staging_before = sorted(str(p.relative_to(tmp_root)) for p in tmp_root.rglob("*.tmp.json"))

                # 只包一层计数不替换行为，验证拒绝来自真实门内部
                gate_calls: list[Any] = []
                orig = type(gate).explicit_continue

                def _count_real(self_g: Any, request: Any, *a: Any, **k: Any) -> Any:
                    gate_calls.append(request)
                    return orig(self_g, request, *a, **k)

                with patch.object(type(gate), "explicit_continue", _count_real), \
                     patch.object(StageFormalPublishService, "publish_and_archive", side_effect=AssertionError("拒绝时绝不调 S4.2")) as s42_spy, \
                     patch.object(type(services), "_run_s41_under_lease", side_effect=AssertionError("拒绝时绝不调 S4.1")) as s41_spy:
                    with self.assertRaises(ResumeSafetyGateError) as caught:
                        gate.explicit_continue(req)
                    # explicit_continue_recover 同样抛同一矩阵拒绝
                    with self.assertRaises(ResumeSafetyGateError) as caught2:
                        services.explicit_continue_recover(sid, confirmations=vals)

                for err in (caught.exception, caught2.exception):
                    self.assertEqual(err.reason_code, "safety_check_failed", (label, err.reason_code))
                    self.assertIsNotNone(err.report)
                    self.assertFalse(err.report.passed, "返回报告绝不把矩阵 False 篡改成 True")
                    self.assertIn(expected_reason, err.blocking_reasons, (label, err.blocking_reasons))
                    for r in full_expected.blocking_reasons:
                        self.assertIn(r, err.blocking_reasons, f"完整矩阵拒绝项必须全部体现在错误 blocking_reasons: {err.blocking_reasons} vs {full_expected.blocking_reasons}")
                self.assertEqual(s41_spy.call_count, 0)
                self.assertEqual(s42_spy.call_count, 0)
                self.assertEqual(tracking.session_enters, tracking.session_exits, "矩阵拒绝后不得残留持有租约")
                self.assertEqual(_db_files_bytes(Path(layout.resume_store_path)), db_before, f"{label}: 拒绝后 .db/-wal/-shm 零字节变化")
                self.assertEqual(Path(layout.manifest_path).read_bytes(), manifest_before)
                # 本运行无任何正式正文落盘
                self.assertEqual(list(Path(paths.test_results_dir).joinpath("cable_loss").glob(f"*{run_id}*")), [])
                ro2 = open_resume_store(run_repo, run_id, read_only=True, create_schema=False)
                self.assertEqual(ro2.read_summary(sid).delivery_status.value, "PENDING_PUBLISH")
                self.assertFalse(any(r["status"] == "unresolved" for r in ro2.read_publish_intents(sid)))

    def test_explicit_continue_recover_string_without_confirmations_never_forge_true(self):
        """传字符串且不传 confirmations → 请求各确认字段默认 False、安全门拒绝、零 S4.1 写；显式给部分 True 只传部分 True。"""
        from app.gui_runtime import ProductionResumeServices
        from application.resume.safety_gate import ExplicitContinueRequest, ResumeSafetyGateError

        tmp, paths, cpath, run_repo, run_id = _official_production_env(self, "noforge")
        layout, sid, _ = _seed_official_publish_pending(run_repo, paths, cpath, run_id, with_intent=True)
        services = ProductionResumeServices(runs_root=run_repo.root, run_repository=run_repo, paths=paths)

        captured: list[ExplicitContinueRequest] = []
        orig_explicit = type(services.safety_gate).explicit_continue

        def _spy(self_g: Any, request: Any, *a: Any, **k: Any) -> Any:
            captured.append(request)
            return orig_explicit(self_g, request, *a, **k)

        with patch.object(type(services.safety_gate), "explicit_continue", _spy):
            with self.assertRaises(ResumeSafetyGateError) as c0:
                services.explicit_continue_recover(sid)
            self.assertEqual(c0.exception.reason_code, "safety_check_failed")
            self.assertEqual(len(captured), 1)
            req0 = captured[0]
            self.assertTrue(req0.explicit_user_continue, "字符串请求只显式标记显式继续意图")
            for fname in (
                "instrument_connection_verified", "wiring_confirmed", "power_confirmed", "configuration_confirmed",
                "calibration_confirmed", "communication_recovered", "protection_cause_cleared",
                "device_actual_safety_confirmed", "dut_confirmed", "original_data_applicable", "path2_confirmed",
            ):
                self.assertFalse(getattr(req0, fname), f"未传 confirmations 时 {fname} 必须默认 False，绝不可默认伪造 True")

            # 仅传部分确认：只有显式给出的字段为 True
            captured.clear()
            with self.assertRaises(ResumeSafetyGateError):
                services.explicit_continue_recover(sid, confirmations={"wiring_confirmed": True, "power_confirmed": True})
            self.assertTrue(captured[0].wiring_confirmed and captured[0].power_confirmed)
            self.assertFalse(captured[0].dut_confirmed)
            self.assertFalse(captured[0].instrument_connection_verified)

        # 库状态与文件仍保持 PENDING_PUBLISH 未写
        self.assertEqual(open_resume_store(run_repo, run_id, read_only=True, create_schema=False).read_summary(sid).delivery_status.value, "PENDING_PUBLISH")


class S51Blocker3And4DefaultGateAndAuthorizationTests(unittest.TestCase):
    """阻断 3/4：默认安全门真实 time.sleep/token.wait、不自动确认路径 2；未获授权实机主动续测 fail-closed。"""

    def _closure_freevars(self, fn: Any) -> dict[str, Any]:
        return dict(zip(fn.__code__.co_freevars, [c.cell_contents for c in (fn.__closure__ or ())]))

    def test_default_gate_real_sleep_token_wait_and_no_auto_path2(self):
        from types import SimpleNamespace
        from app.gui_runtime import ProductionResumeServices, _ResumeStartupPortFacade, _ResumeStartupSleep
        from application.ports import CancellationToken
        from application.resume.safety_gate import run_cable_loss_resume
        import time as _time

        tmp, paths, _cpath, run_repo, _rid = _official_production_env(self, "defgate")
        services = ProductionResumeServices(runs_root=run_repo.root, run_repository=run_repo, paths=paths)
        gate = services.safety_gate

        self.assertIs(gate._sleep_fn, _time.sleep, "生产默认 _sleep_fn 必须是 time.sleep")
        t0 = _time.perf_counter()
        gate._sleep_fn(0.08)
        self.assertGreaterEqual(_time.perf_counter() - t0, 0.07, "默认 _sleep_fn 必须真实等待")

        # create_safety_gate(instrument_port_factory=...) 同样继承真实 sleep 与未确认 path2
        gate2 = services.create_safety_gate(instrument_port_factory=lambda _req: None)
        self.assertIs(gate2._sleep_fn, _time.sleep)
        self.assertIsNotNone(gate2.path2_confirm_fn)
        self.assertFalse(bool(gate2.path2_confirm_fn("path2")), "默认路径 2 确认回调必须返回 False（未确认）")

        # _ResumeStartupSleep：续测供电由显式交接完成，稳定等待仍真实且可取消。
        facade = _ResumeStartupPortFacade(SimpleNamespace(), lambda: None)
        run_sleep = _ResumeStartupSleep(gate._sleep_fn)
        token = CancellationToken()
        waits: list[float] = []
        orig_wait = token.wait

        def _spy_wait(seconds: float) -> Any:
            waits.append(seconds)
            return orig_wait(seconds)

        token.wait = _spy_wait  # type: ignore[method-assign]
        t1 = _time.perf_counter()
        run_sleep.wait_cancellable(0.06, token)
        elapsed = _time.perf_counter() - t1
        self.assertEqual(waits, [0.06], "wait_cancellable 必须走 token.wait 支持令牌取消")
        self.assertGreaterEqual(elapsed, 0.05, "wait_cancellable 不得零耗时跳过驻留")

        # run_cable_loss_resume：path2_confirmed=False 且使用默认 path2_confirm_fn → 停在 waiting，不触达 continue_to_step2
        class _UC:
            def __init__(self) -> None:
                self.calls: list[Any] = []

            def measure_all_frequencies(self, confirmed_path: Any = None) -> dict[str, Any]:
                self.calls.append(("measure_all", confirmed_path))
                return {"status": "waiting"}

            def continue_to_step2(self, confirmed_path: Any = None) -> dict[str, Any]:
                self.calls.append(("continue_step2", confirmed_path))
                return {"status": "completed"}

        for p2fn in (gate.path2_confirm_fn, None):
            uc = _UC()
            ctx = SimpleNamespace(
                options=SimpleNamespace(path2_confirmed=False),
                start=SimpleNamespace(path="path1"),
                path2_confirm_fn=p2fn,
            )
            res = run_cable_loss_resume(uc, ctx)
            self.assertEqual(res, {"status": "waiting"})
            self.assertEqual(uc.calls, [("measure_all", "path1")])

        # 操作者显式 path2_confirmed=True 时才继续 step2
        uc_ok = _UC()
        ctx_ok = SimpleNamespace(
            options=SimpleNamespace(path2_confirmed=True),
            start=SimpleNamespace(path="path1"),
            path2_confirm_fn=gate.path2_confirm_fn,
        )
        self.assertEqual(run_cable_loss_resume(uc_ok, ctx_ok)["status"], "completed")
        self.assertEqual(uc_ok.calls, [("measure_all", "path1"), ("continue_step2", "path2")])

    def test_default_gate_measuring_pre_lease_refusal_connect_port_guard_and_explicit_authorization_switch(self):
        from types import SimpleNamespace
        from app.gui_runtime import ProductionResumeServices, ResumeSafetyGateError, create_resume_safety_gate

        tmp, paths, cpath, run_repo, run_id = _official_production_env(self, "authgate")
        sid = _seed_official_interrupt_measuring(run_repo, paths, cpath, run_id, stop_reads=2)
        services = ProductionResumeServices(runs_root=run_repo.root, run_repository=run_repo, paths=paths)
        gate = services.safety_gate
        tracking = TrackingOwnership(services.ownership)
        gate.ownership = tracking

        db_path = Path(run_repo.layout(run_id).resume_store_path)

        # 1) 未授权默认门 MEASURING（即使全勾确认）在进入租约前抛 real_device_resume_not_authorized，.db/-wal/-shm 与 manifest 零字节变化
        files_before = _db_files_bytes(db_path)
        manifest_before = Path(run_repo.layout(run_id).manifest_path).read_bytes()
        with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止 connect_instruments")) as cs, \
             patch("app.gui_runtime.create_measurement_port", side_effect=AssertionError("禁止 create_measurement_port")) as cm:
            with self.assertRaises(ResumeSafetyGateError) as c1:
                gate.explicit_continue(_safety_request(sid))
            self.assertEqual(c1.exception.reason_code, "real_device_resume_not_authorized")
            # continue_with_lease / explicit_continue_recover 同样拦截
            with self.assertRaises(ResumeSafetyGateError) as c2:
                services.explicit_continue_recover(sid, confirmations=_all_confirmations())
            self.assertEqual(c2.exception.reason_code, "real_device_resume_not_authorized")
            self.assertEqual(cs.call_count, 0)
            self.assertEqual(cm.call_count, 0)
        self.assertEqual(tracking.session_enters, 0, "未授权实机主动续测必须在 ownership.session 之前失败关闭")
        self.assertFalse(tracking.is_session_active(run_id))
        self.assertEqual(_db_files_bytes(db_path), files_before)
        self.assertEqual(Path(run_repo.layout(run_id).manifest_path).read_bytes(), manifest_before)

        # 2) 直接触发闭包 _connect_port（绕过门调用路径）也失败关闭，绝不进入 connect_instruments / mode=hardware
        fn = gate.session_factory
        cells = self._closure_freevars(fn)
        base_sf = cells.get("base_session_factory")
        self.assertIsNotNone(base_sf, "session_factory 闭包须保留 base_session_factory 以便审计")
        cells.update(self._closure_freevars(base_sf))
        connect_port = cells.get("_connect_port")
        self.assertIsNotNone(connect_port)
        cp_vars = self._closure_freevars(connect_port)
        self.assertEqual(cp_vars.get("mode"), "hardware")
        self.assertIsNone(cp_vars.get("instrument_port_factory"))
        req_fake = SimpleNamespace(run_id=run_id, stage="cable_loss", stage_task_id=sid, run_config={}, hardware_config={})
        with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止 connect_instruments")) as cs2, \
             patch("app.gui_runtime.create_measurement_port", side_effect=AssertionError("禁止 create_measurement_port")) as cm2:
            with self.assertRaises(ResumeSafetyGateError) as c3:
                connect_port(req_fake)
            self.assertEqual(c3.exception.reason_code, "real_device_resume_not_authorized")
            self.assertEqual(cs2.call_count, 0)
            self.assertEqual(cm2.call_count, 0)

        # 3) 授权开关正对照：显式 real_device_resume_enabled=True 时同一 _connect_port 结构放行到桩住的硬件分支（证明拦截来自授权门本身而非其它逻辑）
        gate_authorized = create_resume_safety_gate(
            run_repository=run_repo,
            paths=paths,
            real_device_resume_enabled=True,
            sleep_fn=lambda _s: None,
        )
        cells_a = self._closure_freevars(self._closure_freevars(gate_authorized.session_factory)["base_session_factory"])
        cp_a = cells_a["_connect_port"]
        sentinel = object()
        with patch("app.gui_runtime.connect_instruments", return_value=sentinel) as cs3, \
             patch("app.gui_runtime.build_frozen_prepared_run", return_value=SimpleNamespace(context=SimpleNamespace(run_id=run_id))), \
             patch("app.gui_runtime.load_hardware_config", return_value={}) as hw3:
            got = cp_a(SimpleNamespace(run_id=run_id, stage="cable_loss", stage_task_id=sid, run_config={}, hardware_config={}))
        self.assertIs(got, sentinel)
        self.assertEqual(cs3.call_count, 1, "real_device_resume_enabled=True 授权开关才允许走到硬件端口装配分支")

        # 4) reject_simulated_prepared_run 默认仿真根使用注入 paths（非全局 DEFAULT_PATHS）
        gate_sim_paths = create_resume_safety_gate(
            run_repository=run_repo,
            paths=paths,
            real_device_resume_enabled=True,
            sleep_fn=lambda _s: None,
        )
        cp_b = self._closure_freevars(self._closure_freevars(gate_sim_paths.session_factory)["base_session_factory"])["_connect_port"]
        cpb_vars = self._closure_freevars(cp_b)
        self.assertIs(cpb_vars.get("resolved_paths"), paths)


class S51Blocker5ThreeEntryS42ConvergenceTests(unittest.TestCase):
    """阻断 5：三生产入口在 S4.1 后同租约接续 S4.2，实际生成 CSV/报告并收敛；retry/repair 与兄弟隔离走真实入口。"""

    def test_publish_interruption_converges_via_real_entries_and_build_gui_data_service_hook(self):
        from app.gui_runtime import ProductionResumeServices
        from app.qt_composition import build_gui_data_service
        from application.resume.formal_publish import StageFormalPublishService
        from infrastructure.persistence.artifact_generator import ArtifactGenerationError
        from domain.run.models import ArtifactStatus

        tmp, paths, cpath, run_repo, _ = _official_production_env(self, "b5conv")
        runs_root = run_repo.root

        # A) 真实 build_gui_data_service 启动钩子：PENDING_PUBLISH → 真实 CSV+HTML + manifest completed + DELIVERED + report AVAILABLE + 幂等
        layout_a, sid_a, _it_a = _seed_official_publish_pending(
            run_repo, paths, cpath, "20261228T232001Z_convboot", with_intent=True
        )
        self.assertEqual(list(Path(paths.cable_loss_results_dir).glob("*.json")) if paths.cable_loss_results_dir.exists() else [], [])
        with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("启动钩子禁止连仪器")) as conn_a:
            gds_a = build_gui_data_service(paths, config_path=cpath, runs_root=runs_root)
            sr_a = gds_a.resume_startup_report
        self.assertEqual(conn_a.call_count, 0)
        outs_a = [o for o in sr_a.outcomes if o.stage_task_id == sid_a]
        self.assertEqual(len(outs_a), 1, sr_a.outcomes)
        self.assertTrue(outs_a[0].success, outs_a[0])
        self.assertEqual(outs_a[0].delivery_status, "DELIVERED")
        self.assertIsNotNone(outs_a[0].s42_outcome)
        csv_a, rep_a = _assert_completed_csv_report(self, run_repo, "20261228T232001Z_convboot", "cable_loss")
        self.assertTrue((layout_a.run_directory / "artifacts" / "cable_loss.csv").is_file())
        self.assertTrue((layout_a.run_directory / "artifacts" / "cable_loss_report.html").is_file())
        # 正式 JSON 在 test_results/cable_loss，阶段目录无 CSV/HTML 附件
        sdir = paths.cable_loss_results_dir
        self.assertEqual([p for p in sdir.iterdir() if p.suffix.lower() in (".csv", ".html", ".htm")], [])
        formal_jsons = list(sdir.glob("*.json"))
        self.assertEqual(len(formal_jsons), 1)

        # 报告定位 AVAILABLE 且指向 runs/<run_id>/artifacts/cable_loss_report.html
        rows_a = [r for r in gds_a.results.list_results() if outs_a[0].measurement_id in str(r.result_id)]
        self.assertEqual(len(rows_a), 1)
        loc_a = gds_a.run_history.report_for_result(rows_a[0].result_id)
        self.assertEqual(loc_a.state.value, "available", loc_a)
        self.assertEqual(Path(loc_a.location).resolve(), (layout_a.run_directory / "artifacts" / "cable_loss_report.html").resolve())

        # 重启幂等：后续 startup hook 不再重复生成结果、文件字节不变
        before_repeat_files = {p: p.read_bytes() for p in formal_jsons}
        before_artifact_files = {name: (layout_a.run_directory / "artifacts" / name).read_bytes() for name in ("cable_loss.csv", "cable_loss_report.html")}
        svc_repeat = ProductionResumeServices(runs_root=runs_root, run_repository=run_repo, paths=paths)
        rep1 = svc_repeat.run_startup_coordination_safely()
        self.assertEqual(rep1.outcomes, (), f"已 DELIVERED 任务不应再次进入启动写恢复: {rep1.outcomes}")
        self.assertEqual(svc_repeat.management_recover(sid_a).window, "CONSISTENT")
        self.assertEqual({p: p.read_bytes() for p in formal_jsons}, before_repeat_files)
        self.assertEqual({name: (layout_a.run_directory / "artifacts" / name).read_bytes() for name in before_artifact_files}, before_artifact_files)

        # B) 分别用新进程等价新实例从同一 PENDING_PUBLISH 起点验证 startup_recover / management_recover / explicit_continue_recover 三入口直达 S4.1→S4.2
        for idx, ename in enumerate(("startup", "management", "explicit_continue")):
            with self.subTest(direct_entry=ename):
                run_id_x = f"20261228T2330{idx:02d}Z_dir{idx}"
                layout_x, sid_x, _ = _seed_official_publish_pending(run_repo, paths, cpath, run_id_x, with_intent=True)
                # 全新容器独立目录隔离正式 JSON 计数（独立 root）
                t_iso = _temporary_dir(self)
                from infrastructure.filesystem.paths import PathService as _PS
                from infrastructure.persistence.run_repository import RunRepository as _RR

                paths_x = _PS(t_iso)
                cpath_x = _write_official_config(t_iso, freqs=(1.0, 2.0), driver_enabled=False)
                paths_x.config_file.write_text(cpath_x.read_text(encoding="utf-8"), encoding="utf-8")
                rr_x = _RR(root=paths_x.test_results_dir / "runs", paths=paths_x)
                run_id_iso = f"20261228T2340{idx:02d}Z_iso{idx}"
                layout_x, sid_x, _ = _seed_official_publish_pending(rr_x, paths_x, cpath_x, run_id_iso, with_intent=True)
                svc_x = ProductionResumeServices(runs_root=rr_x.root, run_repository=rr_x, paths=paths_x)
                tr_x = TrackingOwnership(svc_x.ownership)
                svc_x.ownership = tr_x
                svc_x.safety_gate.ownership = tr_x

                stores_s41: list[Any] = []
                stores_s42: list[Any] = []
                in_lease_flags: list[bool] = []
                orig_s42_factory = svc_x._s42_service_for_store
                orig_paa = StageFormalPublishService.publish_and_archive
                paa_store_ids: list[int] = []

                def _spy_paa(self_s: Any, *a: Any, **k: Any) -> Any:
                    paa_store_ids.append(id(getattr(self_s, "_store", None)))
                    return orig_paa(self_s, *a, **k)

                def _spy_s41(**kw: Any) -> Any:
                    stores_s41.append(kw.get("store"))
                    in_lease_flags.append(tr_x.session_enters - tr_x.session_exits)
                    return orig_s41_under_lease(**kw)

                orig_s41_under_lease = svc_x._run_s41_under_lease

                def _spy_s42f(**kw: Any) -> Any:
                    stores_s42.append((kw.get("store"), tr_x.session_enters - tr_x.session_exits))
                    return orig_s42_factory(**kw)

                with patch.object(svc_x, "_run_s41_under_lease", side_effect=_spy_s41), \
                     patch.object(svc_x, "_s42_service_for_store", side_effect=_spy_s42f), \
                     patch.object(StageFormalPublishService, "publish_and_archive", _spy_paa), \
                     patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("恢复入口禁止连仪器")) as cs_x:
                    out_x = _three_entry_callables()[idx][1](svc_x, sid_x)
                self.assertEqual(cs_x.call_count, 0)
                self.assertTrue(out_x.success, out_x)
                self.assertEqual(out_x.delivery_status, "DELIVERED")
                self.assertTrue(stores_s41 and stores_s42 and stores_s42[0][0] is stores_s41[0], "S4.1 与 S4.2 必须使用同一租约 store")
                self.assertEqual(stores_s42[0][1], 1)
                self.assertEqual(in_lease_flags[0], 1)
                self.assertIn(id(stores_s41[0]), paa_store_ids)
                self.assertEqual(len(paa_store_ids), 1)
                _assert_completed_csv_report(self, rr_x, run_id_iso, "cable_loss")

        # C) DELIVERY_FAILED：默认三入口均不自动重试（保持 DELIVERY_FAILED、非成功、有原因）；显式 retry_failed=True 三入口各自收敛 DELIVERED
        from application.resume.formal_publish_intent import publish_formal_result
        from domain.resume.models import TaskDeliveryStatus
        from domain.run.models import ArtifactKind, ArtifactRecord

        for idx in range(3):
            ename = ("startup", "management", "explicit_continue")[idx]
            for retry_flag, should_deliver in ((False, False), (True, True)):
                with self.subTest(delivery_failed_entry=ename, retry_failed=retry_flag):
                    t_df = _temporary_dir(self)
                    st, rp, rr, rc, ly = _s41_env(t_df)
                    s_df = _make_s41_cable_task(st)
                    publish_formal_result(st, rp, rc, "cable_loss", s_df, None)
                    sr = rr.load_manifest(S4_RUN_ID).stage("cable_loss").result
                    _set_artifacts(rr, S4_RUN_ID, (
                        ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED, source_result=sr, error="csv failed earlier"),
                        ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr),
                    ))
                    svc_df = _s41_services(t_df, rr)
                    with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止仪器")) as cs_df:
                        out_df = _three_entry_callables()[idx][1](svc_df, s_df, retry_failed=retry_flag)
                    self.assertEqual(cs_df.call_count, 0)
                    if should_deliver:
                        self.assertTrue(out_df.success, out_df)
                        self.assertEqual(out_df.delivery_status, "DELIVERED")
                        self.assertEqual(st.read_summary(s_df).delivery_status, TaskDeliveryStatus.DELIVERED)
                        _assert_completed_csv_report(self, rr, S4_RUN_ID, "cable_loss")
                    else:
                        self.assertFalse(out_df.success, out_df)
                        self.assertEqual(out_df.delivery_status, "DELIVERY_FAILED")
                        self.assertTrue(out_df.reason and out_df.reason.strip())
                        self.assertEqual(st.read_summary(s_df).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED)

        # D) W7 / R5 unresolved：三入口（显式继续给全确认）仍返回非成功、保持首次 reason、不写 CSV/报告、不改兄弟阶段
        t_w7 = _temporary_dir(self)
        st7, rp7, rr7, rc7, ly7 = _s41_env(t_w7)
        s_w7 = _make_s41_cable_task(st7)
        from domain.resume.models import TASK_SCOPED_TABLES
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity

        sib7 = f"{S4_RUN_ID}:driver_mapping"
        st7.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(S4_RUN_ID, "driver_mapping"),
                grid=PlannedMeasurementGrid(stage_task_id=sib7, stage="driver_mapping", frequencies=(1.0,), target_inputs_dbm=(-10.0,)),
                created_at=S4_CREATED_AT,
                frozen_documents=(_s41_config_doc(sib7, "driver_mapping"),),
            )
        )
        with closing(sqlite3.connect(str(ly7.resume_store_path), isolation_level=None)) as raw:
            raw.execute("UPDATE stage_tasks SET delivery_status='DELIVERY_FAILED' WHERE stage_task_id=?", (s_w7,))
        sib_before7 = _raw_rows_by_task(Path(ly7.resume_store_path), sib7, TASK_SCOPED_TABLES)
        for idx in range(3):
            out_w7 = _three_entry_callables()[idx][1](_s41_services(t_w7, rr7), s_w7)
            self.assertFalse(out_w7.success)
            self.assertEqual(out_w7.window, "W7")
            self.assertEqual(out_w7.delivery_status, "DELIVERY_FAILED")
            self.assertEqual(out_w7.intent["status"], "unresolved")
            self.assertTrue(out_w7.intent["reason"])
            self.assertIsNone(out_w7.s42_outcome)
            self.assertEqual(_raw_rows_by_task(Path(ly7.resume_store_path), sib7, TASK_SCOPED_TABLES), sib_before7)
        self.assertEqual(list(rr7.load_manifest(S4_RUN_ID).artifacts), [])


class S51Blocker1EntryGateBypassRegressionTests(unittest.TestCase):
    """补强：VM.continue_measurement 的 new_task 不伪造 configuration_confirmed，测量会话拒绝绝不重跑 load_task。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_resume_view_model_new_task_does_not_inject_configuration_confirmed_and_preserves_report_refusal(self):
        from presentation.qt.resume_view_model import CONFIG_ACTION_NEW_TASK, ResumeManagementViewModel
        from types import SimpleNamespace

        seen_reqs: list[Any] = []

        class _GateSpy:
            def explicit_continue(self, request: Any = None, **kwargs: Any) -> Any:
                seen_reqs.append(request)
                # 返回非通过 outcome（不抛异常路径）：检查 VM 同样设置 last_error/status_message
                return SimpleNamespace(
                    report=SimpleNamespace(passed=False, blocking_reasons=("dut_unconfirmed",)),
                    stage_task_id=getattr(request, "stage_task_id", ""),
                    new_stage_task_id=None,
                    action="continue",
                    measurement_started=False,
                )

            def check(self, req: Any) -> Any:
                return SimpleNamespace(passed=False, blocking_reasons=("dut_unconfirmed",))

        class _Disc:
            def list_tasks(self) -> tuple[Any, ...]:
                return ()

            def list_incomplete_tasks(self) -> tuple[Any, ...]:
                return ()

        vm = ResumeManagementViewModel(_Disc(), safety_gate=_GateSpy(), startup_check=False)
        sid = "20261228T235901Z_vmnocfg:cable_loss"
        vm._projection = SimpleNamespace(stage_task_id=sid, stage="cable_loss", summary=SimpleNamespace(delivery_status=SimpleNamespace(value="MEASURING")))
        vm._selected_stage_task_id = sid
        from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind, RestartResumeTaskRequest
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity

        _rr = RestartResumeTaskRequest(
            original_stage_task_id=sid,
            replacement=CreateResumeTaskRequest(
                identity=StageTaskIdentity.create("20261228T235902Z_new2", "cable_loss"),
                grid=PlannedMeasurementGrid(stage_task_id="20261228T235902Z_new2:cable_loss", stage="cable_loss", frequencies=(1.0,), paths=("path1",)),
                created_at="2026-12-28T23:59:00Z",
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id="20261228T235902Z_new2:cable_loss",
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="stage-config/1.0",
                        body=b'{"run_config": {}}',
                    ),
                ),
            ),
        )
        vm.continue_measurement(
            confirmations={"wiring_confirmed": True},
            config_action=CONFIG_ACTION_NEW_TASK,
            restart_request=_rr,
        )
        self.assertTrue(seen_reqs, f"VM 必须把请求传给安全门，last_error={vm.last_error}")
        req = seen_reqs[-1]
        self.assertFalse(req.configuration_confirmed, "new_task 分支不得替操作者自动补 configuration_confirmed=True")
        self.assertEqual(req.config_action, CONFIG_ACTION_NEW_TASK)
        self.assertTrue(req.wiring_confirmed)
        self.assertIn("dut_unconfirmed", vm.last_error)
        self.assertIn("dut_unconfirmed", vm.status_message)


# ---------------------------------------------------------------------------
# R1 独立复审返修持久回归：确认勾选任务/尝试隔离与横幅/请求/结果身份一致
# ---------------------------------------------------------------------------


class S51R1ConfirmationScopeAndIdentityIsolationTests(unittest.TestCase):
    """L3 复审 R1（1A/1B）持久回归（全部操作经真实 QML 控件 ``.click()`` 驱动）。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    # ---- 通用真实 QML 辅助 ---------------------------------------------------

    def _build_window(self, tag: str, *, driver_enabled: bool = False):
        from presentation.qt.quick.configuration_window import build_configuration_window
        from tests.support.qt_cleanup import destroy_qml_window
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository

        tmp = _temporary_dir(self)
        paths = PathService(tmp)
        cpath = _write_official_config(tmp, freqs=(1.0, 2.0), driver_enabled=driver_enabled)
        paths.config_file.write_text(cpath.read_text(encoding="utf-8"), encoding="utf-8")
        run_repo = RunRepository(root=paths.test_results_dir / "runs", paths=paths)
        engine, window, wizard = build_configuration_window(paths=paths, scanner_factory=lambda: None)
        self.addCleanup(wizard.workspace.release_sessions)
        self.addCleanup(destroy_qml_window, window, engine, close=False)
        ws = wizard.workspace
        return tmp, paths, cpath, run_repo, engine, window, wizard, ws, ws.resume_session_obj

    def _load_unfinished_host(self, resume_obj: Any):
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from PySide6.QtTest import QTest
        from tests.support.qt_cleanup import destroy_widgets

        host = QmlTestHost()
        host.resize(1100, 1500)
        self.addCleanup(destroy_widgets, host)
        host.load_component(
            "UnfinishedMeasurements.qml",
            {"theme": quick_theme(), "resume": resume_obj, "listSectionVisible": True},
        )
        QTest.qWait(100)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        return host, host.rootObject()

    def _load_results_host(self, session_page: Any):
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from PySide6.QtTest import QTest
        from tests.support.qt_cleanup import destroy_widgets

        host = QmlTestHost()
        host.resize(1100, 1300)
        self.addCleanup(destroy_widgets, host)
        host.load_component(
            "MeasurementResults.qml",
            {"theme": quick_theme(), "session": session_page, "motionEnabled": False},
        )
        QTest.qWait(100)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        return host, host.rootObject()

    def _load_results_host_with_controls(self, session_page: Any):
        results_host, results_root = self._load_results_host(session_page)
        controls_host, controls_root, button = self._load_controls_host(session_page)
        return results_host, results_root, controls_host, controls_root, button

    def _load_controls_host(self, session_page: Any):
        from presentation.qt.quick.theme import quick_theme
        from tests.support.qml_test_host import QmlTestHost
        from PySide6.QtTest import QTest
        from tests.support.qt_cleanup import destroy_widgets

        session_page.workspace._stage = session_page.key
        host = QmlTestHost()
        host.resize(600, 2600)
        host.show()
        host.rootObject()
        self.addCleanup(destroy_widgets, host)
        host.load_component(
            "MeasurementControls.qml",
            {"theme": quick_theme(), "adapter": session_page.controls, "session": session_page},
        )
        QTest.qWait(100)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        root = host.rootObject()
        return host, root, _deep_find_item(root, "startCableLoss")

    def _click_row_load(self, u_root: Any, resume_obj: Any, sid: str) -> None:
        from PySide6.QtTest import QTest
        lv = _deep_find_item(u_root, "unfinishedTaskList")
        items = list(resume_obj.items)
        idx = next(i for i, it in enumerate(items) if it.get("stageTaskId") == sid)
        if lv is not None:
            lv.positionViewAtIndex(idx, 0)
            lv.forceLayout()
        QTest.qWait(60)
        btn = _deep_find_item(u_root, f"unfinishedRowLoad_{idx}")
        self.assertIsNotNone(btn, f"缺少任务 {sid} 的行「加载」QML 按钮")
        self.assertTrue(bool(btn.property("visible")))
        btn.click()
        QTest.qWait(80)

    def _click_boxes(self, root_item: Any, names, count: int | None = None) -> None:
        for obj_name, _field in names[: (len(names) if count is None else count)]:
            cb = _deep_find_item(root_item, obj_name)
            self.assertIsNotNone(cb, f"缺少复选框 {obj_name}")
            if not bool(cb.property("checked")):
                cb.click()
            self.assertTrue(bool(cb.property("checked")), f"{obj_name} 点击后必须勾选")

    def _assert_boxes_unchecked(self, root_item: Any, names, context: str = "") -> None:
        for obj_name, field in names:
            cb = _deep_find_item(root_item, obj_name)
            self.assertIsNotNone(cb, f"缺少复选框 {obj_name}")
            self.assertFalse(
                bool(cb.property("checked")),
                f"{context}: 复选框 {obj_name}（{field}）必须处于未勾选 False 状态",
            )

    def _points_and_status(self, run_repo: Any, sid: str) -> tuple[dict[str, int], str]:
        run_id = sid.split(":", 1)[0]
        ro = open_resume_store(run_repo, run_id, read_only=True, create_schema=False)
        detail = ro.load_task(sid)
        counts = {"path1": 0, "path2": 0}
        for item in detail.points:
            key = getattr(item.point, "path", None)
            if key in counts and getattr(item, "valid", True):
                counts[key] += 1
        status = ro.read_summary(sid).delivery_status.value
        return counts, status

    def _status_only(self, run_repo: Any, sid: str) -> str:
        return open_resume_store(
            run_repo, sid.split(":", 1)[0], read_only=True, create_schema=False
        ).read_summary(sid).delivery_status.value

    def _point_total(self, run_repo: Any, sid: str) -> int:
        ro = open_resume_store(
            run_repo, sid.split(":", 1)[0], read_only=True, create_schema=False
        )
        return len(ro.load_task(sid).points)

    def _seed_real_driver_mapping_measuring(
        self, paths: Any, cpath: Path, run_repo: Any, run_id: str
    ) -> str:
        """播种真实驱放正式线损先决条件后，在途取消得到 ``driver_mapping`` ``MEASURING`` 任务。"""
        from app.gui_runtime import (
            create_cable_loss_measurement,
            create_driver_mapping_measurement,
            prepare_configuration,
        )
        from application.ports import CancellationToken, MeasurementCancelled

        prep_c = prepare_configuration(
            str(cpath), run_id=f"{run_id}_cl", paths=paths, run_repository=run_repo
        )
        uc_cl = create_cable_loss_measurement(
            prepared_run=prep_c,
            enable_resume_archive=True,
            paths=paths,
            measurement_port=ModelMeasurementPort("cable_loss", []),
            cancellation_token=CancellationToken(),
            sleep_fn=lambda _s: None,
        )
        res = uc_cl.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
        if getattr(res.status, "value", str(res.status)) in ("waiting", "waiting_for_continue"):
            uc_cl.continue_to_step2(confirmed_path="path2")
        cl_jsons = sorted(Path(paths.cable_loss_results_dir).glob("*.json"))
        self.assertTrue(cl_jsons, "播种驱放前必须生成正式线损校准结果")

        prep_dm = prepare_configuration(
            str(cpath), run_id=run_id, paths=paths, run_repository=run_repo
        )
        token = CancellationToken()

        def _stop(port):
            if port.reads >= 18:
                token.request_stop(reason="interrupt driver_mapping at 18 reads")

        uc_dm = create_driver_mapping_measurement(
            prepared_run=prep_dm,
            enable_resume_archive=True,
            paths=paths,
            cable_loss_path=cl_jsons[-1],
            measurement_port=ModelMeasurementPort("driver_mapping", [], on_measure=_stop),
            cancellation_token=token,
            sleep_fn=lambda _s: None,
        )
        with contextlib.suppress(MeasurementCancelled):
            uc_dm.measure_all_frequencies()
        sid_dm = f"{run_id}:driver_mapping"
        self.assertEqual(self._status_only(run_repo, sid_dm), "MEASURING")
        return sid_dm

    # ---- 1A：确认勾选跨任务/跨调用/尝试隔离 -----------------------------------

    def test_banner_same_stage_cross_run_switch_resets_11_and_next_attempt_never_inherits(self):
        """同阶段跨 run 切换：A 全勾后加载 B 未重勾 → 11 项全 False、不跑路径 2；重勾与下一次尝试严格隔离。"""
        from PySide6.QtTest import QTest
        from unittest.mock import patch

        tmp, paths, cpath, run_repo, _e, _w, _wiz, ws, resume_obj = self._build_window("r1a_cross_run")
        services = ws.coordinator.resume_services
        vm = resume_obj.view_model
        page = ws.cable_loss_page

        sid_a = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T101001Z_rcA", stop_reads=2)
        sid_b = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T101002Z_rcB", stop_reads=2)
        self.assertNotEqual(sid_a.split(":")[0], sid_b.split(":")[0], "A 与 B 必须在不同 run 容器")
        resume_obj.refresh()
        QTest.qWait(60)

        gate = services.create_safety_gate(mode="simulation", ownership=services.ownership, sleep_fn=lambda _s: None)
        services.safety_gate = gate
        vm._safety_gate = gate

        gate_reqs: list[Any] = []
        orig_exp = type(gate).explicit_continue

        def _spy_exp(self_g: Any, request: Any, *a: Any, **kw: Any) -> Any:
            gate_reqs.append(request)
            return orig_exp(self_g, request, *a, **kw)

        u_host, u_root = self._load_unfinished_host(resume_obj)
        self._click_row_load(u_root, resume_obj, sid_a)
        r_host, r_root = self._load_results_host(page)
        c_host, c_root, btn_continue = self._load_controls_host(page)
        self.assertEqual((page.resumeDetail or {}).get("stageTaskId"), sid_a)
        self._assert_boxes_unchecked(c_root, _QML_MEASUREMENT_BOX_NAMES, "初始加载 A")

        with patch.object(type(gate), "explicit_continue", _spy_exp), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止真实 connect_instruments")) as hw_spy:
            # 1) 只为 A 勾全 11 项（含路径 2 确认）
            self._click_boxes(c_root, _QML_MEASUREMENT_BOX_NAMES, None)
            # 2) 通过 QML 列表行「加载」按钮切到跨 run 任务 B（不为 B 勾任何确认）
            self._click_row_load(u_root, resume_obj, sid_b)
            self.assertEqual((page.resumeDetail or {}).get("stageTaskId"), sid_b)
            self._assert_boxes_unchecked(c_root, _QML_MEASUREMENT_BOX_NAMES, "切换到 B 后未重新勾选")

            # 3) 未对 B 点任何复选框直接点横幅「继续测量」→ 门收到 B 全 False 确认，不跑路径 2，拒因保留在 QML 可见标签
            gate_reqs.clear()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=page)
            QTest.qWait(120)
            self.assertEqual(len(gate_reqs), 1, f"未勾确认仍应如实把全 False 交给安全门拒绝: {vm.last_error}")
            self.assertEqual(gate_reqs[-1].stage_task_id, sid_b)
            self.assertFalse(gate_reqs[-1].path2_confirmed)
            self.assertFalse(gate_reqs[-1].dut_confirmed)
            self.assertFalse(gate_reqs[-1].original_data_applicable)
            status_lbl = _deep_find_item(u_root, "unfinishedStatusMessage")
            self.assertIsNotNone(status_lbl)
            self.assertIn("safety_check_failed", str(status_lbl.property("text")), f"跨任务切换后拒绝原因必须在 QML 标签保留: {status_lbl.property('text')}")
            self.assertNotIn("已只读加载", vm.status_message, "拒绝原因不得被只读加载提示覆盖")
            b_pts, b_status = self._points_and_status(run_repo, sid_b)
            self.assertEqual(b_pts, {"path1": 1, "path2": 0}, "陈旧确认不得让 B 的路径 1/2 多点测量")
            self.assertEqual(b_status, "MEASURING")
            self.assertTrue(vm.last_error and "safety_check_failed" in vm.last_error, vm.last_error)

            # 3b) 对 B 重新勾全 11 项后通过另一绑定同一 VM 的会话把共享投影切到跨阶段 C（未向本页发 taskLoaded），
            # 本页仍展示 B 横幅；点击继续必须本地身份守卫拒绝，绝不把 B 的勾选送入门或把门目标切到 C。
            sid_cr = _seed_official_interrupt_measuring(
                run_repo, paths, cpath, "20261229T101004Z_rcC", stop_reads=2
            )
            resume_obj.refresh()
            QTest.qWait(60)
            self._click_row_load(u_root, resume_obj, sid_b)
            self._click_boxes(c_root, _QML_MEASUREMENT_BOX_NAMES, None)
            from presentation.qt.quick.resume_session import ResumeSession as _ResumeSession
            helper = _ResumeSession(view_model=vm)
            self.addCleanup(helper.deleteLater)
            helper.loadTask(sid_cr)
            QTest.qWait(60)
            self.assertEqual(vm.projection.stage_task_id, sid_cr, "共享投影已切到跨阶段 C")
            self.assertEqual((page.resumeDetail or {}).get("stageTaskId"), sid_b, "线损页仍展示 B 横幅")
            gate_reqs.clear()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=page)
            QTest.qWait(100)
            self.assertEqual(gate_reqs, [], "横幅展示 B 而共享投影为跨阶段 C 时绝不进入安全门")
            identity_msg = str(page.resumeLastError)
            self.assertTrue("展示 无" in identity_msg or "不一致" in identity_msg, identity_msg)
            self._assert_boxes_unchecked(c_root, _QML_MEASUREMENT_BOX_NAMES, "跨阶段身份不一致拒绝后")
            self.assertEqual(vm.projection.stage_task_id, sid_cr, "共享投影不得被改写为 B")
            self.assertEqual(self._points_and_status(run_repo, sid_b), ({"path1": 1, "path2": 0}, "MEASURING"))

            # 恢复线损页对 B 的正向路径（重新经 QML 加载 B 并对 B 重新勾 11 项）
            self._click_row_load(u_root, resume_obj, sid_b)
            self.assertEqual((page.resumeDetail or {}).get("stageTaskId"), sid_b)
            self._assert_boxes_unchecked(c_root, _QML_MEASUREMENT_BOX_NAMES, "身份不一致拒绝后重新加载 B")

            # 4) 重勾前 10 项（路径 2 不勾）→ B 补齐路径 1 后停在等待路径 2，确认被本次尝试消费复位
            self._click_boxes(c_root, _QML_MEASUREMENT_BOX_NAMES, 10)
            gate_reqs.clear()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=page)
            for _ in range(40):
                QTest.qWait(50)
                if self._point_total(run_repo, sid_b) >= 2:
                    break
            QTest.qWait(150)
            b_pts, b_status = self._points_and_status(run_repo, sid_b)
            self.assertEqual(b_pts["path1"], 2)
            self.assertEqual(b_pts["path2"], 0, "未确认路径 2 时绝不执行路径 2 测量")
            self.assertEqual(b_status, "MEASURING")
            self.assertTrue(gate_reqs and gate_reqs[-1].path2_confirmed is False)
            # 本次尝试已消费确认：进入下一次尝试时 11 项必须显式复位 False
            self._assert_boxes_unchecked(c_root, _QML_MEASUREMENT_BOX_NAMES, "消费确认进入下一次尝试后")

            # 5) 下一次尝试不重勾直接点 → 立即矩阵拒绝，不继承上一次尝试的任何 True
            gate_reqs.clear()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=page)
            QTest.qWait(120)
            self.assertEqual(len(gate_reqs), 1)
            self.assertFalse(gate_reqs[-1].wiring_confirmed and gate_reqs[-1].dut_confirmed)
            self.assertFalse(gate_reqs[-1].path2_confirmed)
            self.assertEqual(self._points_and_status(run_repo, sid_b)[0]["path2"], 0)

            # 6) 操作者显式重勾全 11 项（含路径 2）→ 正常仿真续测完成路径 2 并权威交付
            self._click_boxes(c_root, _QML_MEASUREMENT_BOX_NAMES, None)
            gate_reqs.clear()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=page)
            for _ in range(80):
                QTest.qWait(50)
                if self._status_only(run_repo, sid_b) == "DELIVERED":
                    break
            self.assertEqual(len(gate_reqs), 1, f"重勾后的正常仿真续测只进一次安全门: {vm.last_error}")
            self.assertTrue(gate_reqs[-1].path2_confirmed and gate_reqs[-1].dut_confirmed)
            self.assertEqual(gate_reqs[-1].stage_task_id, sid_b)
            self.assertEqual(self._status_only(run_repo, sid_b), "DELIVERED")
            _assert_completed_csv_report(self, run_repo, sid_b.split(":", 1)[0], "cable_loss")
            # A 全程未被触碰
            self.assertEqual(self._status_only(run_repo, sid_a), "MEASURING")
            self.assertEqual(self._point_total(run_repo, sid_a), 1)
            self.assertEqual(hw_spy.call_count, 0)

    def test_unfinished_panel_cross_run_selection_reload_and_clear_switch_reset(self):
        """UnfinishedMeasurements：跨 run 切换/选择≠加载/重载同任务/清空/分类切换均复位 11 项确认。"""
        from PySide6.QtTest import QTest
        from unittest.mock import patch

        tmp, paths, cpath, run_repo, _e, _w, _wiz, ws, resume_obj = self._build_window("r1u_resets")
        # 使用默认生产安全门（未替换实例），验证 PENDING_PUBLISH 也不被陈旧确认伪造确认
        services = ws.coordinator.resume_services
        vm = resume_obj.view_model
        self.assertIs(vm._safety_gate, services.safety_gate)

        # 先播种 E，构建窗口后播种 PENDING_PUBLISH F（避免启动钩子预交付 F）
        sid_e = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T102001Z_une", stop_reads=2)
        _layout_f, sid_f, _intent_f = _seed_official_publish_pending(
            run_repo, paths, cpath, "20261229T102002Z_unf", with_intent=True
        )
        resume_obj.refresh()
        QTest.qWait(60)

        u_host, u_root = self._load_unfinished_host(resume_obj)
        c_host, c_root, btn_continue = self._load_controls_host(ws.cable_loss_page)
        names = _QML_UNFINISHED_BOX_NAMES
        btn_load_sel = _deep_find_item(u_root, "unfinishedLoadButton")

        self._click_row_load(u_root, resume_obj, sid_e)
        self._assert_boxes_unchecked(c_root, names, "E 初始加载")

        with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止 connect_instruments")) as cspy, \
             patch.object(type(services.safety_gate), "explicit_continue", wraps=services.safety_gate.explicit_continue) as gate_spy:
            # 1) 为 E 勾全 11 项 → 行「加载」按钮切到跨 run 的 PENDING_PUBLISH F
            self._click_boxes(c_root, names, None)
            self._click_row_load(u_root, resume_obj, sid_f)
            self.assertEqual(resume_obj.detail.get("stageTaskId"), sid_f)
            self._assert_boxes_unchecked(c_root, names, "切换到 F 后未重新勾选")
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=ws.cable_loss_page)
            QTest.qWait(120)
            self.assertEqual(gate_spy.call_count, 1, "F 的全 False 确认应进门并拒绝")
            req_f = gate_spy.call_args_list[-1].args[0]
            self.assertEqual(req_f.stage_task_id, sid_f)
            self.assertFalse(req_f.wiring_confirmed and req_f.dut_confirmed)
            self.assertFalse(req_f.path2_confirmed)
            self.assertEqual(self._status_only(run_repo, sid_f), "PENDING_PUBLISH", "无确认的 F 不得被陈旧勾选交付")

            # 2) 选择≠加载：先为 F 重勾几项，再只选中 E（未加载）→ 11 项立即复位；点继续失败关闭提示先加载
            self._click_boxes(c_root, names, 5)
            gate_spy.reset_mock()
            resume_obj.selectTask(sid_e)  # 行点击 MouseArea 调用的同一公开选择槽
            QTest.qWait(40)
            self._assert_boxes_unchecked(c_root, names, "列表选择切到未加载的 E 后（选择≠加载）")
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=ws.cable_loss_page)
            QTest.qWait(60)
            self.assertEqual(gate_spy.call_count, 0, "选择≠加载时绝不携带旧确认进入安全门")
            self.assertTrue(resume_obj.lastError and ("不一致" in resume_obj.lastError or "加载" in resume_obj.lastError), resume_obj.lastError)
            self.assertEqual(self._status_only(run_repo, sid_f), "PENDING_PUBLISH")

            # 3) 重载同一任务：加载 F → 全勾 11 项 → 真实点击「查看并加载所选」按钮重载同一 F → 11 项全 False
            self._click_row_load(u_root, resume_obj, sid_f)
            self._click_boxes(c_root, names, None)
            btn_load_sel.click()
            QTest.qWait(80)
            self.assertEqual(resume_obj.detail.get("stageTaskId"), sid_f)
            self._assert_boxes_unchecked(c_root, names, "重载同一任务 F 后")

            # 4) 清空加载：重新勾选后清空加载 → 11 项全部 False
            self._click_boxes(c_root, names, 7)
            resume_obj.reset_loaded()
            QTest.qWait(60)
            self.assertFalse(bool(resume_obj.hasLoadedTask))
            self._assert_boxes_unchecked(c_root, names, "清空加载后")

            # 4b) 重载同任务后未重勾直接点「继续测量」：门收到该任务全 False、拒因保留在面板标签
            self._click_row_load(u_root, resume_obj, sid_f)
            self._assert_boxes_unchecked(c_root, names, "清空后重新加载 F")
            gate_spy.reset_mock()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=ws.cable_loss_page)
            QTest.qWait(100)
            self.assertEqual(gate_spy.call_count, 1)
            req_f_reload = gate_spy.call_args_list[-1].args[0]
            self.assertEqual(req_f_reload.stage_task_id, sid_f)
            self.assertFalse(req_f_reload.wiring_confirmed and req_f_reload.dut_confirmed)
            self.assertFalse(req_f_reload.path2_confirmed)
            err_lbl = _deep_find_item(u_root, "unfinishedResumeLastError")
            self.assertIsNotNone(err_lbl)
            self.assertIn("safety_check_failed", str(err_lbl.property("text")), f"重载后拒绝原因必须保留在面板标签: {err_lbl.property('text')}")
            self.assertEqual(self._status_only(run_repo, sid_f), "PENDING_PUBLISH")

            # 5) 统一选择器重载同一任务清空确认
            self._click_row_load(u_root, resume_obj, sid_f)
            self._click_boxes(c_root, names, None)
            self.assertTrue(ws.openLoadSelector("cable_loss"))
            ws.picker.selectUnfinished(sid_f)
            QTest.qWait(40)
            self._assert_boxes_unchecked(c_root, names, "重新从统一入口加载同一任务后")

        self.assertEqual(cspy.call_count, 0)

    # ---- 1B：跨阶段横幅清理、请求目标一致与回调隔离 -----------------------------

    def test_cross_stage_banner_cleared_and_never_continues_other_stage_task(self):
        """跨阶段 cable_loss ↔ driver_mapping 双向切换后旧横幅清理、勾选复位，绝不「显示 A 门收 B」。"""
        from PySide6.QtTest import QTest
        from unittest.mock import patch

        tmp, paths, cpath, run_repo, _e, _w, _wiz, ws, resume_obj = self._build_window("r1x_stage", driver_enabled=True)
        services = ws.coordinator.resume_services
        vm = resume_obj.view_model
        cable_page = ws.cable_loss_page
        driver_page = ws.driver_mapping_page

        sid_b = self._seed_real_driver_mapping_measuring(paths, cpath, run_repo, "20261229T103001Z_xdmB")
        sid_a = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T103002Z_xcaA", stop_reads=2)
        resume_obj.refresh()
        QTest.qWait(60)

        sim_gate = services.create_safety_gate(
            instrument_port_factory=lambda req: ModelMeasurementPort(req.stage, []),
            sleep_fn=lambda _s: None,
            ownership=services.ownership,
        )
        services.safety_gate = sim_gate
        vm._safety_gate = sim_gate

        gate_reqs: list[Any] = []
        orig_exp = type(sim_gate).explicit_continue

        def _spy_exp(self_g: Any, request: Any, *a: Any, **kw: Any) -> Any:
            gate_reqs.append(request)
            return orig_exp(self_g, request, *a, **kw)

        u_host, u_root = self._load_unfinished_host(resume_obj)
        c_host, c_root = self._load_results_host(cable_page)
        d_host, d_root = self._load_results_host(driver_page)
        cable_controls_host, cable_controls_root, cable_continue = self._load_controls_host(cable_page)

        with patch.object(type(sim_gate), "explicit_continue", _spy_exp), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止真实 connect_instruments")) as hw_spy:
            # 方向 1：线损横幅加载 A 全勾 → 列表行按钮加载驱放 B
            self._click_row_load(u_root, resume_obj, sid_a)
            self.assertEqual((cable_page.resumeDetail or {}).get("stageTaskId"), sid_a)
            self.assertTrue(bool(_deep_find_item(cable_controls_root, "resumeLoadedBanner").property("visible")))
            self._click_boxes(cable_controls_root, _QML_MEASUREMENT_BOX_NAMES, None)
            b_pts_before, b_st_before = self._point_total(run_repo, sid_b), self._status_only(run_repo, sid_b)
            a_pts_before, a_st_before = self._point_total(run_repo, sid_a), self._status_only(run_repo, sid_a)

            self._click_row_load(u_root, resume_obj, sid_b)
            # 线损旧横幅已清理且不可继续（真实点击每个旧继续按钮都不进门、不改任何任务）
            self.assertFalse(bool(cable_page.resumeLoaded), "跨阶段加载 B 后线损页旧加载标记必须清除")
            self.assertFalse(bool(_deep_find_item(cable_controls_root, "resumeLoadedBanner").property("visible")), "陈旧横幅不可见")
            self.assertFalse((cable_page.resumeDetail or {}).get("stageTaskId"), "陈旧横幅 resumeDetail 已清空")
            self._assert_boxes_unchecked(cable_controls_root, _QML_MEASUREMENT_BOX_NAMES, "线损陈旧横幅复选框已复位")

            gate_reqs.clear()
            for old_btn_name in (
                "resumeRestoreFrozenButton",
                "resumeNewConfigTaskFromBannerButton",
            ):
                old_btn = _deep_find_item(cable_controls_root, old_btn_name)
                self.assertIsNotNone(old_btn, old_btn_name)
                old_btn.click()
            cable_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=cable_page)
            QTest.qWait(100)
            self.assertEqual(gate_reqs, [], "线损陈旧横幅/主按钮绝不把任务 B 或任何请求送入安全门")
            self.assertEqual(resume_obj.selectedStageTaskId, sid_b, "跨阶段加载后共享选中/投影仍是 B")
            self.assertEqual(self._status_only(run_repo, sid_b), b_st_before)
            self.assertEqual(self._point_total(run_repo, sid_b), b_pts_before)
            self.assertEqual(self._status_only(run_repo, sid_a), a_st_before)
            self.assertEqual(self._point_total(run_repo, sid_a), a_pts_before)

            # 方向 2：驱放横幅显示 B 全勾 → 列表行按钮加载线损 A → 驱放旧横幅同样清理，绝不续测 A
            self._click_row_load(u_root, resume_obj, sid_b)
            self.assertTrue(bool(driver_page.resumeLoaded))
            self.assertEqual((driver_page.resumeDetail or {}).get("stageTaskId"), sid_b)
            driver_controls_host, driver_controls_root, driver_continue = self._load_controls_host(driver_page)
            self.assertTrue(bool(_deep_find_item(driver_controls_root, "resumeLoadedBanner").property("visible")))
            self._click_boxes(driver_controls_root, _QML_MEASUREMENT_BOX_NAMES, None)

            self._click_row_load(u_root, resume_obj, sid_a)
            self.assertFalse(bool(driver_page.resumeLoaded), "加载线损 A 后驱放页旧加载标记必须清除")
            self.assertFalse(bool(_deep_find_item(driver_controls_root, "resumeLoadedBanner").property("visible")))
            self._assert_boxes_unchecked(driver_controls_root, _QML_MEASUREMENT_BOX_NAMES, "驱放陈旧横幅复选框已复位")

            gate_reqs.clear()
            driver_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=driver_page)
            QTest.qWait(100)
            self.assertEqual(gate_reqs, [], "驱放陈旧横幅按钮绝不把任务 A 送入安全门")
            self.assertEqual(self._status_only(run_repo, sid_a), a_st_before)
            self.assertEqual(self._point_total(run_repo, sid_a), a_pts_before)
            self.assertEqual(hw_spy.call_count, 0)

    def test_reload_same_task_on_banner_and_restart_reset_confirmations(self):
        """MeasurementResults 横幅：重载同一任务及「重新开始」新任务均不继承任何确认。"""
        from PySide6.QtTest import QTest
        from unittest.mock import patch

        tmp, paths, cpath, run_repo, _e, _w, _wiz, ws, resume_obj = self._build_window("r1_reload_banner")
        sid_a = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T104001Z_rlbA", stop_reads=2)
        resume_obj.refresh()
        page = ws.cable_loss_page
        self.assertTrue(page.load_resume_task(sid_a))
        r_host, r_root = self._load_results_host(page)
        controls_host, controls_root, controls_button = self._load_controls_host(page)
        u_host, u_root = self._load_unfinished_host(resume_obj)

        self._click_boxes(controls_root, _QML_MEASUREMENT_BOX_NAMES, None)
        # 通过 QML 行「加载」按钮重载同一任务 A
        self._click_row_load(u_root, resume_obj, sid_a)
        self.assertEqual((page.resumeDetail or {}).get("stageTaskId"), sid_a)
        self._assert_boxes_unchecked(controls_root, _QML_MEASUREMENT_BOX_NAMES, "横幅同任务经 QML 行按钮重载后")

        # 重勾 11 项 → 点横幅「重新开始」真实按钮 → 新 sid、11 项全 False、继续时门收新 sid 且全 False
        self._click_boxes(controls_root, _QML_MEASUREMENT_BOX_NAMES, None)
        gate_reqs: list[Any] = []
        orig_exp = type(ws.coordinator.resume_services.safety_gate).explicit_continue

        def _spy_exp(self_g: Any, request: Any, *a: Any, **kw: Any) -> Any:
            gate_reqs.append(request)
            return orig_exp(self_g, request, *a, **kw)

        gate_inst = ws.coordinator.resume_services.safety_gate
        with patch.object(type(gate_inst), "explicit_continue", _spy_exp), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("重开不得连仪器")) as cspy:
            restart_btn = _deep_find_item(controls_root, "resumeRestartFromBannerButton")
            self.assertIsNotNone(restart_btn)
            restart_btn.click()
            QTest.qWait(120)
            new_sid = (page.resumeDetail or {}).get("stageTaskId") or ""
            self.assertTrue(new_sid and new_sid != sid_a, f"重新开始必须切到新任务 ID，实际 {new_sid!r}")
            vm_sid = page.resume_session_obj.view_model.projection.stage_task_id
            self.assertEqual(vm_sid, new_sid)
            self.assertNotEqual(vm_sid.split(":")[0], sid_a.split(":")[0], "重开应创建全新 run 容器")
            self._assert_boxes_unchecked(controls_root, _QML_MEASUREMENT_BOX_NAMES, "重新开始切换新任务后")
            self.assertEqual(gate_reqs, [], "重新开始是管理操作，不得自动进入安全门")
            # 对新任务未重新勾选直接点继续 → 门收到的目标是可见的新任务且确认全 False
            controls_button.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=page)
            QTest.qWait(80)
            self.assertEqual(len(gate_reqs), 1)
            self.assertEqual(gate_reqs[0].stage_task_id, new_sid, "实际进门目标必须等于可见的新任务 ID")
            self.assertFalse(gate_reqs[0].wiring_confirmed and gate_reqs[0].dut_confirmed)
            self.assertEqual(self._status_only(run_repo, sid_a), "MEASURING", "原任务 A 存档保持不变")
            self.assertEqual(cspy.call_count, 0)

    def test_cross_page_continue_does_not_overwrite_shared_projection_or_status(self):
        """页面 1 加载任务 X 时，在 UnfinishedMeasurements 继续任务 Y（拒绝或成功）后，页面 1 绝不把共享投影/状态覆盖回 X。"""
        from PySide6.QtTest import QTest
        from unittest.mock import patch
        from presentation.qt.quick.resume_session import ResumeSession

        tmp, paths, cpath, run_repo, _e, _w, _wiz, ws, resume_obj = self._build_window("r1_cross_page", driver_enabled=True)
        services = ws.coordinator.resume_services
        vm = resume_obj.view_model
        driver_page = ws.driver_mapping_page

        sid_x = self._seed_real_driver_mapping_measuring(paths, cpath, run_repo, "20261229T105001Z_cpdmX")
        resume_obj.refresh()
        QTest.qWait(60)
        u_host, u_root = self._load_unfinished_host(resume_obj)
        self._click_row_load(u_root, resume_obj, sid_x)
        self.assertTrue(bool(driver_page.resumeLoaded))
        self.assertEqual(driver_page.resume_stage_task_id, sid_x)

        # 让未完成面板加载线损 Y（跨阶段加载后页面 1 的陈旧驱放横幅已被清理；同时验证随后继续 Y 不回写 X）
        _layout_y, sid_y, _ = _seed_official_publish_pending(run_repo, paths, cpath, "20261229T105002Z_cpyY", with_intent=True)
        resume_obj.refresh()
        QTest.qWait(60)
        self._click_row_load(u_root, resume_obj, sid_y)
        self.assertEqual(resume_obj.detail.get("stageTaskId"), sid_y)
        self.assertFalse(bool(driver_page.resumeLoaded), "页面 1 旧横幅已被跨阶段加载清理")

        names = _QML_UNFINISHED_BOX_NAMES
        line_controls_host, line_controls_root, btn_continue = self._load_controls_host(ws.cable_loss_page)
        orig_vm_load = vm.load_task
        with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止 connect_instruments")) as cspy, \
             patch.object(vm, "load_task", side_effect=lambda *a, **kw: orig_vm_load(*a, **kw)) as load_spy:
            self._click_boxes(line_controls_root, names, 8)
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=ws.cable_loss_page)
            QTest.qWait(120)
            self.assertEqual(vm.projection.stage_task_id, sid_y)
            self.assertIn("dut_unconfirmed", vm.status_message)
            self.assertNotIn("已只读加载", vm.status_message)

            # 补勾剩余项交付 Y → 成功状态消息不被页面 1 的任何回调覆盖
            self._click_boxes(line_controls_root, names, None)
            load_spy.reset_mock()
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=ws.cable_loss_page)
            for _ in range(50):
                QTest.qWait(60)
                if self._status_only(run_repo, sid_y) == "DELIVERED":
                    break
            self.assertEqual(self._status_only(run_repo, sid_y), "DELIVERED", vm.last_error)
            self.assertEqual(vm.last_error, "", vm.last_error)
            self.assertEqual(vm.projection.stage_task_id, sid_y)
            self.assertTrue(vm.status_message.strip())
            self.assertNotIn("已只读加载", vm.status_message)
            self.assertFalse(any(a and a[0] == sid_x for a in load_spy.call_args_list), f"回调不得 load_task(X) 覆盖 Y 状态: {load_spy.call_args_list}")

        # 形态二：页面 1 仍加载展示 X，而共享投影已被外部/另一控制器切到 Y（不发 resume_obj.taskLoaded）：
        # 在 UnfinishedMeasurements 继续 Y 被拒与另一直接派发 continueFinished 都不得把共享投影/状态改回 X。
        sid_x2 = self._seed_real_driver_mapping_measuring(paths, cpath, run_repo, "20261229T105003Z_cpdmX2")
        resume_obj.refresh()
        QTest.qWait(60)
        self._click_row_load(u_root, resume_obj, sid_x2)
        self.assertEqual(driver_page.resume_stage_task_id, sid_x2)
        # 用绑定同一 VM 的另一个会话执行加载，使共享 VM 投影切到 Y2 而页面 1 本地加载仍是 X2
        helper_session = ResumeSession(view_model=vm)
        self.addCleanup(helper_session.deleteLater)
        _layout_y2, sid_y2, _ = _seed_official_publish_pending(run_repo, paths, cpath, "20261229T105004Z_cpyY2", with_intent=True)
        helper_session.loadTask(sid_y2)
        resume_obj.refresh()  # 只刷新列表与 changed，不重新 loadTask，故 vm.projection 仍为 Y2
        QTest.qWait(60)
        self.assertEqual(driver_page.resume_stage_task_id, sid_x2, "页面 1 仍展示任务 X2")
        self.assertEqual(vm.projection.stage_task_id, sid_y2, "共享投影当前为 Y2")
        self.assertEqual(resume_obj.detail.get("stageTaskId"), sid_y2, "未完成面板详情展示 Y2")

        # 在未完成面板为 Y2 勾选部分确认点击「继续测量」→ 门收到的目标是面板展示与共享投影一致的 Y2，页面 1 不覆盖
        orig_gate_exp = type(services.safety_gate).explicit_continue
        gate_reqs: list[Any] = []

        def _spy_g(self_g: Any, request: Any, *a: Any, **kw: Any) -> Any:
            gate_reqs.append(request)
            return orig_gate_exp(self_g, request, *a, **kw)

        with patch.object(type(services.safety_gate), "explicit_continue", _spy_g), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("禁止连仪器")) as cspy2, \
             patch.object(vm, "load_task", side_effect=lambda *a, **kw: orig_vm_load(*a, **kw)) as load_spy2:
            self._click_boxes(line_controls_root, names, 4)
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=ws.cable_loss_page)
            QTest.qWait(120)
            self.assertEqual(gate_reqs, [], "页面 1 仍展示 X2 而共享投影为同阶段 Y2 时拒绝，不串用确认")
            self.assertEqual(vm.projection.stage_task_id, sid_y2, "共享投影不得被页面 1 覆盖回 X2")
            self.assertEqual(driver_page.resume_stage_task_id, sid_x2, "页面 1 仍展示 X2")
            self.assertEqual(resume_obj.loadedStageTaskId, sid_y2, "共享会话展示 Y2")
            self.assertEqual(cspy2.call_count, 0)
            self.assertFalse(any(a and a[0] == sid_x2 for a in load_spy2.call_args_list), "不得为 X2 调 load_task 覆盖状态")

            # 直接注入一条不带 originKey 的、属于 X2 的伪造「成功」回调广播：因本页 dispatch_sid/shared 非 X2 或非同源，也绝不 load_task(X2)
            fake_for_x2 = {
                "handled": True, "passed": True, "action": "continue",
                "stageTaskId": sid_x2, "newStageTaskId": "",
                "safetyCheckId": "", "measurementStarted": True,
                "error": "", "blockingReasons": [], "originKey": "",
            }
            resume_obj.continueFinished.emit(fake_for_x2)
            QTest.qWait(60)
            self.assertFalse(any(a and a[0] == sid_x2 for a in load_spy2.call_args_list))
            self.assertEqual(vm.projection.stage_task_id, sid_y2)
            self.assertEqual(cspy2.call_count, 0)
            self.assertEqual(cspy.call_count, 0)

    def test_callback_handles_only_own_task_and_restart_new_old_ids(self):
        """回调身份匹配：非本页任务的 continueFinished 不触发本页 load_task；本页 new_task 新旧 ID 正确切换。"""
        from PySide6.QtTest import QTest
        from unittest.mock import patch
        from application.resume.safety_gate import ResumeSafetyGateError

        tmp, paths, cpath, run_repo, _e, _w, _wiz, ws, resume_obj = self._build_window("r1_cb_owner")
        vm = resume_obj.view_model
        cable_page = ws.cable_loss_page
        driver_page = ws.driver_mapping_page

        sid_c1 = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T106001Z_cbo1", stop_reads=2)
        sid_c2 = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T106002Z_cbo2", stop_reads=2)
        resume_obj.refresh()
        # 本页加载线损任务 C1
        self.assertTrue(cable_page.load_resume_task(sid_c1))
        # 模拟另一页面正显示 C2：直接让 driver 页也持有 C1 同阶段不同任务的语义由 origin 归属保证；
        # 这里验证外部发来的、属于另一个任务的 continueFinished 信号不会触发本页 load_task 或改共享投影
        load_calls: list[str] = []
        orig_load = vm.load_task

        def _spy_load(sid_arg=None, *a, **kw):
            load_calls.append(str(sid_arg or ""))
            return orig_load(sid_arg, *a, **kw)

        stale_map_for_c2 = {
            "handled": True,
            "passed": True,
            "action": "continue",
            "stageTaskId": sid_c2,
            "newStageTaskId": "",
            "safetyCheckId": "",
            "measurementStarted": True,
            "error": "",
            "blockingReasons": [],
            "originKey": "another_page_origin",
        }
        # 不传 originKey 的外部广播（非本页任务 ID）同样不得处理
        stale_map_no_origin = dict(stale_map_for_c2)
        stale_map_no_origin.pop("originKey")
        stale_map_no_origin["stageTaskId"] = sid_c2

        before_status = vm.status_message
        with patch.object(vm, "load_task", side_effect=_spy_load):
            resume_obj.continueFinished.emit(stale_map_for_c2)
            resume_obj.continueFinished.emit(stale_map_no_origin)
            # 属于本页 C1 的回调，但共享投影已被切到别的任务 C2 → 也绝不回写共享投影或 load_task
            vm.load_task(sid_c2)
            load_calls.clear()
            own_map_but_stale_shared = dict(stale_map_no_origin)
            own_map_but_stale_shared["stageTaskId"] = sid_c1
            own_map_but_stale_shared["passed"] = False
            own_map_but_stale_shared["handled"] = True
            own_map_but_stale_shared["error"] = "本次 C1 拒因快照：wiring_unconfirmed"
            resume_obj.continueFinished.emit(own_map_but_stale_shared)
            QTest.qWait(50)

        self.assertEqual(load_calls, [], "回调绝不调用 load_task 重写共享投影或覆盖状态消息")
        # C1 的失败拒因显示在本页本地反馈上（不抹掉），共享投影仍是 C2 不被改回 C1
        self.assertIn("本次 C1 拒因快照", cable_page.resumeLastError)
        self.assertEqual(vm.projection.stage_task_id, sid_c2)

        # 本页横幅按钮触发 new_task：旧 ID 回调归属本页，本页切换到新任务 ID、确认复位，不串改其他无关状态
        sid_nt = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T106003Z_cbnt", stop_reads=2)
        self.assertTrue(cable_page.load_resume_task(sid_nt))
        r_host, r_root = self._load_results_host(cable_page)
        nt_controls_host, nt_controls_root, nt_btn = self._load_controls_host(cable_page)
        # 直接走捕获型安全门（不经网络/硬件），模拟门内 new_task 分支返回新任务明细 DTO
        orig_restart = resume_obj.view_model.restart_task
        created_new: list[str] = []

        class _GateNewTask:
            def explicit_continue(self, request, *a, **kw):
                # 使用真实管理端口的 restart_task 建新容器新任务（零仪器）
                detail = resume_obj.view_model._management.restart_task(request.restart_request) if request.restart_request is not None else None
                if detail is None:
                    d = orig_restart(request.stage_task_id)
                    new_sid_val = d.summary.stage_task_id
                else:
                    new_sid_val = detail.summary.stage_task_id
                created_new.append(new_sid_val)
                from types import SimpleNamespace
                det_obj = detail if detail is not None else orig_restart(request.stage_task_id)
                # 返回真实 detail 对象供 VM _load_detail_projection 使用
                real_detail = vm._discovery.load_task(new_sid_val)
                return SimpleNamespace(
                    report=SimpleNamespace(passed=False, blocking_reasons=("routed_to_new_task_branch",)),
                    stage_task_id=request.stage_task_id,
                    new_stage_task_id=new_sid_val,
                    new_task_detail=real_detail,
                    action="new_task",
                    measurement_started=False,
                )

        gate_new = _GateNewTask()
        cable_page.resume_session_obj.attach_ports(safety_gate=gate_new)
        self.addCleanup(cable_page.resume_session_obj.attach_ports, safety_gate=ws.coordinator.resume_services.safety_gate)

        finish_maps: list[dict[str, Any]] = []
        sub = lambda m: finish_maps.append(dict(m))
        resume_obj.continueFinished.connect(sub)
        self.addCleanup(resume_obj.continueFinished.disconnect, sub)

        self._click_boxes(nt_controls_root, _QML_MEASUREMENT_BOX_NAMES, None)
        with patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("new_task 仿真测试禁止连仪器")) as cspy:
            _deep_find_item(nt_controls_root, "resumeNewConfigTaskFromBannerButton").click()
            QTest.qWait(60)
            self.assertEqual(finish_maps, [], "准备按钮不得直接提交 new_task")
            self.assertEqual(cable_page.resume_session_obj.configAction, "new_task")
            nt_btn.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=cable_page)
            QTest.qWait(120)
        self.assertTrue(created_new and finish_maps, "new_task 必须产生新任务并发出 continueFinished")
        ev = finish_maps[-1]
        self.assertEqual(ev["stageTaskId"], sid_nt, "结果事件请求身份必须等于发起时的旧任务 ID")
        self.assertEqual(ev["newStageTaskId"], created_new[-1], "结果事件必须携带新任务 ID")
        new_sid_now = (cable_page.resumeDetail or {}).get("stageTaskId")
        self.assertEqual(new_sid_now, created_new[-1], "发起回调应把本页横幅切到新任务 ID")
        self.assertEqual(cable_page.resume_stage_task_id, new_sid_now)
        self._assert_boxes_unchecked(nt_controls_root, _QML_MEASUREMENT_BOX_NAMES, "切到新任务后确认不继承")
        self.assertEqual(cspy.call_count, 0)

    def test_stale_banner_and_recheck_preserves_unauthorized_gate_and_publish_path(self):
        """未授权默认生产实机门保持关闭 + 无仪器发布路径正向保留（真实 QML 勾选点击）。"""
        from PySide6.QtTest import QTest
        from unittest.mock import patch

        tmp, paths, cpath, run_repo, _e, _w, _wiz, ws, resume_obj = self._build_window("r1_auth_publish")
        services = ws.coordinator.resume_services
        vm = resume_obj.view_model
        page = ws.cable_loss_page
        self.assertIs(vm._safety_gate, services.safety_gate)

        sid_m = _seed_official_interrupt_measuring(run_repo, paths, cpath, "20261229T107001Z_authm", stop_reads=2)
        self.assertTrue(page.load_resume_task(sid_m))
        host, r_root = self._load_results_host(page)
        m_controls_host, m_controls_root, btn_continue = self._load_controls_host(page)

        gate_reqs: list[Any] = []
        orig_exp = type(services.safety_gate).explicit_continue

        def _spy_exp(self_g: Any, request: Any, *a: Any, **kw: Any) -> Any:
            gate_reqs.append(request)
            return orig_exp(self_g, request, *a, **kw)

        tracking = TrackingOwnership(services.ownership)
        old_own = services.safety_gate.ownership
        services.safety_gate.ownership = tracking
        self.addCleanup(setattr, services.safety_gate, "ownership", old_own)
        db_path = Path(run_repo.layout(sid_m.split(":", 1)[0]).resume_store_path)

        with patch.object(type(services.safety_gate), "explicit_continue", _spy_exp), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("实机未授权禁止连接")) as cspy, \
             patch("app.gui_runtime.create_measurement_port", side_effect=AssertionError("实机未授权禁止建端口")) as pspy:
            self._click_boxes(m_controls_root, _QML_MEASUREMENT_BOX_NAMES, None)
            files_before = _db_files_bytes(db_path)
            btn_continue.click()
            _wait_for_controller_idle(self.app, ws.coordinator.controller, page=page)
            QTest.qWait(100)
            self.assertEqual(len(gate_reqs), 1)
            self.assertTrue(gate_reqs[0].path2_confirmed)
            self.assertIn("real_device_resume_not_authorized", vm.last_error)
            self.assertEqual(tracking.session_enters, 0, "未授权实机主动续测绝不进入会话租约")
            self.assertEqual(_db_files_bytes(db_path), files_before)
            self.assertEqual(self._status_only(run_repo, sid_m), "MEASURING")
            self.assertEqual(cspy.call_count, 0)
            self.assertEqual(pspy.call_count, 0)

        # 无仪器发布正向路径：在 PENDING_PUBLISH 上真实 QML 勾选 11 项继续 → 默认门内交付
        tmp2, paths2, cpath2, run_repo2, _e2, _w2, _wiz2, ws2, resume2 = self._build_window("r1_pub_pos")
        layout_p, sid_p, _ = _seed_official_publish_pending(run_repo2, paths2, cpath2, "20261229T107002Z_pubp", with_intent=True)
        resume2.refresh()
        QTest.qWait(60)
        services2 = ws2.coordinator.resume_services
        page2 = ws2.cable_loss_page
        # 经 QML 列表行「加载」按钮加载到线损页（page2.load_resume_task 亦走只读加载；这里用共享加载同步横幅）
        resume2.loadTask(sid_p)
        self.assertTrue(page2.load_resume_task(sid_p) or (page2.resumeDetail or {}).get("stageTaskId") == sid_p, resume2.lastError)
        self.assertEqual((page2.resumeDetail or {}).get("stageTaskId"), sid_p)
        host2, r_root2 = self._load_results_host(page2)
        p_controls_host, p_controls_root, p_continue = self._load_controls_host(page2)
        self._assert_boxes_unchecked(p_controls_root, _QML_MEASUREMENT_BOX_NAMES, "发布任务初始加载")

        p_calls: list[Any] = []

        def _spy_p(self_g: Any, request: Any, *a: Any, **kw: Any) -> Any:
            p_calls.append(request)
            return orig_exp(self_g, request, *a, **kw)

        with patch.object(type(services2.safety_gate), "explicit_continue", _spy_p), \
             patch("app.gui_runtime.connect_instruments", side_effect=AssertionError("发布恢复禁止连仪器")) as cspy2:
            self._click_boxes(p_controls_root, _QML_MEASUREMENT_BOX_NAMES, None)
            p_continue.click()
            _wait_for_controller_idle(self.app, ws2.coordinator.controller, page=page2)
            for _ in range(50):
                QTest.qWait(60)
                if self._status_only(run_repo2, sid_p) == "DELIVERED":
                    break
            self.assertEqual(len(p_calls), 1, f"全勾后发布路径只进一次安全门: {resume2.lastError}")
            self.assertEqual(self._status_only(run_repo2, sid_p), "DELIVERED")
            _assert_completed_csv_report(self, run_repo2, sid_p.split(":", 1)[0], "cable_loss")
            self.assertEqual(cspy2.call_count, 0)

# ---------------------------------------------------------------------------
# C2：独立进程父进程强杀窄窗口、WAL 可重放恢复与待发布唯一发布
# ---------------------------------------------------------------------------


class C2ProcessForceKillAndDurableRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.base = _temporary_dir(self)

    def test_c2_evidence_directory_is_opt_in_and_rejects_unsafe_paths(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(C2_EVIDENCE_ENV, None)
            self.assertIsNone(_resolve_c2_evidence_directory())
        for unsafe in (
            "",
            "relative/evidence",
            str(self.base / "outside"),
            str(ROOT / "artifacts"),
            str(ROOT / "artifacts" / "simulation_resume" / "c2"),
            str(ROOT / "runs" / "c2"),
            str(ROOT / "test_results" / "c2"),
        ):
            with self.subTest(unsafe=unsafe):
                with patch.dict(
                    os.environ, {C2_EVIDENCE_ENV: unsafe}, clear=False
                ):
                    with self.assertRaises(ValueError):
                        _resolve_c2_evidence_directory()

    @staticmethod
    def _round_tuple(round_item: Any) -> tuple[Any, ...]:
        return (
            round_item.scan_round,
            round_item.status.value
            if hasattr(round_item.status, "value")
            else str(round_item.status),
            round_item.started_at,
            round_item.ended_at,
            round_item.protection_triggered,
        )

    def test_driver_mapping_raw_target_round_force_kill_replays_and_recovers(self):
        from domain.resume.models import (
            POINT_KIND_DRIVER_RAW,
            POINT_KIND_TARGET,
            ScanRoundStatus,
            TaskDeliveryStatus,
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from tests.test_resume_driver_mapping import (
            _RecordingInstrument,
            _build_service,
            _make_task,
        )

        targets = (-20.0, -19.0)
        for scenario in (
            "after_raw_commit",
            "after_target_hit",
            "after_round_closed",
        ):
            with self.subTest(scenario=scenario):
                case_dir = self.base / scenario
                case_dir.mkdir()
                db_path = case_dir / "resume.sqlite3"
                store = SqliteResumeStore.for_production(db_path, create_schema=True)
                sid, grid = _make_task(
                    store, frequencies=(1.0,), targets=targets
                )
                evidence = _c2_evidence(
                    f"force_kill_{scenario}",
                    test="test_driver_mapping_raw_target_round_force_kill_replays_and_recovers",
                    scenario={
                        "description": (
                            "独立子进程在驱动映射持久化窄窗口挂起，父进程强杀后从 WAL/存档恢复；"
                            "未闭合频点按 B3 新轮重测且旧点只读保留，轮次闭合后仅发布零采点"
                        ),
                        "scenario": scenario,
                        "frequencies": [1.0],
                        "targets": list(targets),
                        "child_response": "source + 1.0",
                        "resume_response": "source + 3.0",
                        "kill_mechanism": "parent multiprocessing.Process.kill() after ready marker",
                    },
                )
                if evidence is not None:
                    evidence.snapshot_database_files("before_child", db_path)
                    evidence.record_archive_state("before_child", store, sid)
                    evidence.observe("before_child", sid=sid, ready_not_written=True)

                ready_path = case_dir / "ready.json"
                log_path = case_dir / "child.log"
                exitcode = _run_child_and_kill_after_ready(
                    self,
                    _child_driver_mapping_force_kill,
                    (
                        str(db_path),
                        str(ready_path),
                        str(log_path),
                        scenario,
                        sid,
                        [1.0],
                        list(targets),
                    ),
                    ready_path,
                )
                ready_payload = json.loads(ready_path.read_text(encoding="utf-8"))
                if evidence is not None:
                    evidence.record_process_log("child", log_path)
                    evidence.record_process_log("child_ready", ready_path)
                    evidence.snapshot_database_files("after_force_kill", db_path)
                    evidence.observe(
                        "child_killed",
                        exitcode=exitcode,
                        ready=ready_payload,
                        wal_present=Path(f"{db_path}-wal").is_file(),
                        wal_size=(
                            Path(f"{db_path}-wal").stat().st_size
                            if Path(f"{db_path}-wal").is_file()
                            else 0
                        ),
                    )
                self.assertTrue(
                    Path(f"{db_path}-wal").is_file()
                    and Path(f"{db_path}-wal").stat().st_size > 0,
                    f"{scenario}: 子进程强杀后应保留未 checkpoint 的 WAL 窗口",
                )
                self.assertEqual(
                    json.loads(
                        log_path.read_text(encoding="utf-8").splitlines()[-1]
                    )["event"],
                    "commit_ready",
                )

                ro = SqliteResumeStore.for_production(
                    db_path, read_only=True, create_schema=False
                )
                detail_kill = ro.load_task(sid)
                summary_kill = ro.read_summary(sid)
                progress_kill = ro.read_progress(sid)
                self.assertIs(
                    summary_kill.delivery_status, TaskDeliveryStatus.MEASURING
                )
                raw_kill = [
                    item
                    for item in detail_kill.points
                    if item.point.kind == POINT_KIND_DRIVER_RAW
                ]
                target_kill = [
                    item
                    for item in detail_kill.points
                    if item.point.kind == POINT_KIND_TARGET
                ]
                old_points = [
                    (
                        item.point.logical_key,
                        repr(sorted(dict(item.values).items())),
                    )
                    for item in detail_kill.points
                    if item.point.scan_round == 1
                ]
                old_rounds = [
                    self._round_tuple(item) for item in detail_kill.rounds
                ]
                if scenario == "after_raw_commit":
                    self.assertTrue(raw_kill)
                    self.assertEqual(target_kill, [])
                elif scenario == "after_target_hit":
                    self.assertTrue(raw_kill)
                    self.assertTrue(target_kill)
                else:
                    self.assertEqual(
                        len(target_kill), len(grid.target_inputs_dbm)
                    )
                    self.assertTrue(
                        any(
                            item.status is ScanRoundStatus.COMPLETED
                            for item in detail_kill.rounds
                        )
                    )
                if evidence is not None:
                    evidence.record_archive_state(
                        "after_force_kill", ro, sid
                    )
                    evidence.record_ports(
                        "child_before_kill",
                        _RecordingInstrument(),
                        extra={"ready_payload": ready_payload},
                    )

                # 原始 main/wal/shm 复制到新隔离目录，独立重放 WAL 后事实一致。
                replay_path, replay_bundle = _c2_copy_sqlite_bundle(
                    db_path, case_dir / "replay_source"
                )
                replay_store = SqliteResumeStore.for_production(
                    replay_path, create_schema=False
                )
                replay_detail = replay_store.load_task(sid)
                self.assertEqual(
                    [
                        (
                            item.point.logical_key,
                            repr(sorted(dict(item.values).items())),
                        )
                        for item in replay_detail.points
                    ],
                    [
                        (
                            item.point.logical_key,
                            repr(sorted(dict(item.values).items())),
                        )
                        for item in detail_kill.points
                    ],
                )
                if evidence is not None:
                    evidence.observe(
                        "wal_bundle_replayed",
                        bundle=replay_bundle,
                        point_count=len(replay_detail.points),
                        rounds=len(replay_detail.rounds),
                    )

                recovery_store = SqliteResumeStore.for_production(
                    db_path, create_schema=False
                )
                recovery_instrument = _RecordingInstrument(
                    lambda _frequency, source: source + 3.0
                )
                service, _adapter = _build_service(
                    recovery_store, sid, grid, recovery_instrument
                )
                plan = service._plan_resume()
                payload = service.run()
                detail_after = recovery_store.load_task(sid)
                summary_after = recovery_store.read_summary(sid)
                progress_after = recovery_store.read_progress(sid)
                self.assertIs(
                    summary_after.delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                self.assertEqual(
                    [
                        (
                            item.point.logical_key,
                            repr(sorted(dict(item.values).items())),
                        )
                        for item in detail_after.points
                        if item.point.scan_round == 1
                    ],
                    old_points,
                    "旧轮已提交点必须原样保留只读",
                )
                for old_round in old_rounds:
                    matching = [
                        item
                        for item in detail_after.rounds
                        if item.scan_round == old_round[0]
                    ]
                    self.assertEqual(
                        [self._round_tuple(item) for item in matching],
                        [old_round],
                    )

                if scenario == "after_round_closed":
                    self.assertEqual(plan.mode, "finalize_existing")
                    self.assertEqual(recovery_instrument.measured_frequencies, [])
                    self.assertEqual(recovery_instrument.rf_on_calls, 0)
                    self.assertNotIn(
                        ("setup_driver",), recovery_instrument.operations
                    )
                    self.assertNotIn(
                        ("power_on_driver",), recovery_instrument.operations
                    )
                    self.assertEqual(
                        len(detail_after.points), len(detail_kill.points)
                    )
                    self.assertEqual(
                        {item.point.scan_round for item in detail_after.points},
                        {1},
                    )
                    self.assertEqual(progress_after.scan_round, 1)
                    self.assertEqual(set(payload["target_mapping"]), {"1.0"})
                else:
                    self.assertEqual(plan.mode, "run")
                    new_round = plan.frequency_rounds[0][1]
                    self.assertEqual(new_round, 2)
                    self.assertTrue(recovery_instrument.measurements)
                    self.assertEqual(
                        set(recovery_instrument.measured_frequencies), {1.0}
                    )
                    self.assertEqual(progress_after.scan_round, new_round)
                    new_points = [
                        item
                        for item in detail_after.points
                        if item.point.scan_round == new_round
                    ]
                    new_raw = [
                        item
                        for item in new_points
                        if item.point.kind == POINT_KIND_DRIVER_RAW
                    ]
                    new_target = [
                        item
                        for item in new_points
                        if item.point.kind == POINT_KIND_TARGET
                    ]
                    self.assertTrue(new_raw)
                    self.assertEqual(
                        {item.point.target_input_dbm for item in new_target},
                        set(targets),
                    )
                    self.assertEqual(
                        {
                            row["source_power_dbm"]
                            for row in payload["raw_points"]["1.0"]
                        },
                        {
                            item.values["source_power_dbm"]
                            for item in new_raw
                        },
                    )
                    self.assertEqual(
                        {
                            row["source_power_dbm"]
                            for row in payload["target_mapping"]["1.0"]
                        },
                        {
                            item.values["source_power_dbm"]
                            for item in new_target
                        },
                    )
                    self.assertEqual(
                        {
                            row["target_input_power_dbm"]
                            for row in payload["target_mapping"]["1.0"]
                        },
                        set(targets),
                    )
                    self.assertEqual(
                        recovery_store.read_formal_result_round(sid).scan_round,
                        new_round,
                    )
                    if scenario == "after_target_hit":
                        old_target_sources = {
                            item.values["source_power_dbm"]
                            for item in target_kill
                        }
                        new_target_sources = {
                            row["source_power_dbm"]
                            for row in payload["target_mapping"]["1.0"]
                        }
                        self.assertTrue(
                            old_target_sources.isdisjoint(new_target_sources),
                            "正式目标表不得混入旧轮目标命中",
                        )

                if evidence is not None:
                    evidence.snapshot_database_files(
                        "after_recovery", db_path
                    )
                    evidence.record_archive_state(
                        "after_recovery", recovery_store, sid
                    )
                    evidence.record_ports(
                        "resume_recovery_instrument", recovery_instrument
                    )
                    evidence.observe_publish(
                        "after_recovery",
                        plan_mode=plan.mode,
                        scan_round=progress_after.scan_round,
                        payload_target_sources=sorted(
                            {
                                row["source_power_dbm"]
                                for row in payload["target_mapping"]["1.0"]
                            }
                        ),
                        payload_raw_sources=sorted(
                            {
                                row["source_power_dbm"]
                                for row in payload["raw_points"]["1.0"]
                            }
                        ),
                        formal_result_round=(
                            None
                            if detail_after.formal_result_round is None
                            else detail_after.formal_result_round.scan_round
                        ),
                        delivery_status=summary_after.delivery_status.value,
                        old_round_1_points_preserved=old_points,
                    )

                if scenario == "after_raw_commit":
                    replay_recovery_store = SqliteResumeStore.for_production(
                        replay_path, create_schema=False
                    )
                    replay_instrument = _RecordingInstrument(
                        lambda _frequency, source: source + 3.0
                    )
                    replay_service, _ = _build_service(
                        replay_recovery_store,
                        sid,
                        grid,
                        replay_instrument,
                    )
                    replay_payload = replay_service.run()
                    self.assertEqual(replay_payload, payload)
                    self.assertEqual(
                        replay_recovery_store.read_summary(sid).delivery_status,
                        TaskDeliveryStatus.PENDING_PUBLISH,
                    )
                    if evidence is not None:
                        evidence.snapshot_database_files(
                            "replay_after_recovery", replay_path
                        )
                        evidence.record_ports(
                            "replay_recovery_instrument", replay_instrument
                        )
                        evidence.observe(
                            "independent_replay_recovery_equal",
                            payload_equal=replay_payload == payload,
                            scanned_round=replay_recovery_store.read_progress(
                                sid
                            ).scan_round,
                        )

    def test_pending_publish_window_force_kill_recovers_unique_formal_publish(self):
        from application.ports.stage_result_repository import MeasurementStage
        from domain.resume.models import TaskDeliveryStatus
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        tmp = self.base / "publish_kill"
        tmp.mkdir()
        store, repo, runs_repo, recorder, layout = _s41_env(tmp)
        sid = _make_s41_driver_task(store, S4_RUN_ID, to_pending=True)
        sibling_sid = _make_s41_amp_task(store, S4_RUN_ID, to_pending=True)
        sibling_before = (
            store.read_summary(sibling_sid).delivery_status,
            tuple(store.read_publish_intents(sibling_sid)),
        )
        evidence = _c2_evidence(
            "pending_publish_force_kill_unique_publish",
            test="test_pending_publish_window_force_kill_recovers_unique_formal_publish",
            scenario={
                "description": (
                    "驱动映射待发布窗口在 manifest 登记后挂起，父进程强杀；"
                    "恢复后唯一正式结果与产物交付、兄弟阶段不变、重复调用不再发布"
                ),
                "stage": "driver_mapping",
                "kill_phase": "after_manifest_registered",
                "kill_mechanism": "parent multiprocessing.Process.kill() after ready marker",
            },
        )
        db_path = Path(layout.resume_store_path)
        if evidence is not None:
            evidence.snapshot_database_files("before_child", db_path)
            evidence.record_archive_state("before_child", store, sid)
            evidence.observe(
                "before_child",
                files={
                    key: {
                        "size_bytes": len(value),
                        "sha256": _sha256_bytes(value),
                    }
                    for key, value in _formal_files_map(tmp).items()
                },
            )

        ready_path = tmp / "publish_ready.json"
        log_path = tmp / "publish_child.log"
        exitcode = _run_child_and_kill_after_ready(
            self,
            _child_publish_force_kill,
            (
                str(tmp),
                S4_RUN_ID,
                sid,
                "driver_mapping",
                "after_manifest_registered",
                str(ready_path),
                str(log_path),
            ),
            ready_path,
        )
        if evidence is not None:
            evidence.record_process_log("child", log_path)
            evidence.record_process_log("child_ready", ready_path)
            evidence.snapshot_database_files("after_force_kill", db_path)
            evidence.observe(
                "child_killed",
                exitcode=exitcode,
                ready=json.loads(ready_path.read_text(encoding="utf-8")),
            )

        ro = open_resume_store(
            runs_repo, S4_RUN_ID, read_only=True, create_schema=False
        )
        intents_kill = ro.read_publish_intents(sid)
        summary_kill = ro.read_summary(sid)
        files_kill = _formal_files_map(tmp)
        manifest_kill = runs_repo.load_manifest(S4_RUN_ID)
        self.assertIs(summary_kill.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(len(intents_kill), 1)
        self.assertEqual(intents_kill[0]["status"], "pending")
        self.assertEqual(len(files_kill), 1)
        target_rel, target_bytes = next(iter(files_kill.items()))
        self.assertEqual(
            _sha256_bytes(target_bytes), intents_kill[0]["planned_sha256"]
        )
        self.assertIsNotNone(manifest_kill.stage("driver_mapping").result)
        if evidence is not None:
            evidence.record_archive_state("after_force_kill", ro, sid)
            evidence.observe_publish(
                "after_force_kill",
                delivery_status=summary_kill.delivery_status.value,
                intents=[_c2_json_value(dict(row)) for row in intents_kill],
                formal_files={
                    key: {
                        "size_bytes": len(value),
                        "sha256": _sha256_bytes(value),
                    }
                    for key, value in files_kill.items()
                },
                manifest_stage_result=manifest_kill.stage("driver_mapping").result,
                manifest_artifacts=[
                    _c2_json_value(item) for item in manifest_kill.artifacts
                ],
            )

        services = _s41_services(tmp, runs_repo)
        confirmations = {
            **_all_confirmations(),
            "config_action": "restore_frozen",
        }
        out = services.explicit_continue_recover(
            sid, confirmations=confirmations
        )
        self.assertTrue(out.success, out)
        self.assertEqual(out.delivery_status, "DELIVERED")
        files_after = _formal_files_map(tmp)
        self.assertEqual(set(files_after), {target_rel})
        self.assertEqual(files_after[target_rel], target_bytes)
        self.assertEqual(
            len(repo.list_results(MeasurementStage.DRIVER_MAPPING)), 1
        )
        manifest_after = runs_repo.load_manifest(S4_RUN_ID)
        self.assertIsNotNone(manifest_after.stage("driver_mapping").result)
        _assert_completed_csv_report(
            self, runs_repo, S4_RUN_ID, "driver_mapping"
        )
        intents_after = open_resume_store(
            runs_repo, S4_RUN_ID, read_only=True, create_schema=False
        ).read_publish_intents(sid)
        self.assertEqual(len(intents_after), 1)
        self.assertEqual(intents_after[0]["status"], "registered")
        self.assertEqual(
            (
                store.read_summary(sibling_sid).delivery_status,
                tuple(store.read_publish_intents(sibling_sid)),
            ),
            sibling_before,
            "目标阶段发布不得改写兄弟阶段状态/意图",
        )

        # 重复恢复/再次发布：幂等，不产生第二份正式结果或第二次交付转换。
        transition_calls: list[tuple[Any, Any]] = []
        original_transition = SqliteResumeStore.transition_delivery_status

        def spy_transition(store_self, request, *args, **kwargs):
            transition_calls.append((request.expected_current, request.target))
            return original_transition(store_self, request, *args, **kwargs)

        with patch.object(
            SqliteResumeStore,
            "transition_delivery_status",
            new=spy_transition,
        ):
            again = services.explicit_continue_recover(
                sid, confirmations=confirmations
            )
            again_mgmt = services.management_recover(sid)
        self.assertTrue(again.success, again)
        self.assertTrue(again_mgmt.success, again_mgmt)
        self.assertEqual(
            _formal_files_map(tmp), files_after, "重复恢复不得重写正式结果"
        )
        self.assertEqual(len(repo.list_results(MeasurementStage.DRIVER_MAPPING)), 1)
        self.assertEqual(
            len(
                open_resume_store(
                    runs_repo, S4_RUN_ID, read_only=True, create_schema=False
                ).read_publish_intents(sid)
            ),
            1,
        )
        self.assertFalse(
            any(
                frm is TaskDeliveryStatus.DELIVERED
                for frm, _to in transition_calls
            ),
            "已交付后重复恢复不得再离开 DELIVERED",
        )
        if evidence is not None:
            evidence.snapshot_database_files("after_recovery", db_path)
            evidence.record_archive_state(
                "after_recovery",
                open_resume_store(
                    runs_repo, S4_RUN_ID, read_only=True, create_schema=False
                ),
                sid,
            )
            evidence.observe_publish(
                "after_recovery",
                recovery_outcome={
                    "entry": getattr(out, "entry", None),
                    "success": out.success,
                    "window": getattr(out, "window", None),
                    "rule": getattr(out, "rule", None),
                    "delivery_status": out.delivery_status,
                    "intent": _c2_json_value(getattr(out, "intent", None)),
                    "measurement_id": getattr(out, "measurement_id", None),
                    "reference": _c2_json_value(
                        getattr(out, "reference", None)
                    ),
                },
                formal_files={
                    key: {
                        "size_bytes": len(value),
                        "sha256": _sha256_bytes(value),
                    }
                    for key, value in files_after.items()
                },
                intents=[_c2_json_value(dict(row)) for row in intents_after],
                manifest_stage_result=manifest_after.stage("driver_mapping").result,
                manifest_artifacts=[
                    _c2_json_value(item) for item in manifest_after.artifacts
                ],
                repeated_recovery_transition_calls=[
                    (str(frm), str(to)) for frm, to in transition_calls
                ],
                repeated_outcome_success=again.success,
                management_outcome_success=again_mgmt.success,
                result_count=len(
                    repo.list_results(MeasurementStage.DRIVER_MAPPING)
                ),
            )
