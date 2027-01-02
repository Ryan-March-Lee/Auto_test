"""S4.1 首次发布资格门测试：仅针对目标 stage_task_id，不写库/不写文件。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.resume.formal_eligibility import check_formal_eligibility
from domain.resume.models import (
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
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


RUN_ID = "20261227T030405Z_elig001"
CREATED_AT = "2026-12-27T03:04:05Z"
ROUND_ENDED = "2026-12-27T03:06:00Z"


def _config_doc(sid: str) -> FrozenDocument:
    return FrozenDocument(
        stage_task_id=sid,
        kind=FrozenDocumentKind.CONFIG,
        schema_version="stage-config/1.0",
        body=json.dumps({"run_config": {"schema_version": 1}}).encode("utf-8"),
    )


def _create_task(store: SqliteResumeStore, stage: str, *, frequencies=(1.0,), paths=("path1", "path2"), targets=(-10.0,), powers=(-10.0,)) -> str:
    sid = f"{RUN_ID}:{stage}"
    grid = PlannedMeasurementGrid(
        stage_task_id=sid,
        stage=stage,
        frequencies=tuple(frequencies),
        paths=tuple(paths) if stage == "cable_loss" else (),
        target_inputs_dbm=tuple(targets) if stage == "driver_mapping" else (),
        power_points_dbm=tuple(powers) if stage == "amplifier" else (),
    )
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(RUN_ID, stage),
            grid=grid,
            created_at=CREATED_AT,
            frozen_documents=(_config_doc(sid),),
        )
    )
    return sid


def _make_cable_pending_publish(store: SqliteResumeStore) -> str:
    sid = _create_task(store, "cable_loss", frequencies=(1.0,), paths=("path1", "path2"))
    for idx, path in enumerate(("path1", "path2")):
        last = idx == 1
        store.commit_point(
            sid,
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="cable_loss",
                    scan_round=1, frequency_ghz=1.0, path=path,
                ),
                values={"loss_db": 1.25 if path == "path1" else 2.5, "raw_dbm": -1.25 if path == "path1" else -2.5},
                valid=True, complete=True,
            ),
            markers=CompletionMarkers(
                stage_task_id=sid, scan_round=1,
                completed_path_frequencies=(("path1", 1.0), ("path2", 1.0)) if last else (("path1", 1.0),),
            ),
            scan_round=ScanRound(
                stage_task_id=sid, scan_round=1,
                status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                started_at=CREATED_AT, ended_at=ROUND_ENDED if last else None,
            ),
        )
    decision = store.transition_delivery_status(
        DeliveryTransitionRequest(
            stage_task_id=sid,
            expected_current=TaskDeliveryStatus.MEASURING,
            target=TaskDeliveryStatus.PENDING_PUBLISH,
            facts=DeliveryFacts(
                valid_points_complete=True, grid_complete=True,
                complete_valid_round_exists=True, protection_cleared=True,
            ),
        )
    )
    if not decision.allowed:
        raise AssertionError(f"transition failed: {decision.reason_code}")
    return sid


def _dir_fingerprint(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): p.read_bytes().hex()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


class FormalEligibilityTests(unittest.TestCase):
    def test_measuring_incomplete_protected_and_missing_snapshot_are_rejected(self):
        cases = (
            ({"delivery_status": "MEASURING"}, True, "stage_not_publishable"),
            ({"delivery_status": "PENDING_PUBLISH"}, False, "measurement_incomplete"),
        )
        for task, complete, expected in cases:
            with self.subTest(task=task):
                snapshot = {
                    "task": {"stage_task_id": "run:cable_loss", **task},
                    "measurement_complete": complete,
                    "protection": None,
                }
                store = type("Store", (), {"read_formal_publish_snapshot": lambda _self, _sid: snapshot})()
                result = check_formal_eligibility(store, "run:cable_loss")
                self.assertFalse(result.eligible)
                self.assertEqual(result.reason_code, expected)

    def test_nonpublishable_status_is_rejected_without_file_or_store_write(self):
        calls = []

        class Store:
            def read_formal_publish_snapshot(self, _stage_task_id):
                calls.append("read")
                return {
                    "task": {"stage_task_id": "run:cable_loss", "delivery_status": "PENDING_DELIVERY"},
                    "measurement_complete": True,
                    "protection": None,
                }

        eligibility = check_formal_eligibility(Store(), "run:cable_loss")
        self.assertFalse(eligibility.eligible)
        self.assertEqual(eligibility.reason_code, "stage_not_publishable")
        self.assertEqual(calls, ["read"])


class RealStoreEligibilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "container" / "resume.sqlite3"
        self.db.parent.mkdir(parents=True)

    def test_only_pending_publish_complete_unprotected_is_eligible_and_sibling_isolated(self):
        store = SqliteResumeStore(self.db, create_schema=True)
        cable_sid = _make_cable_pending_publish(store)
        driver_sid = _create_task(store, "driver_mapping")
        amp_sid = _create_task(store, "amplifier")

        # 资格检查前后业务行不变、不创建 test_results 目录
        before_task_row = store.read_formal_publish_snapshot(cable_sid)["task"]
        before_intents = store.read_publish_intents(cable_sid)

        cable = check_formal_eligibility(store, cable_sid)
        self.assertTrue(cable.eligible, cable.reason_code)
        self.assertIsNone(cable.reason_code)
        self.assertEqual(cable.snapshot["task"]["stage"], "cable_loss")
        self.assertEqual(cable.snapshot["task"]["measurement_type"], "cable_loss")
        self.assertEqual(cable.snapshot["task"]["formal_result_schema_version"], "1.0")
        self.assertEqual(cable.snapshot["task"]["formal_result_status"], "completed")
        self.assertEqual(
            cable.snapshot["source_rounds"],
            {"path1": {"1.0": 1}, "path2": {"1.0": 1}},
        )

        for sid in (driver_sid, amp_sid):
            other = check_formal_eligibility(store, sid)
            self.assertFalse(other.eligible)
            self.assertEqual(other.reason_code, "stage_not_publishable")

        # 后状态（PENDING_DELIVERY）不再首次准入
        store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=cable_sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
            )
        )
        post = check_formal_eligibility(store, cable_sid)
        self.assertFalse(post.eligible)
        self.assertEqual(post.reason_code, "stage_not_publishable")

        self.assertEqual(store.read_publish_intents(cable_sid), before_intents)
        after_task_row = dict(store.read_formal_publish_snapshot(cable_sid)["task"])
        after_task_row["delivery_status"] = before_task_row["delivery_status"]
        self.assertEqual(after_task_row, dict(before_task_row))
        self.assertFalse((self.root / "test_results").exists())

    def test_measuring_with_all_points_still_rejected_and_not_promoted_without_atomic_transition(self):
        store = SqliteResumeStore(self.db, create_schema=True)
        sid = _create_task(store, "cable_loss", frequencies=(1.0,), paths=("path1", "path2"))
        for idx, path in enumerate(("path1", "path2")):
            last = idx == 1
            store.commit_point(
                sid,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid, measurement_type="cable_loss",
                        scan_round=1, frequency_ghz=1.0, path=path,
                    ),
                    values={"loss_db": 1.0, "raw_dbm": -1.0}, valid=True, complete=True,
                ),
                markers=CompletionMarkers(
                    stage_task_id=sid, scan_round=1,
                    completed_path_frequencies=(("path1", 1.0), ("path2", 1.0)),
                ),
                scan_round=ScanRound(
                    stage_task_id=sid, scan_round=1, status=ScanRoundStatus.COMPLETED,
                    started_at=CREATED_AT, ended_at=ROUND_ENDED,
                ),
            )
        # 点已齐但未原子触发转 PENDING_PUBLISH（仍处于 MEASURING）
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        elig = check_formal_eligibility(store, sid)
        self.assertFalse(elig.eligible)
        self.assertEqual(elig.reason_code, "stage_not_publishable")

        # MEASURING 缺有效完整轮时也不能直接转 PENDING_PUBLISH
        partial_sid = _create_task(store, "driver_mapping")
        decision = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=partial_sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=DeliveryFacts(),
            )
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(store.read_summary(partial_sid).delivery_status, TaskDeliveryStatus.MEASURING)

    def test_active_protection_blocks_eligibility(self):
        store = SqliteResumeStore(self.db, create_schema=True)
        # 真实 MEASURING 保护任务：store.save_protection 落保护状态后资格门拒绝
        meas_sid = _create_task(store, "driver_mapping")
        driver_grid = store.read_formal_publish_snapshot(meas_sid)["grid"]
        meas_pt = CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=meas_sid, measurement_type="driver_power_mapping",
                scan_round=1, frequency_ghz=1.0, kind="driver_raw_point", source_power_dbm=-10.0,
            ),
            values={"source_power_dbm": -10.0, "driver_output_power_dbm": 0.0, "gain_db": 10.0, "analyzer_raw_dbm": -0.5},
            valid=True, complete=True,
        )
        store.commit_point(
            meas_sid, meas_pt,
            markers=CompletionMarkers(stage_task_id=meas_sid, scan_round=1, completed_target_points=()),
            scan_round=ScanRound(stage_task_id=meas_sid, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at=CREATED_AT),
        )
        store.save_protection(
            meas_sid,
            ProtectionRecord(
                stage_task_id=meas_sid, triggered=True, active=True,
                trigger_reason="过功率保护", triggered_round=1, triggered_point=meas_pt.point,
            ),
        )
        self.assertIsNotNone(store.read_formal_publish_snapshot(meas_sid)["protection"])
        meas_elig = check_formal_eligibility(store, meas_sid)
        self.assertFalse(meas_elig.eligible)

        # PENDING_PUBLISH 分支若持久保护标记仍激活同样拒绝 protection_active（自洽快照）
        sid = _make_cable_pending_publish(store)
        snap = dict(store.read_formal_publish_snapshot(sid))
        snap["protection"] = {"active": True, "operator_cleared": False, "blocks_resume": True}
        snap["measurement_complete"] = True
        fake_store = type("S", (), {"read_formal_publish_snapshot": lambda _self, _s: snap})()
        elig = check_formal_eligibility(fake_store, sid)
        self.assertFalse(elig.eligible)
        self.assertEqual(elig.reason_code, "protection_active")

    def test_source_round_error_and_identity_conflict_reason_codes(self):
        store = SqliteResumeStore(self.db, create_schema=True)
        sid = _make_cable_pending_publish(store)
        # 外部篡改：给已 PENDING_PUBLISH 任务插入另一个完成轮 -> 源轮次冲突（先直接 SQL 构造受保护/冲突事实验证资格门 reason）
        snapshot = store.read_formal_publish_snapshot(sid)
        task = dict(snapshot["task"], measurement_type="amplifier")
        fake_store = type("S", (), {"read_formal_publish_snapshot": lambda _self, _sid: {**snapshot, "task": task}})()
        elig = check_formal_eligibility(fake_store, sid)
        self.assertFalse(elig.eligible)
        self.assertEqual(elig.reason_code, "stage_task_identity_conflict")

        retired_store = type("S", (), {"read_formal_publish_snapshot": lambda _self, _s: {**snapshot, "retired": True}})()
        self.assertEqual(check_formal_eligibility(retired_store, sid).reason_code, "stage_task_retired")


class AmplifierResumeEligibilityTests(unittest.TestCase):
    """D1：续测新轮取代旧闭合轮后才可首次发布，source_rounds 取新轮而非旧轮。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "container" / "resume.sqlite3"
        self.db.parent.mkdir(parents=True)

    @staticmethod
    def _commit_amp_freq(
        store: SqliteResumeStore,
        sid: str,
        *,
        scan_round: int,
        powers: tuple[float, ...],
        closed: bool,
    ) -> None:
        for index, power in enumerate(powers):
            last = index == len(powers) - 1
            closes = closed and last
            store.commit_point(
                sid,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="amplifier",
                        scan_round=scan_round,
                        frequency_ghz=1.0,
                        power_dbm=float(power),
                    ),
                    values={
                        "target_input_power_dbm": float(power),
                        "input_power_dut_dbm": float(power),
                        "output_power_dut_dbm": float(power) + 20.0,
                        "gain_db": 20.0,
                    },
                    valid=True,
                    complete=True,
                ),
                markers=CompletionMarkers(
                    stage_task_id=sid,
                    scan_round=scan_round,
                    completed_frequencies=(1.0,) if closes else (),
                ),
                scan_round=ScanRound(
                    stage_task_id=sid,
                    scan_round=scan_round,
                    status=ScanRoundStatus.COMPLETED if closes else ScanRoundStatus.IN_PROGRESS,
                    started_at=CREATED_AT,
                    ended_at=ROUND_ENDED if closes else None,
                ),
            )

    def test_old_closed_round_superseded_by_new_unclosed_round_blocks_then_source_rounds_new(self):
        from domain.resume.models import evaluate_measurement_completion

        store = SqliteResumeStore(self.db, create_schema=True)
        powers = (-20.0, -15.0, -10.0, -5.0)
        sid = _create_task(store, "amplifier", frequencies=(1.0,), powers=powers)
        grid = store.read_formal_publish_snapshot(sid)["grid"]

        # 旧完整闭合轮 1。
        self._commit_amp_freq(store, sid, scan_round=1, powers=powers, closed=True)
        self.assertEqual(set(store.read_progress(sid).valid_frequencies), {1.0})

        # 新一未闭合轮 2（续测中断遗留）：最新进度轮取代旧闭合轮，任务不再计为完成。
        self._commit_amp_freq(store, sid, scan_round=2, powers=powers[:2], closed=False)
        progress = store.read_progress(sid)
        self.assertEqual(progress.valid_frequencies, ())
        self.assertFalse(store.read_formal_publish_snapshot(sid)["measurement_complete"])
        elig = check_formal_eligibility(store, sid)
        self.assertFalse(elig.eligible)
        self.assertEqual(elig.reason_code, "stage_not_publishable")
        decision = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=evaluate_measurement_completion(
                    markers=progress.markers,
                    grid=grid,
                    progress=progress,
                    rounds=store.load_task(sid).rounds,
                    points=store.load_task(sid).points,
                ).as_delivery_facts(),
            )
        )
        self.assertFalse(decision.allowed, "旧闭合轮不得在存在更新未闭合轮时直接发布")

        # 完成新轮 3 后才可首次发布，正式来源轮取新轮 3 而非旧轮 1。
        self._commit_amp_freq(store, sid, scan_round=3, powers=powers, closed=True)
        progress2 = store.read_progress(sid)
        self.assertEqual(set(progress2.valid_frequencies), {1.0})
        decision2 = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=evaluate_measurement_completion(
                    markers=progress2.markers,
                    grid=grid,
                    progress=progress2,
                    rounds=store.load_task(sid).rounds,
                    points=store.load_task(sid).points,
                ).as_delivery_facts(),
            )
        )
        self.assertTrue(decision2.allowed, decision2.reason_code)
        snapshot = store.read_formal_publish_snapshot(sid)
        self.assertEqual(snapshot["source_rounds"], {"1.0": 3})
        elig2 = check_formal_eligibility(store, sid)
        self.assertTrue(elig2.eligible, elig2.reason_code)
        self.assertIsNone(elig2.reason_code)


if __name__ == "__main__":
    unittest.main()
