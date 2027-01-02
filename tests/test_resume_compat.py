"""S4.3：旧消费者兼容、历史正式结果保持、旧部分结果只读隔离与兼容层清零。

覆盖 ``docs/断点续测-实施计划.md`` S4.3 审查判据中由本模块直接承担的部分：

- 固定历史 v1/v2 manifest（含历史 ``not_applicable`` 产物记录）读取前后逐字段与字节
  SHA-256 相等，历史完整结果加载摘要与列举条目不变；
- 旧运行无 ``resume.sqlite3`` 时旧非主功放历史结果报告定位/打开状态固定为
  ``NOT_APPLICABLE``（只读等效），无仪器调用、无会话锁、无新文件生成、不创建阶段任务
  SQLite 库、不改写历史 ``not_applicable``；
- 旧部分结果只读可见但不进入正式阶段结果仓储/显式加载/校准输入/正式报告来源；
- 历史整运行删除（``RunHistoryService.delete_runs``）与阶段删除
  （``ResumeManagementPort.delete_task``）入口独立、不互相借用，批量删除拒绝
  非历史运行标识与 ``stage_task_id`` 形态目标；
- ``ResultReportState`` 向后兼容；无临时 ``compat``/``shim``/``re_export``/``_old``
  兼容层模块或别名。
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import inspect
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from application.archival_service import ResultArchivalService
from application.dto import (
    DriverMappingRawPoint,
    DriverPowerMappingMeasurementResult,
    MeasurementStatus,
)
from application.dto.archival import ArchivalRequest
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.inputs.explicit_stage_input import load_selected_stage_result
from application.ports.gui_data_service import RESULT_SOURCE_RUN, RESULT_SOURCE_STAGE
from application.ports.resume_management import ResumeManagementPort
from application.run_history_service import RunHistoryService
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultReference,
)
from application.run_stages import RunStageRecorder, StageInputUnavailable
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DEFAULT_STAGE_NAMES,
    DRIVER_MAPPING_INPUT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    RunManifest,
    RunStatus,
    StageStatus,
    default_manifest,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.gui_data_service import ResultQueryAdapter
from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from presentation.qt.calibration_selection import (
    CABLE_LOSS_KEY,
    DRIVER_MAPPING_KEY,
    CalibrationSelection,
)
from presentation.qt.load_target_model import (
    UNFINISHED_LOAD_KEY,
)
from presentation.qt.stage_result_loading import load_selected_result

ROOT = Path(__file__).resolve().parents[1]

CREATED_AT_TEXT = "2026-10-28T01:02:03Z"
CREATED_AT = datetime(2026, 10, 28, 1, 2, 3, tzinfo=timezone.utc)

V1_RUN_ID = "20261028T010203Z_v1leg001"
V2_RUN_ID = "20261027T010203Z_v2leg001"
PARTIAL_RUN_IDS = {
    STAGE_CABLE_LOSS: "20261026T010203Z_pcl00001",
    STAGE_DRIVER_MAPPING: "20261026T010203Z_pdm00001",
    STAGE_AMPLIFIER: "20261026T010203Z_pam00001",
}

S43_IN_SCOPE_SOURCE_FILES = (
    "application/run_history_service.py",
    "application/dto/run_history.py",
    "application/run_stages.py",
    "application/archival_service.py",
    "presentation/qt/calibration_selection.py",
    "presentation/qt/stage_result_loading.py",
    "presentation/qt/quick/history_session.py",
)


def _amplifier_doc(run_id: str) -> dict:
    return {
        "measurement_type": "amplifier",
        "status": "completed",
        "run_id": run_id,
        "created_at": CREATED_AT_TEXT,
        "results": {
            "5.2": {
                "compression_type": "1dB",
                "compression_point": {},
                "small_signal_gain_db": 20.0,
                "compression_achieved": False,
                "sweep_data": {
                    "sg_power": [-20.0, -15.0],
                    "input_power_dut": [-10.0, -5.0],
                    "output_power_dut": [10.0, 14.0],
                    "gain": [20.0, 19.0],
                },
            }
        },
    }


def _cable_loss_doc(run_id: str) -> dict:
    return {
        "measurement_type": "cable_loss",
        "status": "completed",
        "run_id": run_id,
        "created_at": CREATED_AT_TEXT,
        "cable_losses": {"5.2": {"cable1": 1.5, "cable2": 1.8}},
    }


def _driver_mapping_doc(run_id: str) -> dict:
    return DriverPowerMappingMeasurementResult(
        run_id=run_id,
        created_at=CREATED_AT_TEXT,
        raw_points=(
            DriverMappingRawPoint(
                frequency_ghz="5.2",
                source_power_dbm=-20.0,
                driver_output_power_dbm=-5.0,
            ),
        ),
    ).to_dict()


def _fake_report_plots(result, output_dir):
    """夹具绘图替身：避免渲染 matplotlib，仅写出报告引用的占位 PNG。"""
    del result
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "amplifier_p_in_vs_p_out.png"
    path.write_bytes(b"fake-plot")
    return {"p_in_vs_p_out": path}, ()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_tree_hashes(root: Path) -> dict[str, str]:
    """root 下全部文件相对路径 -> 内容 SHA-256（只读快照，不含会变的 -shm）。"""
    if not root.exists():
        return {}
    return {
        item.relative_to(root).as_posix(): _sha256(item.read_bytes())
        for item in sorted(root.rglob("*"))
        if item.is_file() and not item.name.endswith("-shm")
    }


def _assert_manifest_fields_equal(test: unittest.TestCase, before: RunManifest, after: RunManifest):
    for field in dataclasses.fields(RunManifest):
        name = field.name
        if name in ("stages",):
            left = {k: v.to_dict() for k, v in getattr(before, name).items()}
            right = {k: v.to_dict() for k, v in getattr(after, name).items()}
            test.assertEqual(left, right, name)
        elif name in ("inputs", "outputs", "artifacts"):
            left = [item.to_dict() for item in getattr(before, name)]
            right = [item.to_dict() for item in getattr(after, name)]
            test.assertEqual(left, right, name)
        else:
            test.assertEqual(getattr(before, name), getattr(after, name), name)


class _TreeFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = PathService(self.base)
        self.runs = RunRepository(root=self.base / "runs", paths=self.paths)
        self.history = FileRunHistoryRepository(runs=self.runs)
        self.stage_repo = FileStageResultRepository(paths=self.paths)
        self.query = ResultQueryAdapter(
            self.paths,
            run_history=self.history,
            stage_results=self.stage_repo,
        )

    def _service(self, *, archival=None, deletions=None, discovery=None, locations=None):
        service = RunHistoryService(
            statuses=self.history,
            archival=archival,
            locations=locations if locations is not None else self.history,
            deletions=deletions,
            results=self.query,
        )
        service._report_discovery = discovery
        return service


def _write_v1_manifest_fixture(runs: RunRepository) -> str:
    """写入固定 v1 manifest 与旧运行目录完整线损结果（无 resume.sqlite3）。"""
    run_id = V1_RUN_ID
    layout, _ = runs.create_run({"run_id": run_id}, run_id=run_id)
    rel = CABLE_LOSS_INPUT_PATH
    doc = _cable_loss_doc(run_id)
    target = layout.run_directory / Path(*rel.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(
        json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    )
    ref_data = target.read_bytes()

    manifest = default_manifest(
        run_id, created_at=CREATED_AT_TEXT, software_version="fixture-v1"
    ).to_dict()
    manifest["schema_version"] = 1
    manifest.pop("artifacts", None)
    manifest["status"] = "completed"
    manifest["stages"][STAGE_CABLE_LOSS]["status"] = "completed"
    manifest["stages"][STAGE_CABLE_LOSS]["result"] = rel
    manifest["stages"][STAGE_CABLE_LOSS]["started_at"] = CREATED_AT_TEXT
    manifest["stages"][STAGE_CABLE_LOSS]["ended_at"] = CREATED_AT_TEXT
    for other in (STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER):
        manifest["stages"][other]["status"] = "skipped"
    manifest["inputs"] = [
        item for item in manifest.get("inputs", []) if item["path"] != rel
    ] + [
        {
            "path": rel,
            "sha256": _sha256(ref_data),
            "size_bytes": len(ref_data),
            "created_at": CREATED_AT_TEXT,
            "stage": STAGE_CABLE_LOSS,
        }
    ]
    layout.manifest_path.write_bytes(
        json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    )
    return run_id


def _write_v2_not_applicable_fixture(runs: RunRepository) -> str:
    """写入固定 v2 manifest：线损/驱放含历史 not_applicable，主功放含 completed 报告。"""
    run_id = V2_RUN_ID
    layout, _ = runs.create_run({"run_id": run_id}, run_id=run_id)
    run_dir = layout.run_directory
    rel_c = CABLE_LOSS_INPUT_PATH
    rel_d = DRIVER_MAPPING_INPUT_PATH
    rel_a = AMPLIFIER_RESULT_PATH
    refs = {}
    for rel, doc in (
        (rel_c, _cable_loss_doc(run_id)),
        (rel_d, _driver_mapping_doc(run_id)),
        (rel_a, _amplifier_doc(run_id)),
    ):
        p = run_dir / Path(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(
            json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        )
        data = p.read_bytes()
        refs[rel] = {
            "path": rel,
            "sha256": _sha256(data),
            "size_bytes": len(data),
            "created_at": CREATED_AT_TEXT,
        }

    archival = ResultArchivalService(
        runs=runs,
        generator=ArchiveArtifactGenerator(runs, report_plot_renderer=_fake_report_plots),
    )
    manifest = default_manifest(
        run_id, created_at=CREATED_AT_TEXT, software_version="fixture-v2"
    ).to_dict()
    manifest["schema_version"] = 2
    manifest["status"] = "completed"
    for stage, rel in (
        (STAGE_CABLE_LOSS, rel_c),
        (STAGE_DRIVER_MAPPING, rel_d),
        (STAGE_AMPLIFIER, rel_a),
    ):
        manifest["stages"][stage]["status"] = "completed"
        manifest["stages"][stage]["result"] = rel
        manifest["stages"][stage]["started_at"] = CREATED_AT_TEXT
        manifest["stages"][stage]["ended_at"] = CREATED_AT_TEXT
        bucket = "inputs" if rel.startswith("inputs/") else "outputs"
        manifest[bucket].append(
            {**refs[rel], "stage": stage, "description": "历史完整结果"}
        )
    manifest["artifacts"] = []
    layout.manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    outcome = archival.archive(ArchivalRequest(run_id, STAGE_AMPLIFIER))
    assert outcome.report.status is ArtifactStatus.COMPLETED, outcome.report.reason

    # 追加历史非主功放 not_applicable 记录（带 source_result 与旧式无 source_result 两种形态）。
    manifest = json.loads(layout.manifest_path.read_text(encoding="utf-8"))
    na_records = [
        ArtifactRecord(
            kind=ArtifactKind.CSV,
            status=ArtifactStatus.NOT_APPLICABLE,
            source_result=rel_c,
            created_at=CREATED_AT_TEXT,
        ).to_dict(),
        ArtifactRecord(
            kind=ArtifactKind.REPORT,
            status=ArtifactStatus.NOT_APPLICABLE,
            source_result=rel_c,
            created_at=CREATED_AT_TEXT,
        ).to_dict(),
        ArtifactRecord(
            kind=ArtifactKind.CSV,
            status=ArtifactStatus.NOT_APPLICABLE,
            source_result=None,
            created_at=CREATED_AT_TEXT,
        ).to_dict(),
        ArtifactRecord(
            kind=ArtifactKind.REPORT,
            status=ArtifactStatus.NOT_APPLICABLE,
            source_result=None,
            created_at=CREATED_AT_TEXT,
        ).to_dict(),
    ]
    # 保持同 (kind, source_result) 不冲突：无 source_result 的两条与带 rel_c 的键不同。
    existing_artifacts = list(manifest["artifacts"])
    manifest["artifacts"] = existing_artifacts + na_records
    layout.manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return run_id


class LegacyManifestAndNotApplicablePreservationTests(_TreeFixture):
    """固定历史 v1/v2 manifest 与 not_applicable 样例前后逐字段/SHA-256 不变。"""

    def test_fixed_v1_v2_manifests_and_not_applicable_records_unchanged(self):
        self.assertEqual(_write_v1_manifest_fixture(self.runs), V1_RUN_ID)
        self.assertEqual(_write_v2_not_applicable_fixture(self.runs), V2_RUN_ID)

        v1_layout = self.runs.layout(V1_RUN_ID)
        v2_layout = self.runs.layout(V2_RUN_ID)
        v1_bytes_before = v1_layout.manifest_path.read_bytes()
        v2_bytes_before = v2_layout.manifest_path.read_bytes()
        self.assertEqual(
            json.loads(v1_bytes_before.decode("utf-8"))["schema_version"], 1
        )
        self.assertNotIn(
            "artifacts", json.loads(v1_bytes_before.decode("utf-8"))
        )
        self.assertEqual(
            json.loads(v2_bytes_before.decode("utf-8"))["schema_version"], 2
        )

        # 直接从磁盘原始 JSON 与仓储加载双重核对。
        raw_v1 = json.loads(v1_bytes_before.decode("utf-8"))
        raw_v2 = json.loads(v2_bytes_before.decode("utf-8"))
        before_v1 = RunManifest.from_dict(copy.deepcopy(raw_v1))
        before_v2 = RunManifest.from_dict(copy.deepcopy(raw_v2))
        loaded_before_v1 = self.runs.load_manifest(V1_RUN_ID)
        loaded_before_v2 = self.runs.load_manifest(V2_RUN_ID)
        _assert_manifest_fields_equal(self, before_v1, loaded_before_v1)
        _assert_manifest_fields_equal(self, before_v2, loaded_before_v2)
        self.assertEqual(
            tuple(r.to_dict() for r in loaded_before_v2.artifacts if r.status is ArtifactStatus.NOT_APPLICABLE),
            tuple(r for r in raw_v2["artifacts"] if r["status"] == "not_applicable"),
        )

        # 历史列表与列举条目/加载结果在只读调用前后完全不变。
        list_before = [
            (r.result_id, r.filename, r.file_type, r.modified_at, r.source, r.run_id, r.source_result)
            for r in self.query.list_results()
        ]
        load_before = {
            r.result_id: self.query.load(r.result_id).result.to_dict()
            for r in self.query.list_results()
        }
        # 运行目录兼容分支共列出 4 份完整历史结果（V1 线损 1 + V2 三阶段 3）。
        self.assertEqual(len(list_before), 4)
        self.assertTrue(
            all(r.source == RESULT_SOURCE_RUN for r in self.query.list_results())
        )

        archive_calls: list[object] = []

        class _GuardArchival:
            def archive(self, request, **kwargs):
                archive_calls.append(request)
                raise AssertionError("旧报告定位不得触发归档/产物生成")

        service = self._service(archival=_GuardArchival())  # type: ignore[arg-type]
        rid_v1 = f"run::{V1_RUN_ID}::{CABLE_LOSS_INPUT_PATH}"
        rid_v2_c = f"run::{V2_RUN_ID}::{CABLE_LOSS_INPUT_PATH}"
        rid_v2_d = f"run::{V2_RUN_ID}::{DRIVER_MAPPING_INPUT_PATH}"
        rid_v2_a = f"run::{V2_RUN_ID}::{AMPLIFIER_RESULT_PATH}"

        # 只读发现端口若被旧运行触发调用也记录之；旧运行无库且无任务行时不得伪造任务。
        class _EmptyDiscovery:
            def __init__(self):
                self.load_calls = []
                self.summary_calls = []

            def load_task(self, sid):
                self.load_calls.append(sid)
                from application.ports.resume_store import ResumeStoreError

                raise ResumeStoreError(
                    "阶段任务不存在",
                    stage_task_id=sid,
                    reason_code="stage_task_not_found",
                )

            def read_summary(self, sid):
                self.summary_calls.append(sid)
                return self.load_task(sid)

        discovery = _EmptyDiscovery()
        service._report_discovery = discovery
        instrument_calls: list[object] = []

        with (
            patch("instrument.session.ManagedInstrumentSession", side_effect=lambda *a, **k: instrument_calls.append((a, k))),
            patch.object(RunRepository, "hold_storage_lock", side_effect=AssertionError("只读定位不得取存储锁")),
            patch.object(RunRepository, "hold_session_guard", side_effect=AssertionError("只读定位不得取会话守卫")),
        ):
            loc_v1 = service.report_for_result(rid_v1)
            loc_c = service.report_for_result(rid_v2_c)
            loc_d = service.report_for_result(rid_v2_d)
            loc_a = service.report_for_result(rid_v2_a)

        # 旧线损/驱放（无阶段任务库且无新阶段任务行）保持 NOT_APPLICABLE。
        for loc in (loc_v1, loc_c, loc_d):
            self.assertIs(loc.state, ResultReportState.NOT_APPLICABLE, loc.reason)
            self.assertIsNone(loc.location)
            self.assertEqual(
                service.report_for_result(loc.result_id).state,
                ResultReportState.NOT_APPLICABLE,
            )
        # 旧运行目录主功放完整结果按 manifest 精确定位 AVAILABLE。
        self.assertIs(loc_a.state, ResultReportState.AVAILABLE, loc_a.reason)
        self.assertEqual(
            Path(loc_a.location).resolve(),
            (v2_layout.run_directory / "artifacts" / "amplifier_report.html").resolve(),
        )
        # 历史非主功放记录未触发归档生成或仪器；已确认无 resume.sqlite3 的旧运行
        # 不打开数据库、不发起任务查询、不取锁，也不创建 resume.sqlite3。
        self.assertEqual(archive_calls, [])
        self.assertEqual(instrument_calls, [])
        self.assertEqual(discovery.load_calls, [])
        self.assertEqual(discovery.summary_calls, [])

        # 前后逐字段、条目与字节 SHA-256 完全相等。
        after_v1 = self.runs.load_manifest(V1_RUN_ID)
        after_v2 = self.runs.load_manifest(V2_RUN_ID)
        _assert_manifest_fields_equal(self, loaded_before_v1, after_v1)
        _assert_manifest_fields_equal(self, loaded_before_v2, after_v2)
        self.assertEqual(_sha256(v1_layout.manifest_path.read_bytes()), _sha256(v1_bytes_before))
        self.assertEqual(_sha256(v2_layout.manifest_path.read_bytes()), _sha256(v2_bytes_before))
        self.assertEqual(v1_layout.manifest_path.read_bytes(), v1_bytes_before)
        self.assertEqual(v2_layout.manifest_path.read_bytes(), v2_bytes_before)
        self.assertFalse(v1_layout.resume_store_path.exists(), "不得为旧 v1 运行创建 resume.sqlite3")
        self.assertFalse(v2_layout.resume_store_path.exists(), "不得为旧 v2 运行创建 resume.sqlite3")

        list_after = [
            (r.result_id, r.filename, r.file_type, r.modified_at, r.source, r.run_id, r.source_result)
            for r in self.query.list_results()
        ]
        self.assertEqual(list_after, list_before)
        load_after = {
            r.result_id: self.query.load(r.result_id).result.to_dict()
            for r in self.query.list_results()
        }
        self.assertEqual(load_after, load_before)

        # 重试/重新生成入口对历史 not_applicable 不改判。
        manifest_before_na = self.runs.load_manifest(V2_RUN_ID)
        for artifact in manifest_before_na.artifacts:
            if artifact.status is ArtifactStatus.NOT_APPLICABLE:
                with self.assertRaises(ValueError):
                    manifest_before_na.retry_artifact(
                        artifact.kind, source_result=artifact.source_result
                    )


class NewTaskNotApplicableInheritanceForbiddenTests(_TreeFixture):
    """新阶段任务不继承历史 ``not_applicable``；无任务行旧历史保持原 ``NOT_APPLICABLE`` 不改。"""

    def test_new_task_na_record_is_unavailable_while_legacy_na_stays_unchanged(self):
        from types import SimpleNamespace

        from domain.resume.models import ResumeLifecycleState, TaskDeliveryStatus
        from application.ports.resume_store import ResumeStoreError

        run_id = V2_RUN_ID
        layout, _ = self.runs.create_run({"run_id": run_id}, run_id=run_id)
        rel = CABLE_LOSS_INPUT_PATH
        doc = dict(_cable_loss_doc(run_id), measurement_id="cable_loss_" + "d" * 32)
        target = layout.run_directory / Path(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        target.write_bytes(data)
        ref = {
            "path": rel,
            "sha256": _sha256(data),
            "size_bytes": len(data),
            "created_at": CREATED_AT_TEXT,
            "stage": STAGE_CABLE_LOSS,
        }
        manifest = default_manifest(run_id, created_at=CREATED_AT_TEXT).to_dict()
        manifest["status"] = "completed"
        manifest["stages"][STAGE_CABLE_LOSS].update(
            {
                "status": "completed",
                "result": rel,
                "started_at": CREATED_AT_TEXT,
                "ended_at": CREATED_AT_TEXT,
            }
        )
        for other in (STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER):
            manifest["stages"][other]["status"] = "skipped"
        manifest["inputs"] = [ref]
        manifest["artifacts"] = [
            ArtifactRecord(
                kind=ArtifactKind.REPORT,
                status=ArtifactStatus.NOT_APPLICABLE,
                source_result=rel,
                created_at=CREATED_AT_TEXT,
            ).to_dict()
        ]
        layout.manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # 用一个占位库文件让 _resume_store_file_exists 为真；服务绝不打开它，归属完全走只读端口替身。
        layout.resume_store_path.write_bytes(b"stub-resume-store-file-not-opened")
        db_bytes = layout.resume_store_path.read_bytes()
        manifest_bytes = layout.manifest_path.read_bytes()
        na_before = self.runs.load_manifest(run_id).find_artifact(
            ArtifactKind.REPORT, source_result=rel
        ).to_dict()

        sid = f"{run_id}:cable_loss"
        summary = SimpleNamespace(
            stage_task_id=sid,
            identity=SimpleNamespace(
                run_id=run_id, stage=STAGE_CABLE_LOSS, measurement_type="cable_loss"
            ),
            delivery_status=TaskDeliveryStatus.PENDING_DELIVERY,
            resume_state=ResumeLifecycleState.MEASUREMENT_COMPLETE,
        )

        class _TaskDiscovery:
            def __init__(self):
                self.calls = []

            def load_task(self, stage_task_id):
                self.calls.append(stage_task_id)
                return SimpleNamespace(summary=summary)

        discovery = _TaskDiscovery()
        service = self._service(discovery=discovery)
        rid = f"run::{run_id}::{rel}"
        self.assertIn(rid, {r.result_id for r in self.query.list_results()})

        with patch.object(
            RunRepository, "verify_artifact", side_effect=AssertionError("不得对 not_applicable 调 verify")
        ):
            loc = service.report_for_result(rid)

        self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
        self.assertIsNone(loc.location)
        self.assertIn("新阶段任务", loc.reason)
        self.assertIn("不继承", loc.reason)
        self.assertEqual(discovery.calls, [sid])
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes)
        self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes)
        na_after = self.runs.load_manifest(run_id).find_artifact(
            ArtifactKind.REPORT, source_result=rel
        )
        self.assertIs(na_after.status, ArtifactStatus.NOT_APPLICABLE)
        self.assertEqual(na_after.to_dict(), na_before)

        # 对照：同一 manifest 中若归属端口确认该 stage 无任务行（旧历史），仍返回原
        # NOT_APPLICABLE，且 manifest not_applicable 记录字段逐字段不变。
        class _LegacyDiscovery:
            def load_task(self, stage_task_id):
                raise ResumeStoreError(
                    "阶段任务不存在", stage_task_id=stage_task_id, reason_code="stage_task_not_found"
                )

        legacy_service = self._service(discovery=_LegacyDiscovery())
        legacy_loc = legacy_service.report_for_result(rid)
        self.assertIs(legacy_loc.state, ResultReportState.NOT_APPLICABLE, legacy_loc.reason)
        self.assertIsNone(legacy_loc.location)
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes)
        self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes)


class OldPartialResultsReadOnlyCompatibilityTests(_TreeFixture):
    """旧部分结果只读可见，但不进入正式仓储/校准输入/阶段引用/报告来源。"""

    def setUp(self):
        super().setUp()
        payloads = {
            STAGE_CABLE_LOSS: (
                "cable_loss",
                {"cable_losses": {"5.2": {"cable2": 2.0}}},
            ),
            STAGE_DRIVER_MAPPING: (
                "driver_power_mapping",
                {"raw_points": [], "target_mapping": []},
            ),
            STAGE_AMPLIFIER: (
                "amplifier",
                {
                    "results": {
                        "5.2": {
                            "compression_type": "1dB",
                            "compression_point": {},
                            "small_signal_gain_db": 20.0,
                            "compression_achieved": False,
                            "sweep_data": {
                                "sg_power": [-20.0],
                                "input_power_dut": [-10.0],
                                "output_power_dut": [10.0],
                                "gain": [20.0],
                            },
                        }
                    }
                },
            ),
        }
        self.layouts = {}
        self.recorders = {}
        self.partials: dict[str, Path] = {}
        for stage, (mtype, extra) in payloads.items():
            run_id = PARTIAL_RUN_IDS[stage]
            layout, _ = self.runs.create_run({"run_id": run_id}, run_id=run_id)
            recorder = RunStageRecorder(self.runs, run_id, stage_results=self.stage_repo)
            recorder.start(stage, now=CREATED_AT)
            doc = {
                "run_id": run_id,
                "measurement_type": mtype,
                "status": "cancelled",
                "termination": {"intent": "stop", "reason": "用户停止"},
                "created_at": CREATED_AT_TEXT,
                "measurement_id": f"20261026T010203Z_{stage[:4]}part",
                **extra,
            }
            ref = recorder.save_partial(stage, doc, now=CREATED_AT)
            self.partials[stage] = layout.run_directory / Path(*ref.path.split("/"))
            recorder.cancel(stage, reason="用户停止", now=CREATED_AT)
            self.layouts[stage] = layout
            self.recorders[stage] = recorder

    def test_partial_results_visible_in_history_only_and_never_in_formal_inputs(self):
        manifests_before = {
            stage: self.runs.load_manifest(run_id)
            for stage, run_id in PARTIAL_RUN_IDS.items()
        }
        partial_bytes_before = {k: p.read_bytes() for k, p in self.partials.items()}

        # 1) 旧运行历史仓储（FileRunHistoryRepository）只读可见且内容/字节可读取。
        for stage, run_id in PARTIAL_RUN_IDS.items():
            entries = self.history.list_results(run_id)
            entry_paths = {e.result_id for e in entries}
            rel = self.partials[stage].relative_to(self.layouts[stage].run_directory).as_posix()
            self.assertIn(rel, entry_paths)
            self.assertEqual(self.history.load(run_id, rel)["status"], "cancelled")
            self.assertEqual(self.history.read_bytes(run_id, rel), partial_bytes_before[stage])

        # 2) 正式阶段结果仓储不列举、不加载旧部分文件（运行目录或阶段目录同名文件均拒）。
        for stage in MeasurementStage:
            self.assertEqual(self.stage_repo.list_results(stage), ())
            partial_path = self.partials[stage.value]
            with self.assertRaises(ValueError):
                self.stage_repo.load(stage, partial_path)
            target_dir = {
                MeasurementStage.CABLE_LOSS: self.paths.cable_loss_results_dir,
                MeasurementStage.DRIVER_MAPPING: self.paths.driver_mapping_results_dir,
                MeasurementStage.AMPLIFIER: self.paths.amplifier_results_dir,
            }[stage]
            target_dir.mkdir(parents=True, exist_ok=True)
            copied = target_dir / partial_path.name
            copied.write_bytes(partial_path.read_bytes())
            self.assertEqual(self.stage_repo.list_results(stage), ())
            with self.assertRaises(ValueError):
                self.stage_repo.load(stage, copied)

        # 3) presentation 显式选择入口 load_selected_result 与 load_selected_stage_result 拒绝。
        logs: list[str] = []
        for stage in MeasurementStage:
            self.assertIsNone(
                load_selected_result(
                    str(self.partials[stage.value]),
                    results=self.query,
                    stage=stage,
                    label=f"旧部分{stage.value}",
                    log=logs.append,
                )
            )
            with self.assertRaises(ValueError):
                load_selected_stage_result(
                    self.stage_repo, stage, self.partials[stage.value], label="旧部分"
                )
        self.assertTrue(any("失败" in line for line in logs))

        # 4) RunStageRecorder.verified_result_path / adopt_external_stage_result 拒绝部分结果。
        for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER):
            recorder = self.recorders[stage]
            with self.assertRaises(StageInputUnavailable):
                recorder.verified_result_path(stage)
            mid = f"20261026T010203Z_{stage[:4]}part"
            formal_named = (
                self.partials[stage].parent / f"{mid}.json"
            )
            formal_named.write_bytes(partial_bytes_before[stage])
            fake_ref = StageResultReference(
                stage=stage,
                measurement_id=mid,
                path=formal_named,
                sha256=_sha256(partial_bytes_before[stage]),
                size_bytes=len(partial_bytes_before[stage]),
            )
            with self.assertRaises(ValueError):
                recorder.adopt_external_stage_result(
                    stage, fake_ref, note="旧部分结果不得采用", now=CREATED_AT
                )
            # 即便把旧运行 cancelled 正文复制进运行目录根部，也不改变阶段非 completed 事实。
            with self.assertRaises(StageInputUnavailable):
                recorder.verified_result_path(stage)

        # 5) 部分结果不成为校准候选/启动输入：校准选择只收正式键，非校准键与阶段任务键拒绝。
        selection = CalibrationSelection()
        sample_run_id = PARTIAL_RUN_IDS[STAGE_CABLE_LOSS]
        for bad_key in (
            UNFINISHED_LOAD_KEY,
            f"{sample_run_id}:cable_loss",
            f"{sample_run_id}:driver_mapping",
            str(self.partials[STAGE_CABLE_LOSS]),
        ):
            with self.assertRaises(ValueError):
                selection.record(
                    bad_key,
                    path=str(self.partials[STAGE_CABLE_LOSS]),
                    filename=self.partials[STAGE_CABLE_LOSS].name,
                    created_at=CREATED_AT_TEXT,
                    sha256=_sha256(partial_bytes_before[STAGE_CABLE_LOSS]),
                    size_bytes=len(partial_bytes_before[STAGE_CABLE_LOSS]),
                )
        targets = selection.load_targets(requires_driver_mapping=True)
        self.assertEqual([t.key for t in targets], ["cable_loss", "driver_mapping"])
        self.assertTrue(all(not hasattr(t, "category") for t in targets))
        snapshot = selection.launch_inputs(requires_driver_mapping=True)
        self.assertIsNone(snapshot.cable_loss_path)
        self.assertIsNone(snapshot.driver_mapping_path)

        # 6) 部分结果不作为正式报告来源打开/定位到可打开报告或伪造 MISSING。
        service = self._service()
        listed = {r.result_id: r for r in self.query.list_results()}
        for stage in (STAGE_CABLE_LOSS, STAGE_AMPLIFIER):
            rel = self.partials[stage].relative_to(self.layouts[stage].run_directory).as_posix()
            rid = f"run::{PARTIAL_RUN_IDS[stage]}::{rel}"
            if rid in listed:
                loc = service.report_for_result(rid)
                self.assertIsNone(loc.location)
                self.assertNotEqual(loc.state, ResultReportState.AVAILABLE)

        # 所有历史文件、部分结果字节与 manifest 保持不变，无 resume.sqlite3。
        for stage, data in partial_bytes_before.items():
            self.assertEqual(self.partials[stage].read_bytes(), data)
        for stage, run_id in PARTIAL_RUN_IDS.items():
            _assert_manifest_fields_equal(
                self, manifests_before[stage], self.runs.load_manifest(run_id)
            )
            self.assertFalse(self.layouts[stage].resume_store_path.exists())

    def test_old_non_resumable_runs_are_not_migrated_or_written_by_report_lookup(self):
        run_id = "20261025T010203Z_nores001"
        layout, _ = self.runs.create_run({"run_id": run_id}, run_id=run_id)
        recorder = RunStageRecorder(self.runs, run_id)
        recorder.save_partial(
            STAGE_CABLE_LOSS,
            {
                "run_id": run_id,
                "measurement_type": "cable_loss",
                "status": "cancelled",
                "termination": {"intent": "stop", "reason": "stop"},
                "cable_losses": {"5.2": {"cable1": 1.0}},
            },
            now=CREATED_AT,
        )
        recorder.cancel(STAGE_CABLE_LOSS, reason="stop", now=CREATED_AT)
        fp_before = _file_tree_hashes(self.base)

        class _NoDbDiscovery:
            def load_task(self, sid):
                from application.ports.resume_store import ResumeStoreError

                raise ResumeStoreError(
                    "续测 SQLite 库不存在", stage_task_id=sid, reason_code="store_not_found"
                )

        service = self._service(discovery=_NoDbDiscovery())
        service.report_for_result(
            f"run::{run_id}::results/cable_loss_partial.json"
        )
        self.assertEqual(_file_tree_hashes(self.base), fp_before)
        self.assertFalse(layout.resume_store_path.exists())


class WholeRunDeletionIndependenceTests(_TreeFixture):
    """历史整运行删除与阶段删除入口独立授权、互不调用或借用。"""

    def test_delete_runs_never_calls_stage_delete_and_rejects_stage_task_targets(self):
        # 一个终态旧历史运行，一个进行中运行，一个未登记到历史摘要的 run_id 目标。
        terminal_layout, _ = self.runs.create_run(
            {"run_id": V1_RUN_ID}, run_id=V1_RUN_ID, now=CREATED_AT
        )
        running_layout, _ = self.runs.create_run(
            {"run_id": V2_RUN_ID}, run_id=V2_RUN_ID, now=CREATED_AT
        )
        RunStageRecorder(self.runs, V2_RUN_ID).start(STAGE_CABLE_LOSS, now=CREATED_AT)
        m = self.runs.load_manifest(V2_RUN_ID)
        self.assertIs(m.status, RunStatus.RUNNING)

        delete_port = FileRunDeletion(runs=self.runs)
        calls: list[str] = []
        original_delete_run = delete_port.delete_run

        def _spy_delete_run(run_id):
            calls.append(run_id)
            return original_delete_run(run_id)

        # 伪造一个同时具备阶段管理写接口的对象挂在 deletion / discovery 属性附近：
        # RunHistoryService 绝不通过它触发 delete_task / rename_task / restart_task。
        stage_management_spy = unittest.mock.Mock(spec=ResumeManagementPort)
        service = RunHistoryService(
            statuses=self.history,
            deletions=delete_port,
            locations=self.history,
            results=self.query,
        )
        service._stage_management = stage_management_spy  # 非公开依赖，不被使用
        service._report_discovery = stage_management_spy

        run_ids = [
            V1_RUN_ID,
            V2_RUN_ID,
            f"{V1_RUN_ID}:cable_loss",
            "not-registered-run",
        ]
        with patch.object(delete_port, "delete_run", side_effect=_spy_delete_run):
            outcome = service.delete_runs(run_ids)

        # 终态历史运行被删除，运行中运行被拒，stage_task_id 形态目标与未知目标被拒。
        self.assertEqual(outcome.deleted_run_ids, (V1_RUN_ID,))
        self.assertEqual(calls, [V1_RUN_ID])
        failure_map = {f.run_id: f.reason for f in outcome.failures}
        self.assertIn(V2_RUN_ID, failure_map)
        self.assertIn("正在进行", failure_map[V2_RUN_ID])
        self.assertIn(f"{V1_RUN_ID}:cable_loss", failure_map)
        self.assertIn("not-registered-run", failure_map)
        self.assertFalse(terminal_layout.run_directory.exists())
        self.assertTrue(running_layout.run_directory.exists())
        stage_management_spy.delete_task.assert_not_called()
        stage_management_spy.rename_task.assert_not_called()
        stage_management_spy.restart_task.assert_not_called()

    def test_public_signatures_and_delete_port_names_are_unchanged(self):
        self.assertEqual(
            list(inspect.signature(RunHistoryService.__init__).parameters),
            ["self", "statuses", "archival", "locations", "deletions", "results", "session_ownership"],
        )
        self.assertEqual(
            list(inspect.signature(RunHistoryService.delete_runs).parameters),
            ["self", "run_ids"],
        )
        self.assertFalse(hasattr(ResumeManagementPort, "delete_run"))
        self.assertFalse(hasattr(RunHistoryService, "delete_task"))


class LegacyDriverArchiveReadOnlyStateTests(unittest.TestCase):
    """旧驱放映射档缺失轮次状态时只读兼容，不推断、不回填、不改写文件。"""

    def test_old_driver_mapping_archive_without_round_state_stays_read_only(self):
        from application.dto.resume import (
            CreateResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
        )
        from domain.resume.models import (
            POINT_KIND_DRIVER_RAW,
            CommittedPoint,
            CompletionMarkers,
            LogicalPointIdentity,
            PlannedMeasurementGrid,
            ScanRound,
            ScanRoundStatus,
            StageTaskIdentity,
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "resume.sqlite3"
            store = SqliteResumeStore(db_path, create_schema=True)
            run_id = "20261225T020304Z_legacy01"
            identity = StageTaskIdentity.create(run_id, STAGE_DRIVER_MAPPING)
            sid = identity.stage_task_id
            grid = PlannedMeasurementGrid(
                stage_task_id=sid,
                stage=STAGE_DRIVER_MAPPING,
                frequencies=(1.0,),
                target_inputs_dbm=(-20.0,),
            )
            store.create_task(
                CreateResumeTaskRequest(
                    identity=identity,
                    grid=grid,
                    created_at=CREATED_AT_TEXT,
                    frozen_documents=(
                        FrozenDocument(
                            stage_task_id=sid,
                            kind=FrozenDocumentKind.CONFIG,
                            schema_version="1.0",
                            body=b'{"stage": "driver_mapping"}',
                        ),
                    ),
                )
            )
            store.commit_point(
                sid,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="driver_power_mapping",
                        scan_round=1,
                        frequency_ghz=1.0,
                        kind=POINT_KIND_DRIVER_RAW,
                        source_power_dbm=-21.0,
                    ),
                    values={
                        "source_power_dbm": -21.0,
                        "driver_output_power_dbm": -20.0,
                        "gain_db": 1.0,
                        "analyzer_raw_dbm": -30.0,
                    },
                    valid=True,
                    complete=True,
                ),
                markers=CompletionMarkers(stage_task_id=sid, scan_round=1),
                scan_round=ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.IN_PROGRESS,
                    started_at=CREATED_AT_TEXT,
                    ended_at=None,
                ),
            )
            with store._transaction() as connection:
                connection.execute(
                    "DELETE FROM scan_rounds WHERE stage_task_id = ?", (sid,)
                )
            before = db_path.read_bytes()

            readonly = SqliteResumeStore(
                db_path, read_only=True, create_schema=False
            )
            self.assertEqual(len(readonly.list_tasks()), 1)
            detail = readonly.load_task(sid)
            self.assertEqual(detail.rounds, ())
            self.assertEqual(len(detail.points), 1)
            self.assertEqual(detail.points[0].point.scan_round, 1)
            self.assertEqual(readonly.read_progress(sid).scan_round, 1)
            self.assertEqual(db_path.read_bytes(), before)
            self.assertEqual(readonly.load_task(sid).rounds, ())
            self.assertEqual(db_path.read_bytes(), before)


class LegacyAmplifierArchiveReadOnlyStateTests(unittest.TestCase):
    """旧主功放档缺失轮次/功率状态时只读兼容：不推断闭合、不回填、不改写文件。"""

    def test_old_amplifier_archive_without_round_state_stays_read_only(self):
        from application.dto.resume import (
            CreateResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
        )
        from domain.resume.models import (
            CommittedPoint,
            CompletionMarkers,
            LogicalPointIdentity,
            PlannedMeasurementGrid,
            ScanRound,
            ScanRoundStatus,
            StageTaskIdentity,
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "resume.sqlite3"
            store = SqliteResumeStore(db_path, create_schema=True)
            run_id = "20261225T020304Z_legacyamp"
            identity = StageTaskIdentity.create(run_id, STAGE_AMPLIFIER)
            sid = identity.stage_task_id
            grid = PlannedMeasurementGrid(
                stage_task_id=sid,
                stage=STAGE_AMPLIFIER,
                frequencies=(1.0,),
                power_points_dbm=(-20.0, -15.0),
            )
            store.create_task(
                CreateResumeTaskRequest(
                    identity=identity,
                    grid=grid,
                    created_at=CREATED_AT_TEXT,
                    frozen_documents=(
                        FrozenDocument(
                            stage_task_id=sid,
                            kind=FrozenDocumentKind.CONFIG,
                            schema_version="1.0",
                            body=b'{"stage": "amplifier"}',
                        ),
                    ),
                )
            )
            for power in (-20.0, -15.0):
                store.commit_point(
                    sid,
                    CommittedPoint(
                        point=LogicalPointIdentity(
                            stage_task_id=sid,
                            measurement_type="amplifier",
                            scan_round=1,
                            frequency_ghz=1.0,
                            power_dbm=power,
                        ),
                        values={
                            "target_input_power_dbm": power,
                            "input_power_dut_dbm": power,
                            "output_power_dut_dbm": power + 20.0,
                            "gain_db": 20.0,
                        },
                        valid=True,
                        complete=True,
                    ),
                    markers=CompletionMarkers(stage_task_id=sid, scan_round=1),
                    scan_round=ScanRound(
                        stage_task_id=sid,
                        scan_round=1,
                        status=ScanRoundStatus.IN_PROGRESS,
                        started_at=CREATED_AT_TEXT,
                        ended_at=None,
                    ),
                )
            with store._transaction() as connection:
                connection.execute(
                    "DELETE FROM scan_rounds WHERE stage_task_id = ?", (sid,)
                )
            before = db_path.read_bytes()

            readonly = SqliteResumeStore(
                db_path, read_only=True, create_schema=False
            )
            self.assertEqual(len(readonly.list_tasks()), 1)
            detail = readonly.load_task(sid)
            self.assertEqual(detail.rounds, (), "缺失轮次状态不得被推断或回填")
            self.assertEqual(len(detail.points), 2, "旧功率点事实保留只读")
            self.assertEqual(detail.points[0].point.scan_round, 1)
            progress = readonly.read_progress(sid)
            self.assertNotIn(
                1.0,
                progress.valid_frequencies,
                "缺失轮次状态的旧功率点不得被推断为已闭合",
            )
            self.assertEqual(db_path.read_bytes(), before)
            self.assertEqual(readonly.load_task(sid).rounds, ())
            self.assertEqual(db_path.read_bytes(), before)


class LegacyProtectionStateMissingFailClosedTests(unittest.TestCase):
    """旧档保护状态缺失（无保护行但有 PROTECTION_ABORTED 轮证据）：只读、阻断、不回填。"""

    def test_old_archive_missing_protection_row_with_round_evidence_stays_read_only_and_unknown(self):
        from application.dto.resume import (
            CreateResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
        )
        from domain.resume.models import (
            PROTECTION_STATE_UNKNOWN,
            CommittedPoint,
            CompletionMarkers,
            LogicalPointIdentity,
            PlannedMeasurementGrid,
            ScanRound,
            ScanRoundStatus,
            StageTaskIdentity,
            resolve_protection_state,
        )
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "resume.sqlite3"
            store = SqliteResumeStore(db_path, create_schema=True)
            run_id = "20261225T030405Z_legacyprot"
            identity = StageTaskIdentity.create(run_id, STAGE_AMPLIFIER)
            sid = identity.stage_task_id
            grid = PlannedMeasurementGrid(
                stage_task_id=sid,
                stage=STAGE_AMPLIFIER,
                frequencies=(1.0,),
                power_points_dbm=(-20.0, -15.0, -10.0, -5.0),
            )
            store.create_task(
                CreateResumeTaskRequest(
                    identity=identity,
                    grid=grid,
                    created_at=CREATED_AT_TEXT,
                    frozen_documents=(
                        FrozenDocument(
                            stage_task_id=sid,
                            kind=FrozenDocumentKind.CONFIG,
                            schema_version="1.0",
                            body=b'{"stage": "amplifier"}',
                        ),
                    ),
                )
            )
            # 旧档/半提交形态：删除新建任务显式写入的保护基线行，使保护事实真实缺失。
            with store._transaction() as connection:
                connection.execute(
                    "DELETE FROM protection_states WHERE stage_task_id = ?", (sid,)
                )
            store.commit_point(
                sid,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="amplifier",
                        scan_round=1,
                        frequency_ghz=1.0,
                        power_dbm=-20.0,
                    ),
                    values={
                        "target_input_power_dbm": -20.0,
                        "input_power_dut_dbm": -20.0,
                        "output_power_dut_dbm": 0.0,
                        "gain_db": 20.0,
                    },
                    valid=True,
                    complete=True,
                ),
                markers=CompletionMarkers(stage_task_id=sid, scan_round=1),
                scan_round=ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.IN_PROGRESS,
                    started_at=CREATED_AT_TEXT,
                    ended_at=None,
                ),
            )
            # 保护触发轮作为“保护确曾触发”的独立证据；保护行缺失（旧档/半提交形态）。
            store.save_scan_round(
                sid,
                ScanRound(
                    stage_task_id=sid,
                    scan_round=2,
                    status=ScanRoundStatus.PROTECTION_ABORTED,
                    started_at=CREATED_AT_TEXT,
                    ended_at=CREATED_AT_TEXT,
                    protection_triggered=True,
                ),
            )
            before = db_path.read_bytes()

            readonly = SqliteResumeStore(db_path, read_only=True, create_schema=False)
            detail = readonly.load_task(sid)
            self.assertIsNone(detail.summary.protection, "旧档保护行缺失不得被回填或推断")
            self.assertTrue(
                any(r.status is ScanRoundStatus.PROTECTION_ABORTED for r in detail.rounds)
            )
            resolution = resolve_protection_state(
                None,
                stage=STAGE_AMPLIFIER,
                resume_state=detail.summary.resume_state,
                rounds=detail.rounds,
                attempts=detail.attempts,
                last_interruption=detail.summary.last_interruption,
            )
            self.assertEqual(resolution.status, PROTECTION_STATE_UNKNOWN)
            self.assertTrue(resolution.blocks_resume, "保护状态无法确认时必须阻断续测")
            self.assertIn("protection_record_missing", resolution.reasons)
            # 只读读取前后字节不变：不推断、不回填、不改写旧档。
            self.assertEqual(db_path.read_bytes(), before)
            self.assertEqual(readonly.load_task(sid).rounds, detail.rounds)
            self.assertEqual(db_path.read_bytes(), before)


class ResultReportStateCompatibilityTests(unittest.TestCase):
    def test_result_report_state_adds_pending_backward_compatibly(self):
        for value in ("available", "not_applicable", "missing", "unavailable"):
            state = ResultReportState(value)
            self.assertEqual(state.value, value)
        self.assertEqual(ResultReportState.PENDING.value, "pending")
        self.assertEqual(
            {item.value for item in ResultReportState},
            {"available", "not_applicable", "pending", "missing", "unavailable"},
        )
        # 旧四状态构造与校验不变；PENDING 携带 location 被拒、带原因可用。
        available = ResultReportLocation("r1", ResultReportState.AVAILABLE, location="/tmp/a.html")
        self.assertEqual(available.location, "/tmp/a.html")
        with self.assertRaises(ValueError):
            ResultReportLocation("r1", ResultReportState.PENDING, location="/tmp/a.html")
        pending = ResultReportLocation("r1", ResultReportState.PENDING, reason="报告待生成")
        self.assertIsNone(pending.location)


class CompatibilityLayerZeroingTests(unittest.TestCase):
    """兼容层清零判据：无临时 compat/shim/re_export/_old 模块或别名，无未登记临时转发。"""

    def test_no_temporary_compat_modules_or_aliases_in_scoped_source(self):
        module_pattern = re.compile(r"(?:^|_)(?:compat|shim|re_export|old)(?:_|$)", re.IGNORECASE)
        for root_name in ("application", "domain", "infrastructure", "presentation", "app"):
            for path in sorted((ROOT / root_name).rglob("*.py")):
                self.assertIsNone(
                    module_pattern.search(path.stem),
                    f"发现疑似临时兼容层模块: {path.relative_to(ROOT)}",
                )

        forbidden_aliases = re.compile(
            r"^(?:compat_|shim_|re_export_|_old_|legacy_compat_|_legacy_shim_)", re.IGNORECASE
        )
        for rel in S43_IN_SCOPE_SOURCE_FILES:
            source = (ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(source)
            # 所有导入真实存在且指向正式模块，无未注册的转发模块导入。
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertIsNotNone(node.module)
                    assert node.module is not None
                    mod_parts = node.module.lower().split(".")
                    for part in mod_parts:
                        self.assertNotIn(part, ("compat", "shim", "re_export", "_old"))
                    if rel == "application/run_history_service.py":
                        self.assertNotIn(
                            "resume_management",
                            node.module or "",
                            "run_history_service 不得导入 resume_management 写端口模块",
                        )
                        self.assertNotIn(
                            "sqlite3", node.module or "", "不得导入 sqlite3"
                        )
                    if node.module == "application.run_history_service":
                        # 报告状态枚举只从正式 DTO 模块读取，无重导出别名模块。
                        self.assertTrue(
                            all(alias.name != "ResultReportState" or not alias.asname or alias.asname == "ResultReportState" for alias in node.names)
                        )
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    self.assertIsNone(forbidden_aliases.match(node.name), f"{rel}: {node.name}")
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            self.assertIsNone(
                                forbidden_aliases.match(target.id), f"{rel}: {target.id}"
                            )
            # run_stages.save_partial 仅为旧非续测历史兼容写入，生产代码不得由 S4.3 模块调用它伪造新部分结果。
            self.assertNotIn("_record_not_applicable", source)


if __name__ == "__main__":
    unittest.main()
