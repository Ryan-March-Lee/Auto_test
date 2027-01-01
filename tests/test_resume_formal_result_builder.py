"""S4.1 共享正式结果 builder 独立冻结金样与 canonical/摘要契约测试。

本文件中的金样常量（``GOLDEN_CASES`` 的 ``source_rounds``、``source_rounds_digest``、
``points_digest``、``measurement_id``、``planned_sha256``、``size_bytes``、``body_text``）
为预冻结字面常量，测试运行时不重算金样，直接逐字节/逐字符比对共享 builder 输出。
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
import unittest
from pathlib import Path

from application.dto.measurement_results import (
    MEASUREMENT_ID_PATTERN,
    measurement_result_from_document,
)
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.resume.formal_result_builder import (
    ENTRY_FIELDS,
    POINTS_DIGEST_FIELDS,
    FormalResultBuildError,
    build_formal_result,
    canonical_json_bytes,
    normalize_canonical_value,
)
from domain.resume.models import (
    CommittedPoint,
    CompletionMarkers,
    DeliveryFacts,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from infrastructure.persistence.stage_result_repository import FileStageResultRepository


RUN_ID = "20261227T010203Z_g01"
CREATED_AT = "2026-12-27T01:02:03Z"
ROUND_ENDED_AT = "2026-12-27T01:05:00Z"


# --- 预冻结金样字面常量（先冻结后测试，不在运行时由 builder 生成） -------------------

GOLDEN_CASES = {
    "cable_loss": {
        "source_rounds": {"path1": {"1.0": 2, "2.0": 2}, "path2": {"1.0": 2, "2.0": 2}},
        "source_rounds_digest": "6b02528feb8876d61d2ee3fa8f9d2b16e284da88d969e0045e16ab63689d9f33",
        "points_digest": "f82fa0fcf8f148d1c9cd7a0c604f3876f4fed2af5e54868a1cfb62bf3df44d30",
        "measurement_id": "cable_loss_2850b680b5130e76e91a01a7b5e77301",
        "planned_sha256": "12ae706f9a04a0e01bc62d0a74c4e1ffb97a17093c671b93480b716594ce8996",
        "size_bytes": 428,
        "body_text": (
            '{"cable_losses":{"1.0":{"cable1":0.625,"cable2":0.625,"cable3":0.625,"cable4":0.625,"total_path1'
            '":1.25,"total_path2":2.5},"2.0":{"cable1":1.0,"cable2":1.0,"cable3":0.75,"cable4":0.75,"total_pa'
            'th1":2.0,"total_path2":3.5}},"created_at":"2026-12-27T01:02:03Z","measurement_id":"cable_loss_28'
            '50b680b5130e76e91a01a7b5e77301","measurement_type":"cable_loss","run_id":"20261227T010203Z_g01",'
            '"schema_version":"1.0","status":"completed"}'
        ),
    },
    "driver_mapping": {
        "source_rounds": {"1.0": 1, "2.0": 2},
        "source_rounds_digest": "f52f44edce180ad6fa4661d31dca1d47bd89dede28fead3ede4db31997bee536",
        "points_digest": "bd3212b5869c03bb0465986d842c2568dc2d39436b7821084517ee67044eab11",
        "measurement_id": "driver_mapping_54ff358e47e668ac5fe4cebdb7395d9d",
        "planned_sha256": "2273c1b1bf66e146d027c49b9cd8f6225d0e42d6ce933cf0d369fbcace102bee",
        "size_bytes": 1222,
        "body_text": (
            '{"created_at":"2026-12-27T01:02:03Z","measurement_id":"driver_mapping_54ff358e47e668ac5fe4cebdb7'
            '395d9d","measurement_type":"driver_power_mapping","raw_points":{"1.0":[{"driver_output_power_dbm'
            '":-10.0,"gain_db":20.0,"source_power_dbm":-30.0},{"driver_output_power_dbm":-5.0,"gain_db":20.0,'
            '"source_power_dbm":-25.0},{"driver_output_power_dbm":0,"gain_db":20.0,"source_power_dbm":-20.0},'
            '{"driver_output_power_dbm":5.0,"gain_db":20.0,"source_power_dbm":-15.0}],"2.0":[{"driver_output_'
            'power_dbm":-10.0,"gain_db":19.0,"source_power_dbm":-29.0},{"driver_output_power_dbm":-5.0,"gain_'
            'db":19.0,"source_power_dbm":-24.0},{"driver_output_power_dbm":0,"gain_db":19.0,"source_power_dbm'
            '":-19.0},{"driver_output_power_dbm":5.0,"gain_db":19.0,"source_power_dbm":-14.0}]},"run_id":"202'
            '61227T010203Z_g01","schema_version":"2.0","status":"completed","target_mapping":{"1.0":[{"driver'
            '_output_power_dbm":-10.0,"source_power_dbm":-30.0,"target_input_power_dbm":-10.0},{"driver_outpu'
            't_power_dbm":-5.0,"source_power_dbm":-25.0,"target_input_power_dbm":-5.0}],"2.0":[{"driver_outpu'
            't_power_dbm":-10.0,"source_power_dbm":-29.0,"target_input_power_dbm":-10.0},{"driver_output_powe'
            'r_dbm":-5.0,"source_power_dbm":-24.0,"target_input_power_dbm":-5.0}]}}'
        ),
    },
    "amplifier": {
        "source_rounds": {"1.0": 2, "2.0": 1},
        "source_rounds_digest": "2327dea24e00c6e1f46c675649b7c272a387f67d419428eb50403828316d42da",
        "points_digest": "77547b2348c4c60f5f4f18deb8820f3c785fac3eb19bf1298cff4eb87ed0642f",
        "measurement_id": "amplifier_e2340d764ad03079318a588b37b212e4",
        "planned_sha256": "7e8d232809f8b178d359e695959af6d7ff9ebeeafcec84475c6d0829d0aaf341",
        "size_bytes": 1483,
        "body_text": (
            '{"created_at":"2026-12-27T01:02:03Z","measurement_id":"amplifier_e2340d764ad03079318a588b37b212e'
            '4","measurement_type":"amplifier","results":{"1.0":{"compression_achieved":false,"compression_po'
            'int":{"compression_db":0.46666666666666856,"efficiency_percent":30.0,"gain_db":20.2,"input_power'
            '_dbm":-5.0,"output_power_dbm":15.2,"signal_generator_power_dbm":-5.0},"compression_type":"1dB","'
            'small_signal_gain_db":20.666666666666668,"sweep_data":{"currents":[{"I1":0.3,"I2":0.05},{"I1":0.'
            '3,"I2":0.05},{"I1":0.3,"I2":0.05}],"dc_power":[1.5,1.5,1.5],"efficiency":[30.0,30.0,30.0],"gain"'
            ':[21.0,20.8,20.2],"input_power_dut":[-15.0,-10.0,-5.0],"output_power_dut":[6.0,10.8,15.2],"sg_po'
            'wer":[-15.0,-10.0,-5.0],"voltages":[{"V1":28.0,"V2":5.0},{"V1":28.0,"V2":5.0},{"V1":28.0,"V2":5.'
            '0}]}},"2.0":{"compression_achieved":false,"compression_point":{"compression_db":0.46666666666666'
            '856,"efficiency_percent":30.0,"gain_db":19.2,"input_power_dbm":-5.0,"output_power_dbm":14.2,"sig'
            'nal_generator_power_dbm":-5.0},"compression_type":"1dB","small_signal_gain_db":19.66666666666666'
            '8,"sweep_data":{"currents":[{"I1":0.3,"I2":0.05},{"I1":0.3,"I2":0.05},{"I1":0.3,"I2":0.05}],"dc_'
            'power":[1.5,1.5,1.5],"efficiency":[30.0,30.0,30.0],"gain":[20.0,19.8,19.2],"input_power_dut":[-1'
            '5.0,-10.0,-5.0],"output_power_dut":[5.0,9.8,14.2],"sg_power":[-15.0,-10.0,-5.0],"voltages":[{"V1'
            '":28.0,"V2":5.0},{"V1":28.0,"V2":5.0},{"V1":28.0,"V2":5.0}]}}},"run_id":"20261227T010203Z_g01","'
            'schema_version":"1.0","status":"completed"}'
        ),
    },
}


# --- 确定性持久化夹具 ---------------------------------------------------------------


def _commit_point(store, sid, point, markers, *, completed_round, ended_at=ROUND_ENDED_AT):
    store.commit_point(
        sid,
        point,
        markers=markers,
        scan_round=ScanRound(
            stage_task_id=sid,
            scan_round=point.point.scan_round,
            status=ScanRoundStatus.COMPLETED if completed_round else ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
            ended_at=ended_at if completed_round else None,
        ),
    )


def _create_task(store, stage, grid, config):
    sid = f"{RUN_ID}:{stage}"
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(RUN_ID, stage),
            grid=grid,
            created_at=CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=sid,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="stage-config/1.0",
                    body=json.dumps({"run_config": config}, sort_keys=True).encode("utf-8"),
                ),
            ),
        )
    )
    return sid


def _finish_pending_publish(store, sid):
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
        raise AssertionError(f"transition rejected: {decision.reason_code}")


def build_golden_store(root: Path, stage: str) -> tuple[SqliteResumeStore, str]:
    """在临时目录构造冻结网格与轮次（线损含旧未完成轮、驱放跨频点跨轮、主功放跨轮）。"""
    db_path = root / f"db-{stage}" / "resume.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SqliteResumeStore(db_path, create_schema=True)
    sid = f"{RUN_ID}:{stage}"

    if stage == "cable_loss":
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage=stage, frequencies=(2.0, 1.0), paths=("path1", "path2")
        )
        _create_task(store, stage, grid, {"driver_enabled": True})

        def cp(rnd, path, freq, loss):
            return CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="cable_loss",
                    scan_round=rnd, frequency_ghz=freq, path=path,
                ),
                values={"loss_db": loss, "raw_dbm": float(-loss), "path1_completed": 0.0},
                valid=True, complete=True,
            )

        _commit_point(
            store, sid, cp(1, "path1", 2.0, 9.9),
            CompletionMarkers(stage_task_id=sid, scan_round=1, completed_path_frequencies=(("path1", 2.0),)),
            completed_round=False,
        )
        rows = [
            cp(2, "path1", 2.0, 2),
            cp(2, "path1", 1.0, 1.25),
            cp(2, "path2", 2.0, 3.5),
            cp(2, "path2", 1.0, 2.5),
        ]
        full_pairs = (("path2", 1.0), ("path1", 2.0), ("path1", 1.0), ("path2", 2.0))
        for idx, item in enumerate(rows):
            pairs = full_pairs if idx == len(rows) - 1 else tuple(
                (p.point.path, p.point.frequency_ghz) for p in rows[: idx + 1]
            )
            _commit_point(
                store, sid, item,
                CompletionMarkers(stage_task_id=sid, scan_round=2, completed_path_frequencies=pairs),
                completed_round=(idx == len(rows) - 1),
            )
        _finish_pending_publish(store, sid)
        return store, sid

    if stage == "driver_mapping":
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage=stage, frequencies=(2.0, 1.0), target_inputs_dbm=(-10.0, -5.0)
        )
        _create_task(store, stage, grid, {})
        specs = (
            (1, 1.0, (-20.0, -30.0, -15.0, -25.0), 20.0, -0.2, (-10.0, -5.0)),
            (2, 2.0, (-29.0, -24.0, -19.0, -14.0), 19.0, -0.5, (-10.0, -5.0)),
        )
        for rnd, freq, raw_sources, gain, delta, targets in specs:
            points = [
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid, measurement_type="driver_power_mapping",
                        scan_round=rnd, frequency_ghz=freq, kind=POINT_KIND_DRIVER_RAW, source_power_dbm=s,
                    ),
                    values={
                        "source_power_dbm": s, "driver_output_power_dbm": s + gain,
                        "gain_db": gain, "analyzer_raw_dbm": s + gain + delta,
                    },
                    valid=True, complete=True,
                )
                for s in raw_sources
            ] + [
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid, measurement_type="driver_power_mapping",
                        scan_round=rnd, frequency_ghz=freq, target_input_dbm=t, kind=POINT_KIND_TARGET,
                    ),
                    values={
                        "target_input_power_dbm": t, "source_power_dbm": t - gain,
                        "driver_output_power_dbm": t, "gain_db": gain,
                    },
                    valid=True, complete=True,
                )
                for t in targets
            ]
            for idx, item in enumerate(points):
                done_targets = tuple(
                    sorted(
                        {
                            (p.point.frequency_ghz, p.point.target_input_dbm)
                            for p in points[: idx + 1]
                            if p.point.kind == POINT_KIND_TARGET
                        }
                    )
                ) if idx < len(points) - 1 else ((freq, targets[0]), (freq, targets[1]))
                done_freqs = (freq,) if idx == len(points) - 1 else ()
                _commit_point(
                    store, sid, item,
                    CompletionMarkers(
                        stage_task_id=sid, scan_round=rnd,
                        completed_frequencies=done_freqs, completed_target_points=done_targets,
                    ),
                    completed_round=(idx == len(points) - 1),
                )
        _finish_pending_publish(store, sid)
        return store, sid

    grid = PlannedMeasurementGrid(
        stage_task_id=sid, stage="amplifier", frequencies=(2.0, 1.0), power_points_dbm=(-15.0, -10.0, -5.0)
    )
    _create_task(store, stage, grid, {"test_plan": {"compression_point": {"type": "1dB"}}})
    for rnd, freq in ((1, 2.0), (2, 1.0)):
        powers = (-10.0, -15.0, -5.0) if rnd == 1 else (-15.0, -10.0, -5.0)
        gains = (
            {-15.0: 20.0, -10.0: 19.8, -5.0: 19.2}
            if rnd == 1
            else {-15.0: 21.0, -10.0: 20.8, -5.0: 20.2}
        )
        points = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="amplifier",
                    scan_round=rnd, frequency_ghz=freq, power_dbm=p, kind=POINT_KIND_TARGET,
                ),
                values={
                    "target_input_power_dbm": p, "input_power_dut_dbm": p,
                    "sg_power_dbm": p, "output_power_dut_dbm": p + gains[p],
                    "gain_db": gains[p], "dc_power_w": 1.5, "efficiency_percent": 30.0,
                    "voltages": {"V2": 5.0, "V1": 28.0}, "currents": {"I1": 0.3, "I2": 0.05},
                    "compression_db": 1.0, "compression_reached": p == -5.0,
                },
                valid=True, complete=True,
            )
            for p in powers
        ]
        for idx, item in enumerate(points):
            done_freqs = (freq,) if idx == len(points) - 1 else ()
            _commit_point(
                store, sid, item,
                CompletionMarkers(stage_task_id=sid, scan_round=rnd, completed_frequencies=done_freqs),
                completed_round=(idx == len(points) - 1),
            )
    _finish_pending_publish(store, sid)
    return store, sid


class FormalResultGoldenTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_three_stage_frozen_golden_literals_byte_for_byte(self):
        for stage, golden in GOLDEN_CASES.items():
            with self.subTest(stage=stage):
                store, sid = build_golden_store(self.root / stage, stage)
                snapshot = store.read_formal_publish_snapshot(sid)
                task = snapshot["task"]
                self.assertTrue(snapshot["measurement_complete"])
                self.assertEqual(task["stage_task_id"], f"{RUN_ID}:{stage}")
                self.assertEqual(task["run_id"], RUN_ID)
                self.assertEqual(task["stage"], stage)
                self.assertEqual(task["created_at"], CREATED_AT)
                self.assertEqual(task["formal_result_status"], "completed")

                plan = build_formal_result(snapshot)
                self.assertEqual(dict(plan.source_rounds), golden["source_rounds"])
                self.assertEqual(plan.source_rounds_digest, golden["source_rounds_digest"])
                self.assertEqual(plan.points_digest, golden["points_digest"])
                self.assertEqual(plan.measurement_id, golden["measurement_id"])
                self.assertEqual(plan.planned_sha256, golden["planned_sha256"])
                self.assertEqual(plan.size_bytes, golden["size_bytes"])
                self.assertEqual(plan.body, golden["body_text"].encode("utf-8"))

                # source_rounds 规范顺序与类型
                self.assertEqual(
                    canonical_json_bytes(plan.source_rounds).decode("utf-8"),
                    json.dumps(golden["source_rounds"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                )
                if stage == "cable_loss":
                    self.assertEqual(list(plan.source_rounds), ["path1", "path2"])
                    for path in ("path1", "path2"):
                        self.assertEqual(list(plan.source_rounds[path]), ["1.0", "2.0"])
                        for value in plan.source_rounds[path].values():
                            self.assertIs(type(value), int)
                            self.assertGreater(value, 0)
                else:
                    for key, value in plan.source_rounds.items():
                        self.assertEqual(str(float(key)), key)
                        self.assertIs(type(value), int)
                        self.assertGreater(value, 0)

                # 独立公式重算 measurement_id 与 DTO 交叉读取
                expected_id = f"{stage}_{hashlib.sha256(f'{sid}|{stage}|{plan.source_rounds_digest}|{plan.points_digest}'.encode('utf-8')).hexdigest()[:32]}"
                self.assertEqual(plan.measurement_id, expected_id)
                self.assertRegex(plan.measurement_id, MEASUREMENT_ID_PATTERN)
                self.assertEqual(plan.planned_sha256, hashlib.sha256(plan.body).hexdigest())
                self.assertEqual(plan.size_bytes, len(plan.body))

                dto = measurement_result_from_document(plan.document)
                self.assertEqual(dto.run_id, RUN_ID)
                self.assertEqual(dto.measurement_id, golden["measurement_id"])
                self.assertEqual(dto.created_at, CREATED_AT)
                self.assertEqual(dto.status.value, "completed")
                # 重复构建字节完全相同（不含动态时间/随机值）
                self.assertEqual(build_formal_result(snapshot).body, plan.body)

    def test_golden_outputs_readable_via_real_stage_result_repository(self):
        repo = FileStageResultRepository(paths=PathService(self.root / "storage"))
        for stage, golden in GOLDEN_CASES.items():
            with self.subTest(stage=stage):
                store, sid = build_golden_store(self.root / f"repo-{stage}", stage)
                plan = build_formal_result(store.read_formal_publish_snapshot(sid))
                ref = repo.save_canonical_bytes(
                    stage, plan.measurement_id, plan.body, operation_id=f"golden-{stage}"
                )
                loaded = repo.load(stage, ref.path)
                self.assertEqual(loaded.sha256, golden["planned_sha256"])
                self.assertEqual(loaded.size_bytes, golden["size_bytes"])
                self.assertEqual(loaded.measurement_id, golden["measurement_id"])
                self.assertEqual(loaded.result.measurement_id, golden["measurement_id"])
                self.assertEqual(loaded.result.run_id, RUN_ID)
                entries = repo.list_results(stage)
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0].measurement_id, golden["measurement_id"])
                # .resume_staging 残留不出现在正式列举中
                staging_dir = repo._directory_for(ref.stage) / ".resume_staging"
                staging_dir.mkdir(parents=True, exist_ok=True)
                (staging_dir / "orphan.json").write_bytes(plan.body)
                self.assertEqual(len(repo.list_results(stage)), 1)


class DriverSourceRoundCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _build_driver_store(self, name):
        db_path = self.root / name / "resume.sqlite3"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        store = SqliteResumeStore(db_path, create_schema=True)
        sid = f"{RUN_ID}:driver_mapping"
        grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="driver_mapping",
            frequencies=(1.0,),
            target_inputs_dbm=(-10.0,),
        )
        _create_task(store, "driver_mapping", grid, {})
        return store, sid, grid

    @staticmethod
    def _raw_point(sid, scan_round, source):
        output = -10.0
        return CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type="driver_power_mapping",
                scan_round=scan_round,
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

    @staticmethod
    def _target_point(sid, scan_round, source):
        return CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type="driver_power_mapping",
                scan_round=scan_round,
                frequency_ghz=1.0,
                target_input_dbm=-10.0,
                kind=POINT_KIND_TARGET,
            ),
            values={
                "target_input_power_dbm": -10.0,
                "source_power_dbm": source,
                "driver_output_power_dbm": -10.0,
                "gain_db": -10.0 - source,
            },
            valid=True,
            complete=True,
        )

    def test_driver_source_rounds_reject_cross_round_and_missing_round_status(self):
        from application.ports.resume_store import ResumeStoreError

        # 1) 旧完整轮存在，但更高位置新轮只有 target 没有同轮 raw：不得回退旧轮拼接。
        store, sid, _grid = self._build_driver_store("cross-round")
        markers1 = CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_frequencies=(1.0,),
            completed_target_points=((1.0, -10.0),),
        )
        _commit_point(
            store, sid, self._raw_point(sid, 1, -11.0),
            CompletionMarkers(stage_task_id=sid, scan_round=1),
            completed_round=False,
        )
        _commit_point(
            store, sid, self._target_point(sid, 1, -11.0),
            markers1,
            completed_round=True,
        )
        good_snapshot = store.read_formal_publish_snapshot(sid)
        self.assertEqual(
            dict(good_snapshot["source_rounds"]), {"1.0": 1}
        )
        _commit_point(
            store, sid, self._target_point(sid, 2, -12.0),
            CompletionMarkers(
                stage_task_id=sid,
                scan_round=2,
                completed_target_points=((1.0, -10.0),),
            ),
            completed_round=False,
        )
        snapshot = store.read_formal_publish_snapshot(sid)
        self.assertIsNone(
            snapshot["source_rounds"],
            "不得跨轮回退旧完整轮的 raw 与新轮 target 拼接",
        )
        self.assertEqual(snapshot["source_round_error"], "missing_source_round")

        # 2) 更高位置只有点事实而缺少轮次状态：不推断、不回填、不回退旧完成轮。
        store2, sid2, _grid2 = self._build_driver_store("missing-round-status")
        markers2 = CompletionMarkers(
            stage_task_id=sid2,
            scan_round=1,
            completed_frequencies=(1.0,),
            completed_target_points=((1.0, -10.0),),
        )
        _commit_point(
            store2, sid2, self._raw_point(sid2, 1, -11.0),
            CompletionMarkers(stage_task_id=sid2, scan_round=1),
            completed_round=False,
        )
        _commit_point(
            store2, sid2, self._target_point(sid2, 1, -11.0),
            markers2,
            completed_round=True,
        )
        _commit_point(
            store2, sid2, self._raw_point(sid2, 2, -12.0),
            CompletionMarkers(stage_task_id=sid2, scan_round=2),
            completed_round=False,
        )
        with store2._transaction() as connection:
            connection.execute(
                "DELETE FROM scan_rounds WHERE stage_task_id = ? AND scan_round = 2",
                (sid2,),
            )
        snapshot2 = store2.read_formal_publish_snapshot(sid2)
        self.assertIsNone(snapshot2["source_rounds"])
        self.assertEqual(
            snapshot2["source_round_error"], "missing_source_round"
        )
        self.assertEqual(
            [item.scan_round for item in store2.load_task(sid2).rounds], [1]
        )
        with self.assertRaises(ResumeStoreError):
            store2.read_formal_result_round(sid2)


class CanonicalContractTests(unittest.TestCase):
    def _cable_snapshot(self):
        return {
            "task": {
                "stage_task_id": "20261223T010203Z_abcd1234:cable_loss",
                "stage": "cable_loss",
                "measurement_type": "cable_loss",
                "formal_result_status": "completed",
                "run_id": "20261223T010203Z_abcd1234",
                "created_at": "2026-12-23T01:02:03Z",
                "formal_result_schema_version": "1.0",
            },
            "source_rounds": {"path1": {"1.0": 1}, "path2": {"1.0": 1}},
            "point_entries": (
                {
                    "logical_kind": "cable_loss_path",
                    "path": "path1",
                    "frequency_key": "1.0",
                    "round_id": 1,
                    "logical_coordinates": {"path": "path1", "frequency": 1.0},
                    "raw_measurement_values": {"loss_db": 1.25},
                    "valid": True,
                },
            ),
        }

    def _doc(self):
        return {
            "cable_losses": {
                "1.0": {
                    "cable1": 0.5, "cable2": 0.5, "cable3": 0.5,
                    "cable4": 0.5, "total_path1": 1.0, "total_path2": 2.0,
                }
            }
        }

    def test_canonical_number_rules_and_non_finite_rejection(self):
        self.assertEqual(
            canonical_json_bytes({"a": -0.0, "b": 0.0, "c": 2, "d": 0.1 + 0.2, "e": -2.5}),
            b'{"a":0,"b":0,"c":2,"d":0.30000000000000004,"e":-2.5}',
        )
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                with self.assertRaises(FormalResultBuildError):
                    canonical_json_bytes({"x": bad})
                snap = self._cable_snapshot()
                entries = (dict(snap["point_entries"][0], raw_measurement_values={"loss_db": bad}),)
                with self.assertRaises(FormalResultBuildError):
                    build_formal_result({**snap, "point_entries": entries}, self._doc())
        with self.assertRaises(FormalResultBuildError):
            build_formal_result(
                {
                    **self._cable_snapshot(),
                    "point_entries": (
                        dict(self._cable_snapshot()["point_entries"][0], raw_measurement_values={"loss_db": True}),
                    ),
                },
                self._doc(),
            )

    def test_points_digest_closed_fields_and_exclusion_of_time_identity_paths(self):
        base = build_formal_result(self._cable_snapshot(), self._doc())
        self.assertEqual(POINTS_DIGEST_FIELDS, frozenset({"stage_task_id", "measurement_type", "stage", "entries"}))
        self.assertEqual(
            ENTRY_FIELDS,
            frozenset({
                "logical_kind", "path", "frequency_key", "round_id",
                "logical_coordinates", "raw_measurement_values", "valid",
            }),
        )
        # 修改原始测量值改变 points_digest 与 measurement_id，但在给定 document 下不改变 body
        snap2 = self._cable_snapshot()
        snap2["point_entries"] = (
            dict(snap2["point_entries"][0], raw_measurement_values={"loss_db": 1.5}),
        )
        changed = build_formal_result(snap2, self._doc())
        self.assertNotEqual(base.points_digest, changed.points_digest)
        self.assertNotEqual(base.measurement_id, changed.measurement_id)
        # 给定 document 时类型数据不变，只有 identity 字段 measurement_id 随 points_digest 变化。
        self.assertEqual(base.document["cable_losses"], changed.document["cable_losses"])
        self.assertEqual(
            base.body.replace(base.measurement_id.encode("ascii"), b"MID"),
            changed.body.replace(changed.measurement_id.encode("ascii"), b"MID"),
        )

        # created_at 变化只进入正文公共字段，不进入 points_digest / measurement_id
        snap3 = self._cable_snapshot()
        snap3["task"] = dict(snap3["task"], created_at="2026-12-24T05:06:07Z")
        shifted_time = build_formal_result(snap3, self._doc())
        self.assertEqual(shifted_time.points_digest, base.points_digest)
        self.assertEqual(shifted_time.measurement_id, base.measurement_id)
        self.assertNotEqual(shifted_time.body, base.body)
        self.assertEqual(shifted_time.document["created_at"], "2026-12-24T05:06:07Z")

        # entry 额外字段（如绝对路径/动态字段/measurement_id）一律拒绝；valid=False 不进入摘要
        for extra_key in ("measurement_id", "created_at", "absolute_path", "random_id"):
            bad_entry = dict(self._cable_snapshot()["point_entries"][0], **{extra_key: "x"})
            with self.assertRaises(FormalResultBuildError):
                build_formal_result(
                    {**self._cable_snapshot(), "point_entries": (bad_entry,)}, self._doc()
                )
        invalid_entry = dict(self._cable_snapshot()["point_entries"][0], valid=False, raw_measurement_values={"loss_db": 999.0})
        only_valid = build_formal_result(
            {
                **self._cable_snapshot(),
                "point_entries": (
                    dict(self._cable_snapshot()["point_entries"][0], raw_measurement_values={"loss_db": 3.0}),
                    invalid_entry,
                ),
            },
            self._doc(),
        )
        one_only = build_formal_result(
            {
                **self._cable_snapshot(),
                "point_entries": (
                    dict(self._cable_snapshot()["point_entries"][0], raw_measurement_values={"loss_db": 3.0}),
                ),
            },
            self._doc(),
        )
        self.assertEqual(only_valid.points_digest, one_only.points_digest)
        self.assertEqual(only_valid.measurement_id, one_only.measurement_id)

    def test_source_rounds_validation_and_entry_sort_order(self):
        # 非规范频率键、布尔/0/负 round_id、缺路径拒绝
        for bad_rounds in (
            {"path1": {"1": 1}, "path2": {"1.0": 1}},
            {"path1": {"1.0": 0}, "path2": {"1.0": 1}},
            {"path1": {"1.0": -1}, "path2": {"1.0": 1}},
            {"path1": {"1.0": True}, "path2": {"1.0": 1}},
            {"path1": {"1.0": 1}},
        ):
            with self.subTest(bad_rounds=bad_rounds):
                with self.assertRaises(FormalResultBuildError):
                    build_formal_result(
                        {**self._cable_snapshot(), "source_rounds": bad_rounds}, self._doc()
                    )

        # entries 排序按 (logical_kind 声明序, path, 冻结频率计划序号, round_id, logical_coordinates JSON)
        snap = self._cable_snapshot()
        entries = (
            dict(snap["point_entries"][0], path="path2", frequency_key="2.0", logical_coordinates={"path": "path2", "frequency": 2.0}, raw_measurement_values={"loss_db": 2.0}),
            dict(snap["point_entries"][0], path="path2", frequency_key="1.0", logical_coordinates={"path": "path2", "frequency": 1.0}, raw_measurement_values={"loss_db": 2.0}),
            dict(snap["point_entries"][0], path="path1", frequency_key="2.0", logical_coordinates={"path": "path1", "frequency": 2.0}, raw_measurement_values={"loss_db": 1.0}),
            dict(snap["point_entries"][0]),
        )
        shuffled = (entries[2], entries[0], entries[3], entries[1])
        del shuffled
        from application.resume.formal_result_builder import project_point_entries
        from domain.resume.models import PlannedMeasurementGrid

        grid = PlannedMeasurementGrid(
            stage_task_id=snap["task"]["stage_task_id"],
            stage="cable_loss",
            frequencies=(2.0, 1.0),
            paths=("path1", "path2"),
        )
        from domain.resume.models import CommittedPoint, LogicalPointIdentity

        pts = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=grid.stage_task_id, measurement_type="cable_loss",
                    scan_round=1, frequency_ghz=freq, path=path,
                ),
                values={"loss_db": 1.0, "raw_dbm": -1.0}, valid=True, complete=True,
            )
            for path, freq in (("path2", 1.0), ("path1", 1.0), ("path2", 2.0), ("path1", 2.0))
        ]
        projected = project_point_entries(
            "cable_loss",
            grid,
            tuple(pts),
            {"path1": {"2.0": 1, "1.0": 1}, "path2": {"2.0": 1, "1.0": 1}},
        )
        # 冻结频率计划序号为 (2.0 -> 0, 1.0 -> 1)，path 按 path1 后 path2
        self.assertEqual(
            [(e["path"], e["frequency_key"]) for e in projected],
            [("path1", "2.0"), ("path1", "1.0"), ("path2", "2.0"), ("path2", "1.0")],
        )

    def test_source_round_selection_stable_failure_reasons(self):
        from application.resume.formal_result_builder import (
            SourceRoundSelectionError,
            select_formal_source_rounds,
        )

        sid = "20261223T010203Z_abcd1234:cable_loss"
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage="cable_loss", frequencies=(1.0,), paths=("path1", "path2")
        )

        def pt(rnd, path, *, complete=True, loss=1.0):
            return CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="cable_loss",
                    scan_round=rnd, frequency_ghz=1.0, path=path,
                ),
                values={"loss_db": loss, "raw_dbm": -loss},
                valid=True, complete=complete,
            )

        def rnd(rnd, status, protection=False):
            return ScanRound(
                stage_task_id=sid, scan_round=rnd, status=status,
                started_at=CREATED_AT,
                ended_at=ROUND_ENDED_AT if status is ScanRoundStatus.COMPLETED else None,
                protection_triggered=protection,
            )

        cases = [
            # 缺失 path2 点
            (
                [rnd(1, ScanRoundStatus.COMPLETED)], [pt(1, "path1")], None,
                "missing_source_round",
            ),
            # 点未完整
            (
                [rnd(1, ScanRoundStatus.COMPLETED)], [pt(1, "path1"), pt(1, "path2", complete=False)], None,
                "missing_source_round",
            ),
            # 两个完成有效轮冲突（线损唯一完成轮约束）
            (
                [rnd(1, ScanRoundStatus.COMPLETED), rnd(2, ScanRoundStatus.COMPLETED)],
                [pt(1, "path1"), pt(1, "path2"), pt(2, "path1"), pt(2, "path2")], None,
                "source_round_conflict",
            ),
            # 仅有保护中止轮
            (
                [rnd(1, ScanRoundStatus.PROTECTION_ABORTED, protection=True)],
                [pt(1, "path1")], None, "protected_round",
            ),
            # 活动保护状态
            (
                [rnd(1, ScanRoundStatus.COMPLETED)], [pt(1, "path1"), pt(1, "path2")],
                {"active": True, "operator_cleared": False}, "protected_round",
            ),
        ]
        for rounds, points, protection, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with self.assertRaises(SourceRoundSelectionError) as caught:
                    select_formal_source_rounds(
                        "cable_loss", grid, rounds, points, protection=protection
                    )
                self.assertEqual(caught.exception.reason_code, expected_code)

        # 同轮同逻辑键重复点 → duplicate_source_round（去重保护）
        duplicate_pts = [pt(1, "path1"), pt(1, "path2")]
        rounds_ok = [rnd(1, ScanRoundStatus.COMPLETED)]
        # 构造内部重复检测：直接调 project_formal_data / 重复条目校验走 entries 唯一性
        source_rounds, selected = select_formal_source_rounds(
            "cable_loss", grid, rounds_ok, duplicate_pts
        )
        self.assertEqual(source_rounds, {"path1": {"1.0": 1}, "path2": {"1.0": 1}})
        self.assertEqual(len(selected), 2)

        # 直接重复注入同一逻辑点（绕过 SQL PK）触发 duplicate_source_round
        with self.assertRaises(SourceRoundSelectionError) as dup_caught:
            select_formal_source_rounds(
                "cable_loss", grid, rounds_ok,
                duplicate_pts + [pt(1, "path1", loss=3.3)],
            )
        self.assertEqual(dup_caught.exception.reason_code, "duplicate_source_round")

        # 同轮存在重复轮记录 → duplicate_source_round
        with self.assertRaises(SourceRoundSelectionError) as dup_r_caught:
            select_formal_source_rounds(
                "cable_loss", grid, [rounds_ok[0], rounds_ok[0]], duplicate_pts
            )
        self.assertEqual(dup_r_caught.exception.reason_code, "duplicate_source_round")

    def test_projected_entry_coordinates_and_raw_value_keys_per_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stage in ("cable_loss", "driver_mapping", "amplifier"):
                with self.subTest(stage=stage):
                    store, sid = build_golden_store(root / stage, stage)
                    snap = store.read_formal_publish_snapshot(sid)
                    entries = snap["point_entries"]
                    self.assertTrue(entries)
                    for e in entries:
                        self.assertEqual(set(e), set(ENTRY_FIELDS))
                        self.assertIs(e["valid"], True)
                        coords = e["logical_coordinates"]
                        if stage == "cable_loss":
                            self.assertEqual(e["logical_kind"], "cable_loss_path")
                            self.assertEqual(set(coords), {"path", "frequency"})
                            self.assertIn(e["path"], ("path1", "path2"))
                            self.assertEqual(set(e["raw_measurement_values"]), {"loss_db", "raw_dbm"})
                            self.assertEqual(e["round_id"], snap["source_rounds"][e["path"]][e["frequency_key"]])
                        elif stage == "driver_mapping":
                            self.assertIsNone(e["path"])
                            self.assertEqual(
                                set(coords),
                                {"frequency", "round", "source_power_dbm", "target_power_dbm"},
                            )
                            if e["logical_kind"] == "driver_raw_point":
                                self.assertIsNone(coords["target_power_dbm"])
                                self.assertEqual(
                                    set(e["raw_measurement_values"]),
                                    {"source_power_dbm", "driver_output_power_dbm", "gain_db", "analyzer_raw_dbm"},
                                )
                            else:
                                self.assertEqual(e["logical_kind"], "driver_target_point")
                                self.assertIsNotNone(coords["target_power_dbm"])
                                self.assertEqual(
                                    set(e["raw_measurement_values"]),
                                    {"target_input_power_dbm", "source_power_dbm", "driver_output_power_dbm", "gain_db"},
                                )
                            self.assertEqual(e["round_id"], snap["source_rounds"][e["frequency_key"]])
                        else:
                            self.assertEqual(e["logical_kind"], "amplifier_power_point")
                            self.assertIsNone(e["path"])
                            self.assertEqual(set(coords), {"frequency", "round", "planned_power_point"})
                            for raw_key in ("gain_db", "dc_power_w", "efficiency_percent", "voltage.V1", "current.I1"):
                                self.assertIn(raw_key, e["raw_measurement_values"])
                            self.assertEqual(e["round_id"], snap["source_rounds"][e["frequency_key"]])
                        for v in e["raw_measurement_values"].values():
                            self.assertIsInstance(v, (int, float))
                            self.assertNotIsInstance(v, bool)
                            self.assertTrue(math.isfinite(v))


if __name__ == "__main__":
    unittest.main()
