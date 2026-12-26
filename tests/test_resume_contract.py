"""S1.1 断点续测领域契约与恢复状态机首次定型测试。

覆盖阶段任务身份与固定映射、TaskDeliveryStatus 全部合法/非法转换、冲突与修复
失败自环、manifest ArtifactStatus 命名分离、有效点/扫描轮次/完成边界/恢复起点、
尝试与中断/恢复历史、保护阻断与显式继续安全门、只读/管理/存储端口分离和
S1.2 持久化列/唯一约束规则。
"""

from __future__ import annotations

import ast
import inspect
import unittest
from dataclasses import fields
from pathlib import Path

from domain.run.models import (
    ARTIFACT_STATUS_TRANSITIONS,
    ArtifactStatus,
    RunStatus,
    StageStatus,
)
from domain.resume.models import (
    DELIVERY_CONFLICT_DETECTION_ENTRY,
    DELIVERY_CONFLICT_HANDLING_STEP,
    DELIVERY_CONFLICT_REASON,
    DELIVERY_STATUS_COLUMN_RULE,
    FORMAL_RESULT_SCHEMA_AMPLIFIER,
    FORMAL_RESULT_SCHEMA_CABLE_LOSS,
    FORMAL_RESULT_SCHEMA_DRIVER_MAPPING,
    INITIAL_RESUME_STATE,
    INITIAL_TASK_DELIVERY_STATUS,
    MEASUREMENT_TYPE_AMPLIFIER,
    MEASUREMENT_TYPE_CABLE_LOSS,
    MEASUREMENT_TYPE_DRIVER_POWER_MAPPING,
    PERSISTED_STAGE_TASK_COLUMNS,
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    RESUME_TRANSITIONS,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    STAGE_SPECS,
    STAGE_TASK_ID_SQL_CHECK,
    STAGE_TASK_UNIQUE_CONSTRAINTS,
    TASK_DELIVERY_STATUS_VALUES,
    TASK_DELIVERY_TRANSITIONS,
    TASK_SCOPED_TABLE_RULES,
    TASK_SCOPED_TABLES,
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    DeliveryFacts,
    DeliveryTransitionDecision,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    ProtectionRecord,
    PublishIntent,
    PublishIntentStatus,
    RecoveryPosition,
    RecoveryRecord,
    ResumeContractError,
    ResumeEvent,
    ResumeFacts,
    ResumeLifecycleState,
    ResumeStartPosition,
    ResumeTransitionDecision,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
    build_stage_task_id,
    determine_resume_start,
    evaluate_delivery_transition,
    evaluate_measurement_completion,
    evaluate_resume_transition,
    parse_stage_task_id,
    select_driver_mapping_formal_rounds,
    select_formal_result_round,
    amplifier_frequency_round_closure_valid,
    amplifier_progress_summary,
    select_amplifier_formal_rounds,
    select_amplifier_progress_rounds,
    validate_stage,
    validate_utc_timestamp,
)
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
    FrozenDocumentReference,
    PointCommitResult,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeSafetyCheckRequest,
    ResumeSafetyCheckResult,
    ResumeTaskDetail,
    ResumeTaskSummary,
    evaluate_resume_safety_check,
)
from application.ports.resume_store import (
    ResumeReadOnlyStorePort,
    ResumeStoreCorruptionError,
    ResumeStoreError,
    ResumeStorePort,
)
from application.ports.resume_safety import (
    ResumeSafetyCheckError,
    ResumeSafetyCheckPort,
)
from application.ports.resume_management import (
    ResumeDiscoveryPort,
    ResumeManagementPort,
)


ROOT = Path(__file__).resolve().parents[1]
_T0 = "2026-12-22T10:00:00Z"
_T1 = "2026-12-22T10:05:00Z"
_T2 = "2026-12-22T10:10:00Z"
_T3 = "2026-12-22T10:15:00Z"


def _identity(run_id: str = "20261222T100000Z_a1b2c3d4", stage: str = STAGE_CABLE_LOSS) -> StageTaskIdentity:
    return StageTaskIdentity.create(run_id, stage)


def _point(
    identity: StageTaskIdentity,
    *,
    scan_round: int = 1,
    frequency: float = 2.4,
    path: str | None = None,
    target: float | None = None,
    power: float | None = None,
) -> LogicalPointIdentity:
    if identity.stage == STAGE_CABLE_LOSS:
        path = "path1" if path is None else path
        target = None
        power = None
    elif identity.stage == STAGE_DRIVER_MAPPING:
        target = 10.0 if target is None else target
        path = None
        power = None
    else:
        power = 20.0 if power is None else power
        path = None
        target = None
    return LogicalPointIdentity(
        stage_task_id=identity.stage_task_id,
        measurement_type=identity.measurement_type,
        scan_round=scan_round,
        frequency_ghz=frequency,
        path=path,
        target_input_dbm=target,
        power_dbm=power,
    )


def _raw_point(
    identity: StageTaskIdentity,
    *,
    scan_round: int = 1,
    frequency: float = 2.4,
    source_power_dbm: float = 9.0,
) -> LogicalPointIdentity:
    return LogicalPointIdentity(
        stage_task_id=identity.stage_task_id,
        measurement_type=identity.measurement_type,
        scan_round=scan_round,
        frequency_ghz=frequency,
        kind=POINT_KIND_DRIVER_RAW,
        source_power_dbm=source_power_dbm,
    )


def _grid(identity: StageTaskIdentity, *, stage: str | None = None) -> PlannedMeasurementGrid:
    selected = stage or identity.stage
    if selected == STAGE_CABLE_LOSS:
        return PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=selected,
            frequencies=(2.4, 2.5),
            paths=("path1", "path2"),
        )
    if selected == STAGE_DRIVER_MAPPING:
        return PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=selected,
            frequencies=(2.4, 2.5),
            target_inputs_dbm=(10.0, 12.0),
        )
    return PlannedMeasurementGrid(
        stage_task_id=identity.stage_task_id,
        stage=selected,
        frequencies=(2.4, 2.5),
        power_points_dbm=(10.0, 20.0),
    )


def _complete_markers(identity: StageTaskIdentity, *, scan_round: int = 1) -> CompletionMarkers:
    if identity.stage == STAGE_CABLE_LOSS:
        return CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=scan_round,
            completed_paths=("path1", "path2"),
            completed_path_frequencies=(
                ("path1", 2.4),
                ("path1", 2.5),
                ("path2", 2.4),
                ("path2", 2.5),
            ),
        )
    if identity.stage == STAGE_DRIVER_MAPPING:
        return CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=scan_round,
            completed_frequencies=(2.4, 2.5),
            completed_target_points=(
                (2.4, 10.0),
                (2.4, 12.0),
                (2.5, 10.0),
                (2.5, 12.0),
            ),
        )
    return CompletionMarkers(
        stage_task_id=identity.stage_task_id,
        scan_round=scan_round,
        completed_frequencies=(2.4, 2.5),
    )


def _amp_committed(
    identity: StageTaskIdentity,
    *,
    scan_round: int = 1,
    frequency: float = 2.4,
    power: float = 10.0,
    gain: float = 20.0,
    compression_db: float | None = None,
    compression_reached: bool | None = None,
) -> CommittedPoint:
    point_identity = _point(
        identity, scan_round=scan_round, frequency=frequency, power=power
    )
    values: dict[str, object] = {
        "target_input_power_dbm": float(power),
        "input_power_dut_dbm": float(power),
        "output_power_dut_dbm": float(power) + float(gain),
        "gain_db": float(gain),
    }
    if compression_db is not None:
        values["compression_db"] = float(compression_db)
    if compression_reached is not None:
        values["compression_reached"] = compression_reached
    return CommittedPoint(
        point=point_identity, values=values, valid=True, complete=True
    )


def _driver_committed_points(
    identity: StageTaskIdentity,
    *,
    scan_round: int = 1,
    frequencies: tuple[float, ...] = (2.4, 2.5),
    target_frequencies: tuple[float, ...] | None = None,
    targets: tuple[float, ...] = (10.0, 12.0),
    include_raw: bool = True,
) -> tuple[CommittedPoint, ...]:
    points: list[CommittedPoint] = []
    if include_raw:
        for frequency in frequencies:
            for target in targets:
                raw_source = target - 1.0
                raw_identity = _raw_point(
                    identity,
                    scan_round=scan_round,
                    frequency=frequency,
                    source_power_dbm=raw_source,
                )
                points.append(
                    CommittedPoint(
                        point=raw_identity,
                        values={
                            "source_power_dbm": raw_source,
                            "driver_output_power_dbm": target,
                            "gain_db": target - raw_source,
                            "analyzer_raw_dbm": raw_source - 9.0,
                        },
                        valid=True,
                        complete=True,
                    )
                )
    for frequency in (
        frequencies if target_frequencies is None else target_frequencies
    ):
        for target in targets:
            points.append(
                CommittedPoint(
                    point=_point(
                        identity,
                        scan_round=scan_round,
                        frequency=frequency,
                        target=target,
                    ),
                    values={
                        "target_input_power_dbm": target,
                        "source_power_dbm": target - 1.0,
                        "driver_output_power_dbm": target,
                        "gain_db": 1.0,
                    },
                    valid=True,
                    complete=True,
                )
            )
    return tuple(points)


def _complete_facts(**overrides) -> DeliveryFacts:
    values = {
        "valid_points_complete": True,
        "grid_complete": True,
        "complete_valid_round_exists": True,
        "protection_cleared": True,
    }
    values.update(overrides)
    return DeliveryFacts(**values)


def _all_true_delivery_facts(**overrides) -> DeliveryFacts:
    values = {
        "valid_points_complete": True,
        "grid_complete": True,
        "complete_valid_round_exists": True,
        "protection_cleared": True,
        "publish_eligibility_passed": True,
        "formal_result_registered": True,
        "manifest_failed_artifact": True,
        "delivery_failure": True,
        "explicit_retry_failed": True,
        "retry_failed_before_leaving": True,
        "csv_completed": True,
        "report_completed": True,
        "artifact_files_verified": True,
        "completed_artifact_issue": True,
        "explicit_repair": True,
        "repair_verified": True,
        "repair_failed": True,
        "delivery_reason": "non-empty reason",
    }
    values.update(overrides)
    return DeliveryFacts(**values)


def _protocol_method_names(protocol: type) -> set[str]:
    names: set[str] = set()
    for cls in protocol.__mro__:
        if cls is object or cls.__module__ == "typing":
            continue
        for name, value in cls.__dict__.items():
            if not name.startswith("_") and inspect.isfunction(value):
                names.add(name)
        for name in getattr(cls, "__annotations__", {}):
            if not name.startswith("_"):
                names.add(name)
    return names


class TaskDeliveryStatusTests(unittest.TestCase):
    def test_enum_has_exact_six_non_empty_values(self):
        self.assertEqual(
            {item.name: item.value for item in TaskDeliveryStatus},
            {
                "MEASURING": "MEASURING",
                "PENDING_PUBLISH": "PENDING_PUBLISH",
                "PENDING_DELIVERY": "PENDING_DELIVERY",
                "DELIVERY_FAILED": "DELIVERY_FAILED",
                "REPAIRING": "REPAIRING",
                "DELIVERED": "DELIVERED",
            },
        )
        self.assertTrue(all(value for value in TASK_DELIVERY_STATUS_VALUES))
        self.assertEqual(TASK_DELIVERY_STATUS_VALUES, tuple(item.value for item in TaskDeliveryStatus))
        self.assertIs(INITIAL_TASK_DELIVERY_STATUS, TaskDeliveryStatus.MEASURING)

    def test_transition_table_freezes_exact_legal_pairs(self):
        expected = {
            (TaskDeliveryStatus.MEASURING, TaskDeliveryStatus.PENDING_PUBLISH),
            (TaskDeliveryStatus.PENDING_PUBLISH, TaskDeliveryStatus.PENDING_DELIVERY),
            (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERY_FAILED),
            (TaskDeliveryStatus.DELIVERY_FAILED, TaskDeliveryStatus.PENDING_DELIVERY),
            (TaskDeliveryStatus.DELIVERY_FAILED, TaskDeliveryStatus.DELIVERY_FAILED),
            (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERED),
            (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.REPAIRING),
            (TaskDeliveryStatus.DELIVERED, TaskDeliveryStatus.REPAIRING),
            (TaskDeliveryStatus.REPAIRING, TaskDeliveryStatus.DELIVERED),
            (TaskDeliveryStatus.REPAIRING, TaskDeliveryStatus.REPAIRING),
        }
        actual = {
            (source, target)
            for source, targets in TASK_DELIVERY_TRANSITIONS.items()
            for target in targets
        }
        self.assertEqual(actual, expected)

    def test_all_legal_transitions_are_allowed_with_required_facts(self):
        cases = {
            (TaskDeliveryStatus.MEASURING, TaskDeliveryStatus.PENDING_PUBLISH): _complete_facts(),
            (TaskDeliveryStatus.PENDING_PUBLISH, TaskDeliveryStatus.PENDING_DELIVERY): DeliveryFacts(
                publish_eligibility_passed=True, formal_result_registered=True
            ),
            (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERY_FAILED): DeliveryFacts(
                manifest_failed_artifact=True, delivery_failure=True
            ),
            (TaskDeliveryStatus.DELIVERY_FAILED, TaskDeliveryStatus.PENDING_DELIVERY): DeliveryFacts(
                explicit_retry_failed=True
            ),
            (TaskDeliveryStatus.DELIVERY_FAILED, TaskDeliveryStatus.DELIVERY_FAILED): DeliveryFacts(
                explicit_retry_failed=True,
                retry_failed_before_leaving=True,
                delivery_reason="retry failed before leaving delivery_failed",
            ),
            (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERED): DeliveryFacts(
                formal_result_registered=True,
                csv_completed=True,
                report_completed=True,
                artifact_files_verified=True,
            ),
            (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.REPAIRING): DeliveryFacts(
                formal_result_registered=True,
                completed_artifact_issue=True,
                explicit_repair=True,
            ),
            (TaskDeliveryStatus.DELIVERED, TaskDeliveryStatus.REPAIRING): DeliveryFacts(
                completed_artifact_issue=True, explicit_repair=True
            ),
            (TaskDeliveryStatus.REPAIRING, TaskDeliveryStatus.DELIVERED): DeliveryFacts(
                repair_verified=True
            ),
            (TaskDeliveryStatus.REPAIRING, TaskDeliveryStatus.REPAIRING): DeliveryFacts(
                repair_failed=True, delivery_reason="repair verification failed"
            ),
        }
        for (source, target), facts in cases.items():
            with self.subTest(source=source.value, target=target.value):
                decision = evaluate_delivery_transition(source, target, facts)
                self.assertIsInstance(decision, DeliveryTransitionDecision)
                self.assertTrue(decision.allowed)
                self.assertFalse(decision.conflict)
                self.assertEqual(decision.from_status, source)
                self.assertEqual(decision.to_status, target)
                self.assertEqual(decision.status_changed, target is not source)
                self.assertIsNone(decision.reason_code)

    def test_legal_transition_conditions_reject_missing_facts(self):
        cases = [
            (
                TaskDeliveryStatus.MEASURING,
                TaskDeliveryStatus.PENDING_PUBLISH,
                [
                    {"valid_points_complete": False},
                    {"grid_complete": False},
                    {"complete_valid_round_exists": False},
                    {"protection_cleared": False},
                ],
            ),
            (
                TaskDeliveryStatus.PENDING_PUBLISH,
                TaskDeliveryStatus.PENDING_DELIVERY,
                [{"publish_eligibility_passed": False}, {"formal_result_registered": False}],
            ),
            (
                TaskDeliveryStatus.PENDING_DELIVERY,
                TaskDeliveryStatus.DELIVERY_FAILED,
                [{"manifest_failed_artifact": False}, {"delivery_failure": False}],
            ),
            (
                TaskDeliveryStatus.DELIVERY_FAILED,
                TaskDeliveryStatus.PENDING_DELIVERY,
                [{"explicit_retry_failed": False}],
            ),
            (
                TaskDeliveryStatus.DELIVERY_FAILED,
                TaskDeliveryStatus.DELIVERY_FAILED,
                [
                    {"explicit_retry_failed": False},
                    {"retry_failed_before_leaving": False},
                    {"delivery_reason": None},
                    {"delivery_reason": "   "},
                ],
            ),
            (
                TaskDeliveryStatus.PENDING_DELIVERY,
                TaskDeliveryStatus.DELIVERED,
                [
                    {"formal_result_registered": False},
                    {"csv_completed": False},
                    {"report_completed": False},
                    {"artifact_files_verified": False},
                ],
            ),
            (
                TaskDeliveryStatus.PENDING_DELIVERY,
                TaskDeliveryStatus.REPAIRING,
                [
                    {"formal_result_registered": False},
                    {"completed_artifact_issue": False},
                    {"explicit_repair": False},
                ],
            ),
            (
                TaskDeliveryStatus.DELIVERED,
                TaskDeliveryStatus.REPAIRING,
                [{"completed_artifact_issue": False}, {"explicit_repair": False}],
            ),
            (
                TaskDeliveryStatus.REPAIRING,
                TaskDeliveryStatus.DELIVERED,
                [{"repair_verified": False}],
            ),
            (
                TaskDeliveryStatus.REPAIRING,
                TaskDeliveryStatus.REPAIRING,
                [{"repair_failed": False}, {"delivery_reason": None}, {"delivery_reason": ""}],
            ),
        ]
        base = {
            TaskDeliveryStatus.MEASURING: _complete_facts(),
            TaskDeliveryStatus.PENDING_PUBLISH: DeliveryFacts(
                publish_eligibility_passed=True, formal_result_registered=True
            ),
            TaskDeliveryStatus.PENDING_DELIVERY: DeliveryFacts(
                formal_result_registered=True,
                manifest_failed_artifact=True,
                delivery_failure=True,
                csv_completed=True,
                report_completed=True,
                artifact_files_verified=True,
                completed_artifact_issue=True,
                explicit_repair=True,
            ),
            TaskDeliveryStatus.DELIVERY_FAILED: DeliveryFacts(
                explicit_retry_failed=True,
                retry_failed_before_leaving=True,
                delivery_reason="retry failed before leaving delivery_failed",
            ),
            TaskDeliveryStatus.DELIVERED: DeliveryFacts(
                completed_artifact_issue=True, explicit_repair=True
            ),
            TaskDeliveryStatus.REPAIRING: DeliveryFacts(
                repair_verified=True, repair_failed=True, delivery_reason="repair verified"
            ),
        }
        for source, target, patches in cases:
            for patch in patches:
                values = dict(vars(base[source]))
                values.update(patch)
                with self.subTest(source=source.value, target=target.value, patch=patch):
                    decision = evaluate_delivery_transition(source, target, DeliveryFacts(**values))
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.to_status, source)
                    self.assertFalse(decision.status_changed)
                    self.assertIsNotNone(decision.reason_code)

    def test_every_unlisted_transition_is_rejected(self):
        allowed = {
            (source, target)
            for source, targets in TASK_DELIVERY_TRANSITIONS.items()
            for target in targets
        }
        facts = _all_true_delivery_facts()
        for source in TaskDeliveryStatus:
            for target in TaskDeliveryStatus:
                if (source, target) in allowed:
                    continue
                with self.subTest(source=source.value, target=target.value):
                    decision = evaluate_delivery_transition(source, target, facts)
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.reason_code, "invalid_transition")
                    self.assertEqual(decision.to_status, source)
                    self.assertFalse(decision.status_changed)

    def test_failed_delivery_cannot_go_to_repairing(self):
        decision = evaluate_delivery_transition(
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            _all_true_delivery_facts(),
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.to_status, TaskDeliveryStatus.DELIVERY_FAILED)
        self.assertEqual(decision.reason_code, "invalid_transition")

    def test_repairing_failure_self_loop_keeps_reason_and_never_escapes(self):
        failed = evaluate_delivery_transition(
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.REPAIRING,
            DeliveryFacts(repair_failed=True, delivery_reason="digest still mismatched"),
        )
        self.assertTrue(failed.allowed)
        self.assertEqual(failed.to_status, TaskDeliveryStatus.REPAIRING)
        self.assertEqual(failed.persisted_delivery_reason, "digest still mismatched")
        for target in (
            TaskDeliveryStatus.MEASURING,
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.DELIVERED,
        ):
            with self.subTest(target=target.value):
                decision = evaluate_delivery_transition(
                    TaskDeliveryStatus.REPAIRING,
                    target,
                    _all_true_delivery_facts(repair_verified=False, repair_failed=True),
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.to_status, TaskDeliveryStatus.REPAIRING)

    def test_repairing_to_delivered_requires_repair_verification(self):
        decision = evaluate_delivery_transition(
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
            DeliveryFacts(repair_failed=True, repair_verified=False, delivery_reason="failed"),
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.to_status, TaskDeliveryStatus.REPAIRING)

    def test_delivery_state_conflict_keeps_status_and_writes_unresolved_metadata(self):
        for current in (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERY_FAILED):
            for target in TaskDeliveryStatus:
                with self.subTest(current=current.value, target=target.value):
                    facts = _all_true_delivery_facts(manifest_fact_conflict=True)
                    decision = evaluate_delivery_transition(current, target, facts)
                    self.assertFalse(decision.allowed)
                    self.assertTrue(decision.conflict)
                    self.assertEqual(decision.from_status, current)
                    self.assertEqual(decision.to_status, current)
                    self.assertFalse(decision.status_changed)
                    self.assertEqual(decision.intent_status, "unresolved")
                    self.assertEqual(decision.intent_reason, DELIVERY_CONFLICT_REASON)
                    self.assertEqual(decision.detection_entry, DELIVERY_CONFLICT_DETECTION_ENTRY)
                    self.assertEqual(decision.handling_step, DELIVERY_CONFLICT_HANDLING_STEP)
                    self.assertTrue(decision.ledger_required)
                    self.assertIsNone(decision.persisted_delivery_reason)

    def test_publish_intent_validation_and_stage_scoped_unique_key(self):
        unresolved = PublishIntent(
            stage_task_id=_identity(stage=STAGE_CABLE_LOSS).stage_task_id,
            intent_id="intent-1",
            status=PublishIntentStatus.UNRESOLVED,
            reason=DELIVERY_CONFLICT_REASON,
            detection_entry=DELIVERY_CONFLICT_DETECTION_ENTRY,
            handling_step=DELIVERY_CONFLICT_HANDLING_STEP,
        )
        self.assertEqual(unresolved.status, PublishIntentStatus.UNRESOLVED)
        self.assertEqual(
            unresolved.unique_key,
            (unresolved.stage_task_id, "intent-1"),
        )
        pending_other_stage = PublishIntent(
            stage_task_id=_identity(stage=STAGE_AMPLIFIER).stage_task_id,
            intent_id="intent-1",
            status=PublishIntentStatus.PENDING,
        )
        self.assertNotEqual(unresolved.unique_key, pending_other_stage.unique_key)
        with self.assertRaises(ResumeContractError):
            PublishIntent(
                stage_task_id=unresolved.stage_task_id,
                intent_id="intent-2",
                status=PublishIntentStatus.UNRESOLVED,
                reason="",
                detection_entry=DELIVERY_CONFLICT_DETECTION_ENTRY,
                handling_step=DELIVERY_CONFLICT_HANDLING_STEP,
            )
        with self.assertRaises(ResumeContractError):
            PublishIntent(
                stage_task_id=unresolved.stage_task_id,
                intent_id="intent-3",
                status=PublishIntentStatus.UNRESOLVED,
                reason=DELIVERY_CONFLICT_REASON,
            )

    def test_manifest_artifact_status_naming_stays_separate(self):
        self.assertEqual(
            {item.name: item.value for item in ArtifactStatus},
            {
                "PENDING": "pending",
                "COMPLETED": "completed",
                "FAILED": "failed",
                "NOT_APPLICABLE": "not_applicable",
            },
        )
        self.assertNotIn("repairing", {item.value for item in ArtifactStatus})
        self.assertFalse(hasattr(ArtifactStatus, "REPAIRING"))
        self.assertEqual(ARTIFACT_STATUS_TRANSITIONS[ArtifactStatus.COMPLETED], frozenset())
        self.assertEqual(TaskDeliveryStatus.REPAIRING.value, "REPAIRING")
        self.assertNotIn("claimed", {item.value.lower() for item in ArtifactStatus})
        self.assertTrue(
            {item.value for item in TaskDeliveryStatus}.isdisjoint(
                {item.value for item in ArtifactStatus}
            )
        )
        self.assertTrue(
            {item.value for item in TaskDeliveryStatus}.isdisjoint(
                {item.value for item in RunStatus}
            )
        )
        self.assertTrue(
            {item.value for item in TaskDeliveryStatus}.isdisjoint(
                {item.value for item in StageStatus}
            )
        )

    def test_s12_persistence_columns_and_unique_constraint_rules_are_frozen(self):
        self.assertEqual(
            PERSISTED_STAGE_TASK_COLUMNS,
            (
                "stage_task_id",
                "run_id",
                "stage",
                "created_at",
                "measurement_type",
                "formal_result_schema_version",
                "formal_result_status",
                "delivery_status",
                "delivery_reason",
            ),
        )
        self.assertEqual(
            STAGE_TASK_UNIQUE_CONSTRAINTS,
            ("stage_task_id UNIQUE NOT NULL", "(run_id, stage) UNIQUE"),
        )
        self.assertEqual(STAGE_TASK_ID_SQL_CHECK, "stage_task_id = run_id || ':' || stage")
        self.assertIn("NOT NULL", DELIVERY_STATUS_COLUMN_RULE)
        self.assertNotIn("DEFAULT", DELIVERY_STATUS_COLUMN_RULE)
        for value in TASK_DELIVERY_STATUS_VALUES:
            self.assertIn(value, DELIVERY_STATUS_COLUMN_RULE)
        for table in (
            "stage_tasks",
            "points",
            "progress_snapshots",
            "completion_markers",
            "scan_rounds",
            "frozen_documents",
            "attempts",
            "interruptions",
            "recoveries",
            "protection_states",
            "delivery_states",
            "publish_intents",
        ):
            self.assertIn(table, TASK_SCOPED_TABLES)
            self.assertIn("stage_task_id NOT NULL", TASK_SCOPED_TABLE_RULES[table])
            self.assertIn("includes stage_task_id", TASK_SCOPED_TABLE_RULES[table])

    def test_create_request_initializes_measuring_atomically(self):
        identity = _identity()
        request = CreateResumeTaskRequest(
            identity=identity,
            grid=_grid(identity),
            created_at=_T0,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=identity.stage_task_id,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="1.0",
                    body=b'{"schema_version":1}',
                ),
                FrozenDocument(
                    stage_task_id=identity.stage_task_id,
                    kind=FrozenDocumentKind.CALIBRATION,
                    schema_version="1.0",
                    body=b'{"cable1":1.0}',
                ),
            ),
        )
        self.assertIs(request.initial_delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(request.initial_delivery_status.value, "MEASURING")


class StageTaskIdentityTests(unittest.TestCase):
    def test_stage_mapping_is_fixed(self):
        self.assertEqual(
            {
                stage: (
                    spec.measurement_type,
                    spec.formal_result_schema_version,
                )
                for stage, spec in STAGE_SPECS.items()
            },
            {
                STAGE_CABLE_LOSS: (MEASUREMENT_TYPE_CABLE_LOSS, FORMAL_RESULT_SCHEMA_CABLE_LOSS),
                STAGE_DRIVER_MAPPING: (
                    MEASUREMENT_TYPE_DRIVER_POWER_MAPPING,
                    FORMAL_RESULT_SCHEMA_DRIVER_MAPPING,
                ),
                STAGE_AMPLIFIER: (MEASUREMENT_TYPE_AMPLIFIER, FORMAL_RESULT_SCHEMA_AMPLIFIER),
            },
        )
        self.assertEqual(STAGE_SPECS[STAGE_CABLE_LOSS].formal_result_schema_version, "1.0")
        self.assertEqual(STAGE_SPECS[STAGE_DRIVER_MAPPING].formal_result_schema_version, "2.0")
        self.assertEqual(STAGE_SPECS[STAGE_AMPLIFIER].formal_result_schema_version, "1.0")
        for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER):
            self.assertEqual(validate_stage(stage), stage)

    def test_stage_task_id_is_single_ascii_colon_and_roundtrips(self):
        for run_id in ("20261222T100000Z_a1b2c3d4", "legacy-run_01"):
            for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER):
                with self.subTest(run_id=run_id, stage=stage):
                    stage_task_id = build_stage_task_id(run_id, stage)
                    self.assertEqual(stage_task_id, f"{run_id}:{stage}")
                    self.assertEqual(stage_task_id.count(":"), 1)
                    self.assertEqual(parse_stage_task_id(stage_task_id), (run_id, stage))
                    identity = StageTaskIdentity.create(run_id, stage)
                    self.assertEqual(identity.stage_task_id, stage_task_id)
                    self.assertEqual(identity.run_id, run_id)
                    self.assertEqual(identity.stage, stage)
                    self.assertEqual(
                        identity.measurement_type,
                        STAGE_SPECS[stage].measurement_type,
                    )
                    self.assertEqual(
                        identity.formal_result_schema_version,
                        STAGE_SPECS[stage].formal_result_schema_version,
                    )
                    self.assertEqual(
                        StageTaskIdentity.from_stage_task_id(stage_task_id),
                        identity,
                    )
                    self.assertEqual(identity.measurement_id_basis, stage_task_id)

    def test_invalid_run_ids_are_rejected(self):
        for run_id in (
            "",
            "a:b",
            "a b",
            " a",
            "a ",
            "..",
            "../run",
            "run/1",
            "run：1",
            "运行1",
            123,
            None,
        ):
            with self.subTest(run_id=run_id):
                with self.assertRaises((ResumeContractError, ValueError, TypeError)):
                    build_stage_task_id(run_id, STAGE_CABLE_LOSS)

    def test_invalid_stages_are_rejected(self):
        for stage in ("", "Cable_Loss", "cable loss", "unknown", None, 1):
            with self.subTest(stage=stage):
                with self.assertRaises((ResumeContractError, TypeError)):
                    build_stage_task_id("run1", stage)

    def test_invalid_stage_task_id_encodings_are_rejected(self):
        valid = build_stage_task_id("run1", STAGE_CABLE_LOSS)
        invalid = (
            "",
            "run1",
            f"{valid}:extra",
            "run1：cable_loss",
            "run1:Cable_Loss",
            " run1:cable_loss",
            "run1:cable_loss ",
            ":cable_loss",
            "run1:",
            None,
            123,
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises((ResumeContractError, TypeError)):
                    parse_stage_task_id(value)
        self.assertEqual(parse_stage_task_id("RUN1:cable_loss"), ("RUN1", "cable_loss"))
        self.assertNotEqual(
            build_stage_task_id("RUN1", STAGE_CABLE_LOSS),
            build_stage_task_id("run1", STAGE_CABLE_LOSS),
            "stage_task_id 不做大小写折叠",
        )

    def test_identity_constructor_rejects_mismatched_columns(self):
        identity = _identity()
        with self.assertRaises(ResumeContractError):
            StageTaskIdentity(
                stage_task_id=build_stage_task_id(identity.run_id, STAGE_AMPLIFIER),
                run_id=identity.run_id,
                stage=identity.stage,
                measurement_type=identity.measurement_type,
                formal_result_schema_version=identity.formal_result_schema_version,
            )
        with self.assertRaises(ResumeContractError):
            StageTaskIdentity(
                stage_task_id=identity.stage_task_id,
                run_id=identity.run_id,
                stage=identity.stage,
                measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
                formal_result_schema_version=identity.formal_result_schema_version,
            )
        with self.assertRaises(ResumeContractError):
            StageTaskIdentity(
                stage_task_id=identity.stage_task_id,
                run_id=identity.run_id,
                stage=identity.stage,
                measurement_type=identity.measurement_type,
                formal_result_schema_version="2.0",
            )

    def test_same_run_multiple_stages_have_independent_identity_status_and_intent(self):
        run_id = "20261222T100000Z_a1b2c3d4"
        identities = {
            stage: StageTaskIdentity.create(run_id, stage)
            for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER)
        }
        self.assertEqual(len({item.stage_task_id for item in identities.values()}), 3)
        self.assertEqual(len({item.measurement_type for item in identities.values()}), 3)
        self.assertEqual(
            [item.formal_result_schema_version for item in identities.values()],
            ["1.0", "2.0", "1.0"],
        )
        keys = {
            PublishIntent(
                stage_task_id=item.stage_task_id,
                intent_id="intent-1",
                status=PublishIntentStatus.PENDING,
            ).unique_key
            for item in identities.values()
        }
        self.assertEqual(len(keys), 3)
        decision = evaluate_delivery_transition(
            TaskDeliveryStatus.MEASURING,
            TaskDeliveryStatus.PENDING_PUBLISH,
            _complete_facts(),
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.to_status, TaskDeliveryStatus.PENDING_PUBLISH)
        rounds = {
            stage: ScanRound(
                stage_task_id=item.stage_task_id,
                scan_round=1,
                status=ScanRoundStatus.COMPLETED,
                started_at=_T0,
                ended_at=_T1,
            )
            for stage, item in identities.items()
        }
        self.assertEqual(len({round_.stage_task_id for round_ in rounds.values()}), 3)
        with self.assertRaises(ResumeContractError):
            select_formal_result_round(
                tuple(rounds.values()), stage_task_id=identities[STAGE_CABLE_LOSS].stage_task_id
            )


class PointIdentityAndProgressTests(unittest.TestCase):
    def test_point_identity_requires_type_specific_coordinate(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        driver = _identity(stage=STAGE_DRIVER_MAPPING)
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        self.assertEqual(_point(cable, path="path2").path, "path2")
        self.assertEqual(_point(driver, target=12.0).target_input_dbm, 12.0)
        self.assertEqual(_point(amplifier, power=5.0).power_dbm, 5.0)

        invalid = [
            dict(
                stage_task_id=cable.stage_task_id,
                measurement_type=cable.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                path=None,
            ),
            dict(
                stage_task_id=cable.stage_task_id,
                measurement_type=cable.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                path="path3",
            ),
            dict(
                stage_task_id=cable.stage_task_id,
                measurement_type=cable.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                path="path1",
                target_input_dbm=10.0,
            ),
            dict(
                stage_task_id=driver.stage_task_id,
                measurement_type=driver.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
            ),
            dict(
                stage_task_id=driver.stage_task_id,
                measurement_type=driver.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                target_input_dbm=10.0,
                power_dbm=20.0,
            ),
            dict(
                stage_task_id=amplifier.stage_task_id,
                measurement_type=amplifier.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
            ),
            dict(
                stage_task_id=amplifier.stage_task_id,
                measurement_type=amplifier.measurement_type,
                scan_round=1,
                frequency_ghz=float("nan"),
                power_dbm=20.0,
            ),
            dict(
                stage_task_id=amplifier.stage_task_id,
                measurement_type=amplifier.measurement_type,
                scan_round=0,
                frequency_ghz=2.4,
                power_dbm=20.0,
            ),
            dict(
                stage_task_id=amplifier.stage_task_id,
                measurement_type=driver.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                power_dbm=20.0,
            ),
        ]
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((ResumeContractError, TypeError)):
                    LogicalPointIdentity(**kwargs)

    def test_point_identity_is_stable_across_retries_and_depends_on_round(self):
        identity = _identity(stage=STAGE_AMPLIFIER)
        first = _point(identity, scan_round=1, frequency=2.4, power=20.0)
        retry = _point(identity, scan_round=1, frequency=2.4, power=20.0)
        next_round = _point(identity, scan_round=2, frequency=2.4, power=20.0)
        self.assertEqual(first, retry)
        self.assertEqual(first.logical_key, retry.logical_key)
        self.assertNotEqual(first, next_round)
        self.assertNotEqual(first.logical_key, next_round.logical_key)
        field_names = {item.name for item in fields(LogicalPointIdentity)}
        self.assertNotIn("callback_index", field_names)
        self.assertNotIn("sequence", field_names)
        self.assertEqual(first.logical_key[0], identity.stage_task_id)
        self.assertEqual(first.logical_key[1], identity.measurement_type)
        self.assertEqual(first.logical_key[2], 1)

    def test_committed_point_counts_only_valid_and_complete(self):
        point = _point(_identity())
        counted = CommittedPoint(point=point, values={"loss_db": 1.5}, valid=True, complete=True)
        incomplete = CommittedPoint(point=point, values={"loss_db": 1.5}, valid=True, complete=False)
        invalid = CommittedPoint(point=point, values={"loss_db": 1.5}, valid=False, complete=True)
        self.assertTrue(counted.is_counted_valid_point)
        self.assertFalse(incomplete.is_counted_valid_point)
        self.assertFalse(invalid.is_counted_valid_point)
        with self.assertRaises(TypeError):
            counted.values["loss_db"] = 2.0
        with self.assertRaises((ResumeContractError, TypeError)):
            CommittedPoint(point=point, values=[("loss_db", 1.5)], valid=True, complete=True)

    def test_committed_point_requires_measured_values_even_with_true_flags(self):
        point = _point(_identity())
        empty = CommittedPoint(point=point, values={}, valid=True, complete=True)
        nulls = CommittedPoint(
            point=point, values={"raw": None, "loss_db": None}, valid=True, complete=True
        )
        zero = CommittedPoint(point=point, values={"raw": 0.0}, valid=True, complete=True)
        zero_with_missing = CommittedPoint(
            point=point, values={"raw": 0, "aux": None}, valid=True, complete=True
        )
        diagnostic = CommittedPoint(point=point, values={}, valid=False, complete=False)
        self.assertFalse(empty.has_measured_values)
        self.assertFalse(empty.is_counted_valid_point)
        self.assertFalse(nulls.has_measured_values)
        self.assertFalse(nulls.is_counted_valid_point)
        self.assertTrue(zero.has_measured_values)
        self.assertTrue(zero.is_counted_valid_point)
        self.assertTrue(zero_with_missing.is_counted_valid_point)
        self.assertFalse(diagnostic.has_measured_values)
        self.assertFalse(diagnostic.is_counted_valid_point)

    def test_driver_raw_point_identity_is_independent_and_not_counted(self):
        driver = _identity(stage=STAGE_DRIVER_MAPPING)
        raw = _raw_point(driver, frequency=2.4, source_power_dbm=9.0)
        retry = _raw_point(driver, frequency=2.4, source_power_dbm=9.0)
        other_source = _raw_point(driver, frequency=2.4, source_power_dbm=12.0)
        target = _point(driver, frequency=2.4, target=10.0)
        self.assertEqual(raw, retry)
        self.assertEqual(raw.logical_key, retry.logical_key)
        self.assertNotEqual(raw, other_source)
        self.assertNotEqual(raw.logical_key, other_source.logical_key)
        self.assertNotEqual(raw.logical_key, target.logical_key)
        self.assertEqual(raw.kind, POINT_KIND_DRIVER_RAW)
        self.assertEqual(raw.source_power_dbm, 9.0)
        self.assertEqual(target.kind, POINT_KIND_TARGET)
        self.assertIsNone(target.source_power_dbm)

        grid = PlannedMeasurementGrid(
            stage_task_id=driver.stage_task_id,
            stage=STAGE_DRIVER_MAPPING,
            frequencies=(2.4, 2.5),
            target_inputs_dbm=(10.0, 12.0),
        )
        self.assertTrue(grid.contains_point(raw), "raw 源功率可以不在目标输入网格内")
        self.assertFalse(
            grid.contains_point(_raw_point(driver, frequency=9.9)),
            "raw 频点仍必须在冻结频率内",
        )
        counted = CommittedPoint(
            point=raw, values={"raw_dbm": 0.0}, valid=True, complete=True
        )
        self.assertTrue(counted.has_measured_values)
        self.assertTrue(counted.is_valid_measured_point)
        self.assertFalse(counted.is_counted_valid_point, "raw 永远不计入目标进度")
        self.assertFalse(
            CommittedPoint(
                point=raw, values={}, valid=True, complete=True
            ).is_valid_measured_point
        )

        cable = _identity(stage=STAGE_CABLE_LOSS)
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        invalid = (
            dict(
                stage_task_id=cable.stage_task_id,
                measurement_type=cable.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                kind=POINT_KIND_DRIVER_RAW,
                source_power_dbm=9.0,
            ),
            dict(
                stage_task_id=amplifier.stage_task_id,
                measurement_type=amplifier.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                kind=POINT_KIND_DRIVER_RAW,
                source_power_dbm=9.0,
            ),
            dict(
                stage_task_id=driver.stage_task_id,
                measurement_type=driver.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                kind=POINT_KIND_DRIVER_RAW,
            ),
            dict(
                stage_task_id=driver.stage_task_id,
                measurement_type=driver.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                kind=POINT_KIND_DRIVER_RAW,
                source_power_dbm=9.0,
                target_input_dbm=10.0,
            ),
            dict(
                stage_task_id=driver.stage_task_id,
                measurement_type=driver.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                target_input_dbm=10.0,
                source_power_dbm=9.0,
            ),
            dict(
                stage_task_id=driver.stage_task_id,
                measurement_type=driver.measurement_type,
                scan_round=1,
                frequency_ghz=2.4,
                target_input_dbm=10.0,
                kind="unknown",
            ),
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((ResumeContractError, TypeError)):
                    LogicalPointIdentity(**kwargs)

    def test_amplifier_early_stop_requires_every_frequency_validly_closed(self):
        identity = _identity(stage=STAGE_AMPLIFIER)
        grid = PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=STAGE_AMPLIFIER,
            frequencies=(2.4, 2.5),
            power_points_dbm=(10.0, 20.0, 30.0, 40.0, 50.0),
        )
        markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4, 2.5),
        )
        completed_round = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            started_at=_T0,
            ended_at=_T1,
        )
        # 2.4 全 5 点闭合；2.5 前 3 点增益 20、第 4 点降到 16（压缩 4 dB >= 目标 3 dB）早停。
        early_points = tuple(
            _amp_committed(identity, frequency=2.4, power=p)
            for p in (10.0, 20.0, 30.0, 40.0, 50.0)
        ) + tuple(
            _amp_committed(
                identity,
                frequency=2.5,
                power=p,
                gain=g,
                compression_db=3.0,
                compression_reached=(g == 16.0),
            )
            for p, g in ((10.0, 20.0), (20.0, 20.0), (30.0, 20.0), (40.0, 16.0))
        )

        def assess(points=early_points, round_markers=(markers,), rnds=(completed_round,), protection=None):
            from domain.resume.models import amplifier_progress_summary

            if points is None:
                committed, closed_freqs = 0, ()
            else:
                union, closed = amplifier_progress_summary(
                    rnds, points, grid, markers_by_round={m.scan_round: m for m in round_markers}, require_markers=True
                )
                committed, closed_freqs = len(union), closed
            # progress.markers 必须等于传入的 markers；跨轮时 markers_by_round 独立核验
            round_one_markers = next(
                (m for m in round_markers if m.scan_round == 1), markers
            )
            progress = ProgressSnapshot(
                stage_task_id=identity.stage_task_id,
                scan_round=1,
                planned_points_total=grid.planned_points_total,
                committed_valid_points=committed,
                markers=round_one_markers,
                valid_frequencies=closed_freqs,
            )
            return evaluate_measurement_completion(
                markers=round_one_markers,
                grid=grid,
                progress=progress,
                rounds=rnds,
                protection=protection,
                points=points,
                amplifier_round_markers=round_markers,
            )

        early_stop = assess()
        self.assertTrue(early_stop.valid_points_complete)
        self.assertTrue(early_stop.measurement_complete)
        self.assertEqual(early_stop.reasons, ())

        # 2.5 未满 3 点（2 点）却强行闭合轮次与标记：不闭合
        two_point_round2 = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=2,
            status=ScanRoundStatus.COMPLETED,
            started_at=_T1,
            ended_at=_T2,
        )
        only_two = tuple(
            _amp_committed(identity, scan_round=2, frequency=2.5, power=p)
            for p in (10.0, 20.0)
        )
        fake_markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=2,
            completed_frequencies=(2.5,),
        )
        two_pt_assessment = assess(
            points=early_points[:5] + only_two,
            round_markers=(markers, fake_markers),
            rnds=(completed_round, two_point_round2),
        )
        self.assertFalse(two_pt_assessment.measurement_complete)

        # 不传持久 points：不信任 flags/markers，不判完成
        no_points = evaluate_measurement_completion(
            markers=markers,
            grid=grid,
            progress=ProgressSnapshot(
                stage_task_id=identity.stage_task_id,
                scan_round=1,
                planned_points_total=10,
                committed_valid_points=9,
                markers=markers,
                valid_frequencies=(2.4, 2.5),
            ),
            rounds=(completed_round,),
        )
        self.assertFalse(no_points.measurement_complete)

        # 持久 completion_markers 缺少 2.5 闭合标记：即使轮次 COMPLETED 也不闭合
        partial_markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
        )
        unclosed = assess(round_markers=(partial_markers,))
        self.assertFalse(unclosed.measurement_complete)
        self.assertFalse(unclosed.grid_complete)

        protected = assess(
            protection=ProtectionRecord(
                stage_task_id=identity.stage_task_id,
                triggered=True,
                active=True,
                trigger_reason="input power protection",
                triggered_round=1,
                triggered_point=_point(identity, frequency=2.4, power=30.0),
            ),
        )
        self.assertFalse(protected.protection_cleared)
        self.assertFalse(protected.measurement_complete)
        self.assertIn("protection_not_cleared", protected.reasons)

    def test_completion_markers_validate_and_measure_grid_completion(self):
        for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER):
            with self.subTest(stage=stage):
                identity = _identity(stage=stage)
                grid = _grid(identity)
                complete = _complete_markers(identity)
                self.assertTrue(complete.is_grid_complete(grid))
                self.assertEqual(complete.scan_round, 1)
        cable = _identity(stage=STAGE_CABLE_LOSS)
        partial = CompletionMarkers(
            stage_task_id=cable.stage_task_id,
            scan_round=1,
            completed_paths=("path1",),
            completed_path_frequencies=(("path1", 2.4), ("path1", 2.5), ("path2", 2.4)),
        )
        self.assertFalse(partial.is_grid_complete(_grid(cable)))
        self.assertTrue(partial.is_path_completed("path1"))
        self.assertFalse(partial.is_path_completed("path2"))
        driver = _identity(stage=STAGE_DRIVER_MAPPING)
        missing_target = CompletionMarkers(
            stage_task_id=driver.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4, 2.5),
            completed_target_points=((2.4, 10.0), (2.4, 12.0), (2.5, 10.0)),
        )
        self.assertFalse(missing_target.is_grid_complete(_grid(driver)))
        with self.assertRaises(ResumeContractError):
            CompletionMarkers(
                stage_task_id=cable.stage_task_id,
                scan_round=1,
                completed_frequencies=(2.4,),
            )
        with self.assertRaises(ResumeContractError):
            CompletionMarkers(
                stage_task_id=_identity(stage=STAGE_AMPLIFIER).stage_task_id,
                scan_round=1,
                completed_paths=("path1",),
            )

    def test_progress_snapshot_tracks_valid_points_and_last_successful_position(self):
        identity = _identity(stage=STAGE_AMPLIFIER)
        markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
        )
        point = _point(identity, scan_round=1, frequency=2.4, power=20.0)
        position = RecoveryPosition(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            point=point,
            valid_points=1,
        )
        snapshot = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            planned_points_total=4,
            committed_valid_points=1,
            markers=markers,
            last_committed=position,
        )
        self.assertEqual(snapshot.last_committed, position)
        self.assertFalse(snapshot.all_planned_points_valid)
        with self.assertRaises(ResumeContractError):
            ProgressSnapshot(
                stage_task_id=identity.stage_task_id,
                scan_round=1,
                planned_points_total=1,
                committed_valid_points=2,
                markers=markers,
            )
        with self.assertRaises(ResumeContractError):
            ProgressSnapshot(
                stage_task_id=identity.stage_task_id,
                scan_round=2,
                planned_points_total=4,
                committed_valid_points=1,
                markers=markers,
            )

    def test_measurement_completion_distinguishes_publishable_from_delivered(self):
        identity = _identity(stage=STAGE_DRIVER_MAPPING)
        grid = _grid(identity)
        markers = _complete_markers(identity)
        point = _point(identity, scan_round=1, frequency=2.4, target=10.0)
        progress = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            planned_points_total=4,
            committed_valid_points=4,
            markers=markers,
            last_committed=RecoveryPosition(
                stage_task_id=identity.stage_task_id,
                scan_round=1,
                point=point,
                valid_points=4,
            ),
        )
        completed_round = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            started_at=_T0,
            ended_at=_T1,
        )
        driver_points = _driver_committed_points(identity)
        assessment = evaluate_measurement_completion(
            markers=markers,
            grid=grid,
            progress=progress,
            rounds=(completed_round,),
            protection=None,
            points=driver_points,
        )
        self.assertTrue(assessment.measurement_complete)
        self.assertEqual(assessment.reasons, ())
        delivery_facts = assessment.as_delivery_facts()
        transition = evaluate_delivery_transition(
            TaskDeliveryStatus.MEASURING,
            TaskDeliveryStatus.PENDING_PUBLISH,
            delivery_facts,
        )
        self.assertTrue(transition.allowed)
        self.assertEqual(transition.to_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertNotEqual(
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.DELIVERED,
            "测量完成/可发布必须与阶段任务最终交付完成区分",
        )

        cases = {
            "valid_points_incomplete": dict(
                points=_driver_committed_points(identity, include_raw=False)
            ),
            "grid_incomplete": dict(
                markers=CompletionMarkers(
                    stage_task_id=identity.stage_task_id,
                    scan_round=1,
                    completed_frequencies=(2.4,),
                    completed_target_points=((2.4, 10.0), (2.4, 12.0)),
                ),
                points=_driver_committed_points(
                    identity, target_frequencies=(2.4,)
                ),
            ),
            "no_complete_valid_round": dict(rounds=()),
            "protection_not_cleared": dict(
                protection=ProtectionRecord(
                    stage_task_id=identity.stage_task_id,
                    triggered=True,
                    active=True,
                    trigger_reason="input power protection",
                    triggered_round=1,
                    triggered_point=_point(identity, scan_round=1, frequency=2.5, target=10.0),
                )
            ),
        }
        for reason, override in cases.items():
            with self.subTest(reason=reason):
                values = {
                    "markers": markers,
                    "grid": grid,
                    "progress": progress,
                    "rounds": (completed_round,),
                    "protection": None,
                    "points": driver_points,
                }
                values.update(override)
                if reason == "grid_incomplete":
                    values["progress"] = ProgressSnapshot(
                        stage_task_id=identity.stage_task_id,
                        scan_round=1,
                        planned_points_total=4,
                        committed_valid_points=4,
                        markers=values["markers"],
                    )
                failed = evaluate_measurement_completion(**values)
                self.assertFalse(failed.measurement_complete)
                self.assertIn(reason, failed.reasons)
                blocked = evaluate_delivery_transition(
                    TaskDeliveryStatus.MEASURING,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                    failed.as_delivery_facts(),
                )
                self.assertFalse(blocked.allowed)

    def test_driver_mapping_cross_frequency_round_completion_and_rejections(self):
        identity = _identity(stage=STAGE_DRIVER_MAPPING)
        grid = _grid(identity)

        def round_for(
            number: int,
            status: ScanRoundStatus = ScanRoundStatus.COMPLETED,
            *,
            protected: bool = False,
        ) -> ScanRound:
            return ScanRound(
                stage_task_id=identity.stage_task_id,
                scan_round=number,
                status=status,
                started_at=_T0,
                ended_at=(
                    None if status is ScanRoundStatus.IN_PROGRESS else _T2
                ),
                protection_triggered=protected,
            )

        def point_for(
            frequency: float,
            *,
            scan_round: int,
            target: float | None = None,
            raw: bool = False,
        ) -> CommittedPoint:
            if raw:
                raw_identity = _raw_point(
                    identity,
                    scan_round=scan_round,
                    frequency=frequency,
                    source_power_dbm=(10.0 if target is None else target - 1.0),
                )
                raw_source = raw_identity.source_power_dbm
                raw_output = 10.0 if target is None else target
                return CommittedPoint(
                    point=raw_identity,
                    values={
                        "source_power_dbm": raw_source,
                        "driver_output_power_dbm": raw_output,
                        "gain_db": raw_output - raw_source,
                        "analyzer_raw_dbm": raw_source - 9.0,
                    },
                    valid=True,
                    complete=True,
                )
            return CommittedPoint(
                point=_point(
                    identity,
                    scan_round=scan_round,
                    frequency=frequency,
                    target=target,
                ),
                values={
                    "target_input_power_dbm": target,
                    "source_power_dbm": target - 1.0,
                    "driver_output_power_dbm": target,
                    "gain_db": 1.0,
                },
                valid=True,
                complete=True,
            )

        def full_points(
            frequency: float,
            *,
            scan_round: int,
            targets: tuple[float, ...] = (10.0, 12.0),
            include_raw: bool = True,
            include_targets: bool = True,
        ) -> list[CommittedPoint]:
            items: list[CommittedPoint] = []
            if include_raw:
                items.extend(
                    point_for(
                        frequency,
                        scan_round=scan_round,
                        target=target,
                        raw=True,
                    )
                    for target in targets
                )
            if include_targets:
                items.extend(
                    point_for(frequency, scan_round=scan_round, target=target)
                    for target in targets
                )
            return items

        round1 = round_for(1)
        round1_in_progress = round_for(1, ScanRoundStatus.IN_PROGRESS)
        round2 = round_for(2)
        cross_points = tuple(
            full_points(2.4, scan_round=1)
            + full_points(2.5, scan_round=2)
        )
        current_markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=2,
            completed_frequencies=(2.5,),
            completed_target_points=((2.5, 10.0), (2.5, 12.0)),
        )
        current_progress = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=2,
            planned_points_total=4,
            committed_valid_points=2,
            markers=current_markers,
        )
        # 当前轮进度概览保持真实（2/4，仅 2.5 完成），不复制旧轮点或伪造全计划；
        # 跨频点完成判据仍基于逐频点最新轮次/点事实允许整体完成。
        selected = select_driver_mapping_formal_rounds(
            (round1, round2), cross_points, grid
        )
        self.assertEqual(selected, {2.4: round1, 2.5: round2})
        self.assertEqual(
            select_formal_result_round(
                (round1, round2), stage_task_id=identity.stage_task_id
            ),
            round2,
        )
        assessment = evaluate_measurement_completion(
            markers=current_markers,
            grid=grid,
            progress=current_progress,
            rounds=(round1, round2),
            points=cross_points,
        )
        self.assertTrue(assessment.measurement_complete)
        self.assertEqual(assessment.reasons, ())
        self.assertFalse(current_progress.all_planned_points_valid)
        self.assertFalse(current_markers.is_grid_complete(grid))
        self.assertTrue(
            evaluate_delivery_transition(
                TaskDeliveryStatus.MEASURING,
                TaskDeliveryStatus.PENDING_PUBLISH,
                assessment.as_delivery_facts(),
            ).allowed
        )

        # 拒绝：任一频点最新轮未完成（即使其它频点最新轮已完成）、缺频点、目标不齐、
        # 只有 raw、保护中止轮、无完成轮、旧完整轮遇到更高未完成/保护轮与跨轮拼点。
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1_in_progress, round2), cross_points, grid
            )
        in_progress_assessment = evaluate_measurement_completion(
            markers=current_markers,
            grid=grid,
            progress=current_progress,
            rounds=(round1_in_progress, round2),
            points=cross_points,
        )
        self.assertFalse(in_progress_assessment.measurement_complete)
        self.assertFalse(in_progress_assessment.complete_valid_round_exists)
        self.assertIn("no_complete_valid_round", in_progress_assessment.reasons)
        self.assertFalse(
            evaluate_delivery_transition(
                TaskDeliveryStatus.MEASURING,
                TaskDeliveryStatus.PENDING_PUBLISH,
                in_progress_assessment.as_delivery_facts(),
            ).allowed
        )
        missing_frequency = tuple(full_points(2.4, scan_round=2))
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1, round2), missing_frequency, grid
            )
        missing_target = tuple(
            full_points(2.4, scan_round=1, targets=(10.0,))
            + full_points(2.5, scan_round=2)
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1, round2), missing_target, grid
            )
        raw_only = tuple(
            full_points(2.4, scan_round=2, include_targets=False)
            + full_points(2.5, scan_round=2, include_targets=False)
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1, round2), raw_only, grid
            )
        protected_round = round_for(
            3, ScanRoundStatus.PROTECTION_ABORTED, protected=True
        )
        protected_points = tuple(
            full_points(2.4, scan_round=3)
            + full_points(2.5, scan_round=3)
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (protected_round,), protected_points, grid
            )
        # 仅非保护进行中/未完成轮（全目标点齐）也因无完成轮拒绝。
        in_progress_points = tuple(
            full_points(2.4, scan_round=1)
            + full_points(2.5, scan_round=1)
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1_in_progress,), in_progress_points, grid
            )
        # 即使旧完成轮保留了另一个频点的事实，最新贡献轮仍未完成时整体仍拒绝。
        mixed_status_points = tuple(
            full_points(2.4, scan_round=2)
            + full_points(2.5, scan_round=1)
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round_for(1), round_for(2, ScanRoundStatus.IN_PROGRESS)),
                mixed_status_points,
                grid,
            )
        # 每频点最新轮未完成时即使该频点旧轮完整也不得回退。
        old_complete = tuple(
            full_points(2.4, scan_round=1)
            + full_points(2.5, scan_round=1)
        )
        newest_f1_incomplete = tuple(
            full_points(2.4, scan_round=2)
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1, round_for(2, ScanRoundStatus.IN_PROGRESS)),
                old_complete + newest_f1_incomplete,
                grid,
            )
        # 保护中止的更高轮带了该频点有效点时，也不得回退到旧完整轮。
        protected_higher_points = tuple(
            old_complete + protected_points
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1, protected_round), protected_higher_points, grid
            )
        protected_higher_assessment = evaluate_measurement_completion(
            markers=current_markers,
            grid=grid,
            progress=current_progress,
            rounds=(round1, protected_round),
            points=protected_higher_points,
        )
        self.assertFalse(protected_higher_assessment.measurement_complete)
        self.assertIn("no_complete_valid_round", protected_higher_assessment.reasons)
        # 跨轮凑点：旧轮只有 raw，新完整轮只有 target（缺同轮 raw）必须拒绝，
        # 不得回退/拼接旧轮 raw。
        mixed_points = tuple(
            [point_for(2.4, scan_round=1, raw=True)]
            + [point_for(2.5, scan_round=1, raw=True)]
            + [
                point_for(2.4, scan_round=2, target=target)
                for target in (10.0, 12.0)
            ]
            + [
                point_for(2.5, scan_round=2, target=target)
                for target in (10.0, 12.0)
            ]
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round1, round2), mixed_points, grid
            )
        # 旧完整轮存在但当前新轮只有 target 无 raw 时，不得回退旧完整轮拼接。
        new_targets_only = tuple(
            point_for(2.4, scan_round=2, target=target)
            for target in (10.0, 12.0)
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                (round2, round1),
                old_complete + new_targets_only,
                grid,
            )
        # 同频点旧完整轮 1、新完整轮 2 同时存在时只选最新完成轮 2；保护中止轮 3
        # 若带点则拒绝整体完成，不得把旧完整轮当作正式结果来源。
        rounds_three = (round1, round2, protected_round)
        points_three = (
            old_complete
            + tuple(full_points(2.4, scan_round=2))
            + tuple(full_points(2.5, scan_round=2))
            + protected_points
        )
        with self.assertRaises(ResumeContractError):
            select_driver_mapping_formal_rounds(
                rounds_three, points_three, grid
            )
        latest_selected = select_driver_mapping_formal_rounds(
            (round1, round2),
            tuple(
                old_complete
                + tuple(full_points(2.4, scan_round=2))
                + tuple(full_points(2.5, scan_round=2))
            ),
            grid,
        )
        self.assertEqual(
            {freq: item.scan_round for freq, item in latest_selected.items()},
            {2.4: 2, 2.5: 2},
        )
        self.assertEqual(
            select_formal_result_round(
                (round1, round2), stage_task_id=identity.stage_task_id
            ).scan_round,
            2,
        )

        # S2.4 起主功放与驱放一样允许多个完成非保护轮并选最新；线损仍保持唯一完成轮。
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        amplifier_rounds = tuple(
            ScanRound(
                stage_task_id=amplifier.stage_task_id,
                scan_round=number,
                status=ScanRoundStatus.COMPLETED,
                started_at=_T0,
                ended_at=_T2,
            )
            for number in (1, 2)
        )
        self.assertEqual(
            select_formal_result_round(
                amplifier_rounds, stage_task_id=amplifier.stage_task_id
            ).scan_round,
            2,
        )
        cable = _identity(stage=STAGE_CABLE_LOSS)
        with self.assertRaises(ResumeContractError):
            select_formal_result_round(
                tuple(
                    ScanRound(
                        stage_task_id=cable.stage_task_id,
                        scan_round=item.scan_round,
                        status=item.status,
                        started_at=item.started_at,
                        ended_at=item.ended_at,
                    )
                    for item in amplifier_rounds
                ),
                stage_task_id=cable.stage_task_id,
            )

    def test_scan_round_history_and_formal_round_selection(self):
        identity = _identity(stage=STAGE_AMPLIFIER)
        interrupted = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.INTERRUPTED,
            started_at=_T0,
            ended_at=None,
        )
        protected = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=2,
            status=ScanRoundStatus.PROTECTION_ABORTED,
            started_at=_T1,
            ended_at=_T2,
            protection_triggered=True,
        )
        completed = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=3,
            status=ScanRoundStatus.COMPLETED,
            started_at=_T2,
            ended_at=_T3,
        )
        self.assertEqual(select_formal_result_round((interrupted, protected, completed), stage_task_id=identity.stage_task_id), completed)
        self.assertFalse(interrupted.is_valid_completed)
        self.assertFalse(protected.is_valid_completed)
        self.assertTrue(completed.read_only_viewable)
        self.assertTrue(protected.read_only_viewable)
        self.assertEqual(
            sorted((r.scan_round for r in (interrupted, protected, completed))),
            [1, 2, 3],
        )
        with self.assertRaises(ResumeContractError):
            ScanRound(
                stage_task_id=identity.stage_task_id,
                scan_round=4,
                status=ScanRoundStatus.COMPLETED,
                started_at=_T0,
                ended_at=_T1,
                protection_triggered=True,
            )
        with self.assertRaises(ResumeContractError):
            ScanRound(
                stage_task_id=identity.stage_task_id,
                scan_round=4,
                status=ScanRoundStatus.COMPLETED,
                started_at=_T0,
                ended_at=None,
            )
        with self.assertRaises(ResumeContractError):
            select_formal_result_round((interrupted, protected), stage_task_id=identity.stage_task_id)
        # 主功放 S2.4 允许多个有效完成轮，代表轮取 scan_round 最大者；线损仍拒绝多轮
        later = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=4,
            status=ScanRoundStatus.COMPLETED,
            started_at=_T3,
            ended_at=_T3,
        )
        self.assertEqual(
            select_formal_result_round((completed, later), stage_task_id=identity.stage_task_id),
            later,
        )
        cable_id = _identity(stage=STAGE_CABLE_LOSS)
        cable_rounds = tuple(
            ScanRound(
                stage_task_id=cable_id.stage_task_id,
                scan_round=r.scan_round,
                status=r.status,
                started_at=r.started_at,
                ended_at=r.ended_at,
            )
            for r in (completed, later)
        )
        with self.assertRaises(ResumeContractError):
            select_formal_result_round(cable_rounds, stage_task_id=cable_id.stage_task_id)

    def test_resume_start_for_three_types_skips_completed_and_rewinds_power_grid(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        cable_markers = CompletionMarkers(
            stage_task_id=cable.stage_task_id,
            scan_round=1,
            completed_paths=("path1",),
            completed_path_frequencies=(
                ("path1", 2.4),
                ("path1", 2.5),
                ("path2", 2.4),
            ),
        )
        start = determine_resume_start(
            cable.stage_task_id,
            _grid(cable),
            cable_markers,
            next_scan_round=2,
        )
        self.assertEqual((start.path, start.frequency_ghz), ("path2", 2.5))
        self.assertEqual(start.scan_round, 2)
        self.assertEqual(start.reason, "next_incomplete_path_frequency")
        self.assertEqual(start.to_point_identity().path, "path2")

        driver = _identity(stage=STAGE_DRIVER_MAPPING)
        driver_markers = CompletionMarkers(
            stage_task_id=driver.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
            completed_target_points=((2.4, 10.0), (2.4, 12.0)),
        )
        driver_start = determine_resume_start(
            driver.stage_task_id,
            _grid(driver),
            driver_markers,
            next_scan_round=2,
        )
        self.assertEqual(driver_start.frequency_ghz, 2.5)
        self.assertEqual(driver_start.target_input_dbm, 10.0)
        self.assertEqual(driver_start.reason, "unfinished_frequency_group")

        amplifier = _identity(stage=STAGE_AMPLIFIER)
        amp_markers = CompletionMarkers(
            stage_task_id=amplifier.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
        )
        amp_start = determine_resume_start(
            amplifier.stage_task_id,
            _grid(amplifier),
            amp_markers,
            next_scan_round=2,
        )
        self.assertEqual(amp_start.frequency_ghz, 2.5)
        self.assertEqual(amp_start.power_dbm, 10.0, "中断频点必须从首个计划功率点重扫")
        self.assertEqual(amp_start.reason, "unfinished_frequency")

        done = determine_resume_start(
            cable.stage_task_id,
            _grid(cable),
            _complete_markers(cable),
            next_scan_round=2,
        )
        self.assertIsNone(done)

    def test_protection_forces_rescan_from_triggered_frequency_start(self):
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        triggered = _point(amplifier, scan_round=1, frequency=2.5, power=20.0)
        active = ProtectionRecord(
            stage_task_id=amplifier.stage_task_id,
            triggered=True,
            active=True,
            trigger_reason="input power protection",
            triggered_round=1,
            triggered_point=triggered,
        )
        self.assertTrue(active.blocks_resume)
        with self.assertRaises(ResumeContractError):
            determine_resume_start(
                amplifier.stage_task_id,
                _grid(amplifier),
                CompletionMarkers(
                    stage_task_id=amplifier.stage_task_id,
                    scan_round=1,
                    completed_frequencies=(2.4,),
                ),
                next_scan_round=2,
                protection=active,
            )
        cleared = ProtectionRecord(
            stage_task_id=amplifier.stage_task_id,
            triggered=True,
            active=False,
            operator_cleared=True,
            trigger_reason="input power protection",
            triggered_round=1,
            triggered_point=triggered,
            cleared_at=_T2,
        )
        self.assertFalse(cleared.blocks_resume)
        rescan = determine_resume_start(
            amplifier.stage_task_id,
            _grid(amplifier),
            CompletionMarkers(
                stage_task_id=amplifier.stage_task_id,
                scan_round=1,
                completed_frequencies=(2.4,),
            ),
            next_scan_round=2,
            protection=cleared,
        )
        self.assertEqual(rescan.frequency_ghz, 2.5)
        self.assertEqual(rescan.power_dbm, 10.0, "保护后必须从触发频点首个功率点重扫")
        self.assertEqual(rescan.reason, "protection_rescan")
        with self.assertRaises(ResumeContractError):
            ProtectionRecord(
                stage_task_id=amplifier.stage_task_id,
                triggered=True,
                active=True,
                operator_cleared=True,
                trigger_reason="input power protection",
                triggered_round=1,
                triggered_point=triggered,
            )

    def test_attempt_interruption_and_recovery_history_rules(self):
        identity = _identity()
        point = _point(identity, scan_round=1, frequency=2.5)
        position = RecoveryPosition(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            point=point,
            valid_points=3,
        )
        abnormal = InterruptionRecord(
            stage_task_id=identity.stage_task_id,
            attempt_id=1,
            started_at=_T0,
            interrupted_at=None,
            time_known=False,
            reason_known=False,
            kind=None,
            abnormal=True,
            recovery_position=position,
        )
        self.assertFalse(abnormal.time_known)
        self.assertFalse(abnormal.reason_known)
        self.assertTrue(abnormal.abnormal)
        self.assertIsNone(abnormal.interrupted_at)
        self.assertIsNone(abnormal.kind)
        self.assertEqual(abnormal.recovery_position, position)
        with self.assertRaises(ResumeContractError):
            InterruptionRecord(
                stage_task_id=identity.stage_task_id,
                attempt_id=1,
                started_at=_T0,
                interrupted_at=None,
                time_known=False,
                reason_known=False,
                kind=None,
                abnormal=False,
                recovery_position=position,
            )
        with self.assertRaises(ResumeContractError):
            InterruptionRecord(
                stage_task_id=identity.stage_task_id,
                attempt_id=1,
                started_at=_T0,
                interrupted_at=_T1,
                time_known=True,
                reason_known=True,
                kind=InterruptionKind.MANUAL_STOP,
                abnormal=True,
                recovery_position=position,
            )
        with self.assertRaises(ResumeContractError):
            InterruptionRecord(
                stage_task_id=identity.stage_task_id,
                attempt_id=1,
                started_at=_T0,
                interrupted_at=_T1,
                time_known=True,
                reason_known=True,
                kind=None,
                abnormal=True,
            )
        stopped = AttemptRecord(
            stage_task_id=identity.stage_task_id,
            attempt_id=1,
            started_at=_T0,
            ended_at=_T1,
            outcome=AttemptOutcome.STOPPED,
            interruption=InterruptionRecord(
                stage_task_id=identity.stage_task_id,
                attempt_id=1,
                started_at=_T0,
                interrupted_at=_T1,
                time_known=True,
                reason_known=True,
                kind=InterruptionKind.MANUAL_STOP,
                abnormal=False,
                recovery_position=position,
            ),
        )
        self.assertEqual(stopped.outcome, AttemptOutcome.STOPPED)
        with self.assertRaises(ResumeContractError):
            AttemptRecord(
                stage_task_id=identity.stage_task_id,
                attempt_id=2,
                started_at=_T0,
                ended_at=_T1,
                outcome=AttemptOutcome.STOPPED,
            )
        recovery = RecoveryRecord(
            stage_task_id=identity.stage_task_id,
            attempt_id=2,
            resumed_at=_T2,
            start_position=ResumeStartPosition(
                stage_task_id=identity.stage_task_id,
                stage=STAGE_CABLE_LOSS,
                scan_round=1,
                path="path2",
                frequency_ghz=2.4,
                power_dbm=None,
                target_input_dbm=None,
                reason="next_incomplete_path_frequency",
            ),
            explicit_continue=True,
            safety_check_id="safety-1",
        )
        self.assertTrue(recovery.explicit_continue)
        with self.assertRaises(ResumeContractError):
            RecoveryRecord(
                stage_task_id=identity.stage_task_id,
                attempt_id=2,
                resumed_at=_T2,
                start_position=recovery.start_position,
                explicit_continue=False,
                safety_check_id="safety-1",
            )
        with self.assertRaises(ResumeContractError):
            RecoveryRecord(
                stage_task_id=identity.stage_task_id,
                attempt_id=2,
                resumed_at=_T2,
                start_position=recovery.start_position,
                explicit_continue=True,
                safety_check_id="",
            )

    def test_timestamp_validator_is_strict_utc_rfc3339(self):
        self.assertEqual(validate_utc_timestamp(_T0), _T0)
        for value in ("2026-12-22T10:00:00+00:00", "2026-12-22 10:00:00", "2026-12-22T10:00:00", "", None):
            with self.subTest(value=value):
                with self.assertRaises((ResumeContractError, TypeError)):
                    validate_utc_timestamp(value)


class ResumeLifecycleStateMachineTests(unittest.TestCase):
    def test_transition_table_contains_expected_legal_events(self):
        expected = {
            (ResumeLifecycleState.MEASURING, ResumeEvent.COMMIT_POINT): ResumeLifecycleState.MEASURING,
            (ResumeLifecycleState.MEASURING, ResumeEvent.RESCAN): ResumeLifecycleState.MEASURING,
            (ResumeLifecycleState.MEASURING, ResumeEvent.STOP): ResumeLifecycleState.STOPPED,
            (ResumeLifecycleState.MEASURING, ResumeEvent.INTERRUPT): ResumeLifecycleState.INTERRUPTED,
            (ResumeLifecycleState.MEASURING, ResumeEvent.PROTECTION_ABORT): ResumeLifecycleState.PROTECTION_BLOCKED,
            (ResumeLifecycleState.MEASURING, ResumeEvent.MEASUREMENT_COMPLETE): ResumeLifecycleState.MEASUREMENT_COMPLETE,
            (ResumeLifecycleState.MEASURING, ResumeEvent.DELETE): ResumeLifecycleState.DELETED,
            (ResumeLifecycleState.STOPPED, ResumeEvent.CONTINUE): ResumeLifecycleState.MEASURING,
            (ResumeLifecycleState.INTERRUPTED, ResumeEvent.CONTINUE): ResumeLifecycleState.MEASURING,
            (ResumeLifecycleState.PROTECTION_BLOCKED, ResumeEvent.CONTINUE): ResumeLifecycleState.MEASURING,
            (ResumeLifecycleState.STOPPED, ResumeEvent.DELETE): ResumeLifecycleState.DELETED,
            (ResumeLifecycleState.INTERRUPTED, ResumeEvent.DELETE): ResumeLifecycleState.DELETED,
            (ResumeLifecycleState.PROTECTION_BLOCKED, ResumeEvent.DELETE): ResumeLifecycleState.DELETED,
        }
        actual = {
            (state, event): target
            for state, events in RESUME_TRANSITIONS.items()
            for event, target in events.items()
        }
        self.assertEqual(actual, expected)
        self.assertIs(INITIAL_RESUME_STATE, ResumeLifecycleState.MEASURING)
        created = evaluate_resume_transition(None, ResumeEvent.CREATE, ResumeFacts())
        self.assertTrue(created.allowed)
        self.assertEqual(created.to_state, ResumeLifecycleState.MEASURING)

    def test_legal_lifecycle_events(self):
        identity = _identity()
        point = _point(identity)
        start = ResumeStartPosition(
            stage_task_id=identity.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path2",
            frequency_ghz=2.4,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        self.assertTrue(
            evaluate_resume_transition(
                ResumeLifecycleState.MEASURING,
                ResumeEvent.COMMIT_POINT,
                ResumeFacts(point_valid=True, point_identity=point),
                stage_task_id=identity.stage_task_id,
            ).allowed
        )
        rescan = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.RESCAN,
            ResumeFacts(rescan_requested=True),
        )
        self.assertTrue(rescan.allowed)
        self.assertEqual(rescan.to_state, ResumeLifecycleState.MEASURING)
        for event, target in (
            (ResumeEvent.STOP, ResumeLifecycleState.STOPPED),
            (ResumeEvent.INTERRUPT, ResumeLifecycleState.INTERRUPTED),
        ):
            decision = evaluate_resume_transition(ResumeLifecycleState.MEASURING, event, ResumeFacts())
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.to_state, target)
        triggered = _point(identity, scan_round=1, frequency=2.5)
        protection_abort = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.PROTECTION_ABORT,
            ResumeFacts(protection_triggered_point=triggered, protection_active=True),
            stage_task_id=identity.stage_task_id,
        )
        self.assertTrue(protection_abort.allowed)
        self.assertEqual(protection_abort.to_state, ResumeLifecycleState.PROTECTION_BLOCKED)
        for state in (ResumeLifecycleState.STOPPED, ResumeLifecycleState.INTERRUPTED):
            decision = evaluate_resume_transition(
                state,
                ResumeEvent.CONTINUE,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    protection_cleared=True,
                    resume_start_position=start,
                ),
                stage_task_id=identity.stage_task_id,
            )
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.to_state, ResumeLifecycleState.MEASURING)
            self.assertFalse(decision.requires_protection_rescan)
        protection_start = ResumeStartPosition(
            stage_task_id=identity.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path1",
            frequency_ghz=2.5,
            power_dbm=None,
            target_input_dbm=None,
            reason="protection_rescan",
        )
        continue_protection = evaluate_resume_transition(
            ResumeLifecycleState.PROTECTION_BLOCKED,
            ResumeEvent.CONTINUE,
            ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=True,
                protection_cleared=True,
                protection_triggered_point=triggered,
                resume_start_position=protection_start,
            ),
            stage_task_id=identity.stage_task_id,
        )
        self.assertTrue(continue_protection.allowed)
        self.assertEqual(continue_protection.to_state, ResumeLifecycleState.MEASURING)
        self.assertTrue(continue_protection.requires_protection_rescan)
        self.assertEqual(continue_protection.rescan_start, protection_start)
        complete = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.MEASUREMENT_COMPLETE,
            ResumeFacts(
                valid_points_complete=True,
                grid_complete=True,
                complete_valid_round_exists=True,
                protection_active=False,
                protection_cleared=True,
            ),
        )
        self.assertTrue(complete.allowed)
        self.assertEqual(complete.to_state, ResumeLifecycleState.MEASUREMENT_COMPLETE)
        delete_facts = ResumeFacts(delete_delivery_eligible=True, delete_ownership_clear=True)
        for state in (
            ResumeLifecycleState.MEASURING,
            ResumeLifecycleState.STOPPED,
            ResumeLifecycleState.INTERRUPTED,
            ResumeLifecycleState.PROTECTION_BLOCKED,
        ):
            with self.subTest(delete_from=state):
                decision = evaluate_resume_transition(state, ResumeEvent.DELETE, delete_facts)
                self.assertTrue(decision.allowed)
                self.assertIs(decision.from_state, state)
                self.assertIs(decision.to_state, ResumeLifecycleState.DELETED)
        for facts in (ResumeFacts(), delete_facts):
            with self.subTest(delete_from=ResumeLifecycleState.MEASUREMENT_COMPLETE, facts=facts):
                decision = evaluate_resume_transition(
                    ResumeLifecycleState.MEASUREMENT_COMPLETE, ResumeEvent.DELETE, facts
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reason_code, "invalid_transition")
                self.assertIs(decision.to_state, ResumeLifecycleState.MEASUREMENT_COMPLETE)

    def test_illegal_and_guarded_lifecycle_transitions_are_rejected(self):
        identity = _identity()
        point = _point(identity)
        start = ResumeStartPosition(
            stage_task_id=identity.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path2",
            frequency_ghz=2.4,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        triggered = _point(identity, scan_round=1, frequency=2.5)
        cases = [
            ("explicit_continue_required", ResumeLifecycleState.STOPPED, ResumeEvent.CONTINUE, ResumeFacts(safety_check_passed=True, resume_start_position=start)),
            ("safety_check_required", ResumeLifecycleState.STOPPED, ResumeEvent.CONTINUE, ResumeFacts(explicit_user_continue=True, resume_start_position=start)),
            ("resume_start_required", ResumeLifecycleState.INTERRUPTED, ResumeEvent.CONTINUE, ResumeFacts(explicit_user_continue=True, safety_check_passed=True)),
            ("protection_clearance_required", ResumeLifecycleState.PROTECTION_BLOCKED, ResumeEvent.CONTINUE, ResumeFacts(explicit_user_continue=True, safety_check_passed=True, protection_triggered_point=triggered, resume_start_position=start)),
            ("protection_rescan_start_required", ResumeLifecycleState.PROTECTION_BLOCKED, ResumeEvent.CONTINUE, ResumeFacts(explicit_user_continue=True, safety_check_passed=True, protection_cleared=True, protection_triggered_point=triggered)),
            ("protection_rescan_wrong_start", ResumeLifecycleState.PROTECTION_BLOCKED, ResumeEvent.CONTINUE, ResumeFacts(explicit_user_continue=True, safety_check_passed=True, protection_cleared=True, protection_triggered_point=triggered, resume_start_position=start)),
            ("measurement_incomplete", ResumeLifecycleState.MEASURING, ResumeEvent.MEASUREMENT_COMPLETE, ResumeFacts(valid_points_complete=True, grid_complete=True, complete_valid_round_exists=False, protection_cleared=True)),
            ("protection_active", ResumeLifecycleState.MEASURING, ResumeEvent.MEASUREMENT_COMPLETE, ResumeFacts(valid_points_complete=True, grid_complete=True, complete_valid_round_exists=True, protection_active=True, protection_cleared=True)),
            ("point_invalid", ResumeLifecycleState.MEASURING, ResumeEvent.COMMIT_POINT, ResumeFacts(point_valid=False)),
            ("point_identity_mismatch", ResumeLifecycleState.MEASURING, ResumeEvent.COMMIT_POINT, ResumeFacts(point_valid=True, point_identity=_point(_identity(stage=STAGE_AMPLIFIER)))),
            ("protection_active", ResumeLifecycleState.MEASURING, ResumeEvent.RESCAN, ResumeFacts(rescan_requested=True, protection_active=True)),
            ("delete_delivery_not_eligible", ResumeLifecycleState.MEASURING, ResumeEvent.DELETE, ResumeFacts()),
            ("delete_delivery_not_eligible", ResumeLifecycleState.STOPPED, ResumeEvent.DELETE, ResumeFacts(delete_ownership_clear=True)),
            ("delete_ownership_not_clear", ResumeLifecycleState.INTERRUPTED, ResumeEvent.DELETE, ResumeFacts(delete_delivery_eligible=True)),
            ("delete_ownership_not_clear", ResumeLifecycleState.PROTECTION_BLOCKED, ResumeEvent.DELETE, ResumeFacts(delete_delivery_eligible=True)),
        ]
        for expected_reason, state, event, facts in cases:
            with self.subTest(reason=expected_reason, state=state, event=event):
                decision = evaluate_resume_transition(
                    state,
                    event,
                    facts,
                    stage_task_id=identity.stage_task_id,
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.to_state, state)
                self.assertEqual(decision.reason_code, expected_reason)
        # 未列出的组合全部拒绝（含 DELETED 的任意事件与从完成/停止回退）。
        legal = {
            (state, event)
            for state, events in RESUME_TRANSITIONS.items()
            for event in events
        }
        for state in ResumeLifecycleState:
            for event in ResumeEvent:
                if (state, event) in legal:
                    continue
                with self.subTest(unlisted_state=state, unlisted_event=event):
                    decision = evaluate_resume_transition(state, event, ResumeFacts())
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.to_state, state)
                    if event is ResumeEvent.CREATE:
                        self.assertEqual(decision.reason_code, "already_created")
                    else:
                        self.assertEqual(decision.reason_code, "invalid_transition")
        for event in ResumeEvent:
            decision = evaluate_resume_transition(ResumeLifecycleState.DELETED, event, ResumeFacts())
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.to_state, ResumeLifecycleState.DELETED)

    def test_read_only_discovery_and_continue_safety_are_separate_ports(self):
        read_only = _protocol_method_names(ResumeReadOnlyStorePort)
        store = _protocol_method_names(ResumeStorePort)
        safety = _protocol_method_names(ResumeSafetyCheckPort)
        management = _protocol_method_names(ResumeManagementPort)
        discovery = _protocol_method_names(ResumeDiscoveryPort)
        self.assertEqual(
            read_only,
            {
                "list_tasks",
                "load_task",
                "read_summary",
                "read_progress",
                "read_formal_result_round",
                "read_frozen_document",
            },
        )
        self.assertTrue(read_only <= store)
        self.assertTrue(
            {
                "create_task",
                "commit_point",
                "transition_delivery_status",
                "save_scan_round",
                "save_attempt",
                "save_recovery",
                "save_protection",
                "update_display_name",
                "retire_unfinished_task",
                "close_stale_active_attempts",
            }
            <= store
        )
        self.assertNotIn("delete_task", store)
        self.assertNotIn("retire_unfinished_task", read_only)
        self.assertNotIn("close_stale_active_attempts", read_only)
        forbidded_read_only_actions = {
            "start",
            "start_measurement",
            "continue",
            "continue_measurement",
            "resume",
            "resume_measurement",
            "measure",
            "commit",
            "commit_point",
            "write",
            "delete",
            "rename",
            "power_on",
            "rf_on",
            "connect",
        }
        self.assertEqual(read_only & forbidded_read_only_actions, set())
        self.assertEqual(discovery, {"list_incomplete_tasks", "load_task"})
        self.assertEqual(discovery & forbidded_read_only_actions, set())
        self.assertEqual(safety, {"check"})
        self.assertEqual(management, {"rename_task", "delete_task", "restart_task"})
        self.assertTrue(issubclass(ResumeStoreCorruptionError, ResumeStoreError))
        self.assertTrue(issubclass(ResumeSafetyCheckError, RuntimeError))
        # 只读/管理/安全端口模块都不得依赖仪器或基础设施实现。
        for relative in (
            "application/dto/resume.py",
            "application/ports/resume_store.py",
            "application/ports/resume_safety.py",
            "application/ports/resume_management.py",
        ):
            tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
            imported = {
                node.module
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module
            } | {
                alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for alias in node.names
            }
            for module in imported:
                with self.subTest(relative=relative, module=module):
                    self.assertNotIn(module.split(".")[0], {"app", "infrastructure", "instrument", "presentation", "PySide6", "PyQt5"})

    def test_safety_check_request_requires_explicit_continue_and_all_conditions(self):
        identity = _identity()
        request = ResumeSafetyCheckRequest(
            stage_task_id=identity.stage_task_id,
            explicit_user_continue=False,
            instrument_connection_verified=True,
            wiring_confirmed=True,
            power_confirmed=True,
            configuration_confirmed=True,
            calibration_confirmed=True,
            communication_recovered=True,
            protection_cause_cleared=True,
            device_actual_safety_confirmed=True,
        )
        blocked = evaluate_resume_safety_check(request, checked_at=_T1)
        self.assertIsInstance(blocked, ResumeSafetyCheckResult)
        self.assertFalse(blocked.passed)
        self.assertIn("explicit_continue_required", blocked.blocking_reasons)
        passed_request = ResumeSafetyCheckRequest(
            stage_task_id=identity.stage_task_id,
            explicit_user_continue=True,
            instrument_connection_verified=True,
            wiring_confirmed=True,
            power_confirmed=True,
            configuration_confirmed=True,
            calibration_confirmed=True,
            communication_recovered=True,
            protection_cause_cleared=True,
            device_actual_safety_confirmed=True,
        )
        passed = evaluate_resume_safety_check(passed_request, checked_at=_T1)
        self.assertTrue(passed.passed)
        self.assertEqual(passed.blocking_reasons, ())
        self.assertEqual(passed.checked_at, _T1)
        with self.assertRaises(ResumeContractError):
            ResumeSafetyCheckResult(
                stage_task_id=identity.stage_task_id,
                passed=True,
                blocking_reasons=("x",),
                checked_at=_T1,
            )
        with self.assertRaises(ResumeContractError):
            ResumeSafetyCheckResult(
                stage_task_id=identity.stage_task_id,
                passed=False,
                blocking_reasons=(),
                checked_at=_T1,
            )
        incomplete = ResumeSafetyCheckRequest(
            stage_task_id=identity.stage_task_id,
            explicit_user_continue=True,
            instrument_connection_verified=False,
            wiring_confirmed=True,
            power_confirmed=True,
            configuration_confirmed=True,
            calibration_confirmed=True,
            communication_recovered=True,
            protection_cause_cleared=False,
            device_actual_safety_confirmed=True,
        )
        result = evaluate_resume_safety_check(incomplete, checked_at=_T1)
        self.assertFalse(result.passed)
        self.assertIn("instrument_connection_unverified", result.blocking_reasons)
        self.assertIn("protection_cause_not_cleared", result.blocking_reasons)


class ResumeDtoTests(unittest.TestCase):
    def test_frozen_document_hash_and_reference_validation(self):
        identity = _identity()
        body = b'{"schema_version": 1, "value": 1.5}'
        document = FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="1.0",
            body=body,
            source_path="config.json",
        )
        reference = document.reference
        self.assertIsInstance(reference, FrozenDocumentReference)
        self.assertEqual(reference.sha256, document.sha256)
        self.assertEqual(len(reference.sha256), 64)
        self.assertTrue(reference.sha256 == reference.sha256.lower())
        self.assertEqual(reference.source_path, "config.json")
        self.assertEqual(document.body, body)
        with self.assertRaises(ResumeContractError):
            FrozenDocumentReference(
                stage_task_id=identity.stage_task_id,
                kind=FrozenDocumentKind.CONFIG,
                sha256="ABC",
                schema_version="1.0",
            )
        with self.assertRaises(ResumeContractError):
            FrozenDocument(
                stage_task_id=identity.stage_task_id,
                kind=FrozenDocumentKind.CONFIG,
                schema_version="",
                body=body,
            )

    def test_create_request_carries_target_grid_and_planned_total_is_grid_authority(self):
        for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER):
            with self.subTest(stage=stage):
                identity = _identity(stage=stage)
                grid = _grid(identity)
                self.assertEqual(grid.planned_points_total, 4)
                self.assertEqual(grid.stage_task_id, identity.stage_task_id)
                config = FrozenDocument(
                    stage_task_id=identity.stage_task_id,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="1.0",
                    body=b"{}",
                )
                request = CreateResumeTaskRequest(
                    identity=identity,
                    grid=grid,
                    created_at=_T0,
                    frozen_documents=(config,),
                )
                self.assertIs(request.grid, grid)
                self.assertTrue(grid.contains_point(_point(identity)))
                self.assertFalse(
                    grid.contains_point(_point(identity, frequency=9.0))
                )
                foreign_stage = (
                    STAGE_DRIVER_MAPPING
                    if stage != STAGE_DRIVER_MAPPING
                    else STAGE_CABLE_LOSS
                )
                self.assertFalse(
                    grid.contains_point(_point(_identity(stage=foreign_stage)))
                )
        identity = _identity()
        other = _identity(stage=STAGE_AMPLIFIER)
        config = FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="1.0",
            body=b"{}",
        )
        with self.assertRaises(ResumeContractError):
            CreateResumeTaskRequest(
                identity=identity,
                grid=_grid(other),
                created_at=_T0,
                frozen_documents=(config,),
            )

    def test_create_request_requires_matching_stage_documents_and_config(self):
        identity = _identity()
        other = _identity(stage=STAGE_AMPLIFIER)
        config = FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="1.0",
            body=b"{}",
        )
        calibration = FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CALIBRATION,
            schema_version="1.0",
            body=b'{"cable1": 1.0}',
        )
        self.assertEqual(
            CreateResumeTaskRequest(
                identity=identity,
                grid=_grid(identity),
                created_at=_T0,
                frozen_documents=(config, calibration),
            ).identity,
            identity,
        )
        with self.assertRaises(ResumeContractError):
            CreateResumeTaskRequest(
                identity=identity,
                grid=_grid(identity),
                created_at=_T0,
                frozen_documents=(calibration,),
            )
        with self.assertRaises(ResumeContractError):
            CreateResumeTaskRequest(
                identity=identity,
                grid=_grid(identity),
                created_at=_T0,
                frozen_documents=(
                    config,
                    FrozenDocument(
                        stage_task_id=other.stage_task_id,
                        kind=FrozenDocumentKind.CALIBRATION,
                        schema_version="1.0",
                        body=b"{}",
                    ),
                ),
            )
        with self.assertRaises(ResumeContractError):
            CreateResumeTaskRequest(
                identity=identity,
                grid=_grid(identity),
                created_at=_T0,
                frozen_documents=(
                    config,
                    FrozenDocument(
                        stage_task_id=identity.stage_task_id,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="1.0",
                        body=b"{}",
                    ),
                ),
            )

    def test_summary_and_detail_are_stage_scoped_read_only_views(self):
        identity = _identity(stage=STAGE_DRIVER_MAPPING)
        grid = _grid(identity)
        markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
            completed_target_points=((2.4, 10.0), (2.4, 12.0)),
        )
        progress = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            planned_points_total=4,
            committed_valid_points=2,
            markers=markers,
            last_committed=RecoveryPosition(
                stage_task_id=identity.stage_task_id,
                scan_round=1,
                point=_point(identity, frequency=2.4, target=12.0),
                valid_points=2,
            ),
        )
        round_ = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.INTERRUPTED,
            started_at=_T0,
            ended_at=_T1,
        )
        summary = ResumeTaskSummary(
            identity=identity,
            created_at=_T0,
            display_name="测试任务",
            delivery_status=TaskDeliveryStatus.MEASURING,
            resume_state=ResumeLifecycleState.INTERRUPTED,
            progress=progress,
            last_interruption=None,
            protection=None,
            frozen_config_sha256="a" * 64,
            frozen_calibration_sha256="b" * 64,
        )
        self.assertEqual(summary.stage_task_id, identity.stage_task_id)
        self.assertEqual(summary.measurement_type, MEASUREMENT_TYPE_DRIVER_POWER_MAPPING)
        detail = ResumeTaskDetail(
            summary=summary,
            frozen_documents=(),
            rounds=(round_,),
            attempts=(),
            recoveries=(),
            points=(),
        )
        self.assertEqual(detail.summary, summary)
        self.assertIsNone(detail.formal_result_round)
        foreign = ScanRound(
            stage_task_id=_identity(stage=STAGE_AMPLIFIER).stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.INTERRUPTED,
            started_at=_T0,
            ended_at=_T1,
        )
        with self.assertRaises(ResumeContractError):
            ResumeTaskDetail(
                summary=summary,
                frozen_documents=(),
                rounds=(foreign,),
                attempts=(),
                recoveries=(),
                points=(),
            )
        with self.assertRaises(ResumeContractError):
            ResumeTaskSummary(
                identity=identity,
                created_at=_T0,
                display_name="",
                delivery_status=TaskDeliveryStatus.MEASURING,
                resume_state=ResumeLifecycleState.INTERRUPTED,
                progress=progress,
                last_interruption=None,
                protection=None,
                frozen_config_sha256="a" * 64,
                frozen_calibration_sha256="b" * 64,
            )

    def test_management_requests_and_restart_preserve_original_task(self):
        original = _identity(run_id="20261222T100000Z_a1b2c3d4", stage=STAGE_CABLE_LOSS)
        replacement_identity = _identity(
            run_id="20261222T110000Z_b2c3d4e5", stage=STAGE_CABLE_LOSS
        )

        def _request_for(candidate_identity: StageTaskIdentity) -> CreateResumeTaskRequest:
            config = FrozenDocument(
                stage_task_id=candidate_identity.stage_task_id,
                kind=FrozenDocumentKind.CONFIG,
                schema_version="1.0",
                body=b"{}",
            )
            return CreateResumeTaskRequest(
                identity=candidate_identity,
                grid=_grid(candidate_identity),
                created_at=_T1,
                frozen_documents=(config,),
            )

        replacement = _request_for(replacement_identity)
        request = RestartResumeTaskRequest(
            original_stage_task_id=original.stage_task_id,
            replacement=replacement,
        )
        self.assertNotEqual(original.run_id, replacement.identity.run_id)
        self.assertEqual(original.stage, replacement.identity.stage)
        self.assertNotEqual(request.original_stage_task_id, replacement.identity.stage_task_id)
        self.assertEqual(
            RenameResumeTaskRequest(stage_task_id=original.stage_task_id, new_name="新名称").new_name,
            "新名称",
        )
        self.assertEqual(
            DeleteResumeTaskRequest(stage_task_id=original.stage_task_id).stage_task_id,
            original.stage_task_id,
        )
        # 原 stage_task_id 相等、同 run_id 同 stage、同 run_id 异 stage、新 run_id 异 stage 全部拒绝。
        same_run_same_stage = _identity(
            run_id=original.run_id, stage=STAGE_CABLE_LOSS
        )
        same_run_other_stage = _identity(
            run_id=original.run_id, stage=STAGE_AMPLIFIER
        )
        new_run_other_stage = _identity(
            run_id="20261222T120000Z_c3d4e5f6", stage=STAGE_AMPLIFIER
        )
        for bad_replacement in (
            _request_for(same_run_same_stage),
            _request_for(same_run_other_stage),
            _request_for(new_run_other_stage),
        ):
            with self.subTest(bad_stage_task_id=bad_replacement.identity.stage_task_id):
                with self.assertRaises(ResumeContractError):
                    RestartResumeTaskRequest(
                        original_stage_task_id=original.stage_task_id,
                        replacement=bad_replacement,
                    )
        with self.assertRaises(ResumeContractError):
            RestartResumeTaskRequest(
                original_stage_task_id=replacement_identity.stage_task_id,
                replacement=replacement,
            )
        with self.assertRaises(ResumeContractError):
            RenameResumeTaskRequest(stage_task_id=original.stage_task_id, new_name="  ")

    def test_delete_domain_matrix_two_state_domains_and_bool_flags(self):
        delete_sources = {
            state: RESUME_TRANSITIONS[state][ResumeEvent.DELETE]
            for state in ResumeLifecycleState
            if ResumeEvent.DELETE in RESUME_TRANSITIONS.get(state, {})
        }
        expected_delete_states = {
            ResumeLifecycleState.MEASURING,
            ResumeLifecycleState.STOPPED,
            ResumeLifecycleState.INTERRUPTED,
            ResumeLifecycleState.PROTECTION_BLOCKED,
        }
        self.assertEqual(set(delete_sources), expected_delete_states)
        for target in delete_sources.values():
            self.assertIs(target, ResumeLifecycleState.DELETED)

        for state in sorted(expected_delete_states, key=lambda item: item.value):
            with self.subTest(state=state):
                default_denied = evaluate_resume_transition(
                    state, ResumeEvent.DELETE, ResumeFacts()
                )
                self.assertFalse(default_denied.allowed)
                self.assertEqual(default_denied.reason_code, "delete_delivery_not_eligible")
                self.assertIs(default_denied.to_state, state)

                ownership_denied = evaluate_resume_transition(
                    state,
                    ResumeEvent.DELETE,
                    ResumeFacts(delete_delivery_eligible=True),
                )
                self.assertFalse(ownership_denied.allowed)
                self.assertEqual(ownership_denied.reason_code, "delete_ownership_not_clear")

                delivery_first = evaluate_resume_transition(
                    state,
                    ResumeEvent.DELETE,
                    ResumeFacts(delete_ownership_clear=True),
                )
                self.assertEqual(
                    delivery_first.reason_code, "delete_delivery_not_eligible"
                )

                allowed = evaluate_resume_transition(
                    state,
                    ResumeEvent.DELETE,
                    ResumeFacts(
                        delete_delivery_eligible=True, delete_ownership_clear=True
                    ),
                )
                self.assertTrue(allowed.allowed)
                self.assertIs(allowed.from_state, state)
                self.assertIs(allowed.to_state, ResumeLifecycleState.DELETED)

        both_true = ResumeFacts(
            delete_delivery_eligible=True, delete_ownership_clear=True
        )
        for state in (ResumeLifecycleState.MEASUREMENT_COMPLETE, ResumeLifecycleState.DELETED):
            for facts in (ResumeFacts(), both_true):
                decision = evaluate_resume_transition(state, ResumeEvent.DELETE, facts)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reason_code, "invalid_transition")

        for bad_value in (1, 0, None, "true", "false"):
            for field_name in ("delete_delivery_eligible", "delete_ownership_clear"):
                with self.subTest(field=field_name, bad_value=bad_value):
                    with self.assertRaises(ResumeContractError):
                        ResumeFacts(**{field_name: bad_value})

        # 领域与应用源码无 must_stop_before_delete 与先 STOP 后 DELETE 分支。
        for package_dir in (ROOT / "domain", ROOT / "application"):
            for source_path in package_dir.rglob("*.py"):
                self.assertNotIn(
                    "must_stop_before_delete",
                    source_path.read_text(encoding="utf-8"),
                    str(source_path),
                )
        management_source = (
            ROOT / "application/resume/management_service.py"
        ).read_text(encoding="utf-8")
        management_tree = ast.parse(management_source)
        for node in ast.walk(management_tree):
            if isinstance(node, ast.FunctionDef) and node.name == "delete_task":
                attributes = [
                    attr.attr
                    for attr in ast.walk(node)
                    if isinstance(attr, ast.Attribute)
                ]
                self.assertNotIn("STOP", attributes)

    def test_point_commit_result_and_delivery_request_validate(self):
        identity = _identity(stage=STAGE_AMPLIFIER)
        markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
        )
        position = RecoveryPosition(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            point=_point(identity, scan_round=1, frequency=2.4, power=10.0),
            valid_points=1,
        )
        result = PointCommitResult(
            stage_task_id=identity.stage_task_id,
            accepted=True,
            idempotent_duplicate=False,
            last_committed=position,
            progress=ProgressSnapshot(
                stage_task_id=identity.stage_task_id,
                scan_round=1,
                planned_points_total=4,
                committed_valid_points=1,
                markers=markers,
                last_committed=position,
            ),
        )
        self.assertTrue(result.accepted)
        self.assertFalse(result.idempotent_duplicate)
        with self.assertRaises(ResumeContractError):
            PointCommitResult(
                stage_task_id=identity.stage_task_id,
                accepted=False,
                idempotent_duplicate=False,
                last_committed=RecoveryPosition(
                    stage_task_id=_identity(stage=STAGE_CABLE_LOSS).stage_task_id,
                    scan_round=1,
                    point=None,
                    valid_points=0,
                ),
                progress=result.progress,
            )
        transition_request = DeliveryTransitionRequest(
            stage_task_id=identity.stage_task_id,
            expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.DELIVERED,
            facts=DeliveryFacts(
                formal_result_registered=True,
                csv_completed=True,
                report_completed=True,
                artifact_files_verified=True,
            ),
        )
        self.assertEqual(transition_request.target, TaskDeliveryStatus.DELIVERED)
        with self.assertRaises(ResumeContractError):
            DeliveryTransitionRequest(
                stage_task_id="bad-id",
                expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                target=TaskDeliveryStatus.DELIVERED,
                facts=DeliveryFacts(),
            )


class IndependentReviewRegressionTests(unittest.TestCase):
    """独立审查 P1–P7 反证的回归测试及邻近合法边界。"""

    def test_p1_measurement_completion_rejects_markers_progress_mismatch(self):
        identity = _identity(stage=STAGE_AMPLIFIER)
        grid = _grid(identity)
        complete_markers = _complete_markers(identity)
        empty_markers = CompletionMarkers(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
        )
        progress = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            planned_points_total=2,
            committed_valid_points=2,
            markers=complete_markers,
            valid_frequencies=(2.4, 2.5),
        )
        completed_round = ScanRound(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            started_at=_T0,
            ended_at=_T1,
        )
        with self.assertRaises(ResumeContractError):
            evaluate_measurement_completion(
                markers=empty_markers,
                grid=grid,
                progress=progress,
                rounds=(completed_round,),
                protection=None,
            )
        from domain.resume.models import amplifier_progress_summary

        points = tuple(
            _amp_committed(identity, frequency=freq, power=p)
            for freq in grid.frequencies
            for p in grid.power_points_dbm
        )
        union, closed_freqs = amplifier_progress_summary(
            (completed_round,), points, grid,
            markers_by_round={1: complete_markers}, require_markers=True,
        )
        full_progress = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            planned_points_total=grid.planned_points_total,
            committed_valid_points=len(union),
            markers=complete_markers,
            valid_frequencies=closed_freqs,
        )
        matched = evaluate_measurement_completion(
            markers=complete_markers,
            grid=grid,
            progress=full_progress,
            rounds=(completed_round,),
            protection=None,
            points=points,
            amplifier_round_markers=(complete_markers,),
        )
        self.assertTrue(matched.measurement_complete)
        self.assertIn("grid_complete", vars(matched))

    def test_p2_continue_rejects_cross_stage_start_position(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        foreign_start = ResumeStartPosition(
            stage_task_id=amplifier.stage_task_id,
            stage=STAGE_AMPLIFIER,
            scan_round=2,
            path=None,
            frequency_ghz=2.4,
            power_dbm=10.0,
            target_input_dbm=None,
            reason="unfinished_frequency",
        )
        facts = ResumeFacts(
            explicit_user_continue=True,
            safety_check_passed=True,
            protection_cleared=True,
            resume_start_position=foreign_start,
        )
        for state in (ResumeLifecycleState.STOPPED, ResumeLifecycleState.INTERRUPTED):
            with self.subTest(state=state):
                decision = evaluate_resume_transition(
                    state,
                    ResumeEvent.CONTINUE,
                    facts,
                    stage_task_id=cable.stage_task_id,
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.to_state, state)
                self.assertEqual(decision.reason_code, "resume_start_stage_mismatch")
        own_start = ResumeStartPosition(
            stage_task_id=cable.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path2",
            frequency_ghz=2.4,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        allowed = evaluate_resume_transition(
            ResumeLifecycleState.STOPPED,
            ResumeEvent.CONTINUE,
            ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=True,
                resume_start_position=own_start,
            ),
            stage_task_id=cable.stage_task_id,
        )
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.to_state, ResumeLifecycleState.MEASURING)

    def test_p3_rescan_requires_explicit_rescan_request(self):
        denied = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.RESCAN,
            ResumeFacts(rescan_requested=False),
        )
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.to_state, ResumeLifecycleState.MEASURING)
        self.assertEqual(denied.reason_code, "rescan_not_requested")
        allowed = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.RESCAN,
            ResumeFacts(rescan_requested=True),
        )
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.to_state, ResumeLifecycleState.MEASURING)

    def test_p4_all_continue_rejects_active_or_uncleared_protection(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        start = ResumeStartPosition(
            stage_task_id=cable.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path2",
            frequency_ghz=2.4,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        triggered = _point(cable, scan_round=1, frequency=2.5, path="path1")
        for state in (ResumeLifecycleState.STOPPED, ResumeLifecycleState.INTERRUPTED):
            with self.subTest(state=state, case="active"):
                active = evaluate_resume_transition(
                    state,
                    ResumeEvent.CONTINUE,
                    ResumeFacts(
                        explicit_user_continue=True,
                        safety_check_passed=True,
                        protection_active=True,
                        protection_cleared=False,
                        resume_start_position=start,
                    ),
                    stage_task_id=cable.stage_task_id,
                )
                self.assertFalse(active.allowed)
                self.assertEqual(active.reason_code, "protection_active")
            with self.subTest(state=state, case="triggered_not_cleared"):
                uncleared = evaluate_resume_transition(
                    state,
                    ResumeEvent.CONTINUE,
                    ResumeFacts(
                        explicit_user_continue=True,
                        safety_check_passed=True,
                        protection_triggered_point=triggered,
                        protection_cleared=False,
                        resume_start_position=start,
                    ),
                    stage_task_id=cable.stage_task_id,
                )
                self.assertFalse(uncleared.allowed)
                self.assertEqual(uncleared.reason_code, "protection_clearance_required")
            with self.subTest(state=state, case="no_protection_stays_allowed"):
                normal = evaluate_resume_transition(
                    state,
                    ResumeEvent.CONTINUE,
                    ResumeFacts(
                        explicit_user_continue=True,
                        safety_check_passed=True,
                        resume_start_position=start,
                    ),
                    stage_task_id=cable.stage_task_id,
                )
                self.assertTrue(normal.allowed)
                self.assertEqual(normal.to_state, ResumeLifecycleState.MEASURING)
        cleared_aligned_start = ResumeStartPosition(
            stage_task_id=cable.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path1",
            frequency_ghz=2.5,
            power_dbm=None,
            target_input_dbm=None,
            reason="protection_rescan",
        )
        resumed = evaluate_resume_transition(
            ResumeLifecycleState.INTERRUPTED,
            ResumeEvent.CONTINUE,
            ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=True,
                protection_triggered_point=triggered,
                protection_cleared=True,
                resume_start_position=cleared_aligned_start,
            ),
            stage_task_id=cable.stage_task_id,
        )
        self.assertTrue(resumed.allowed)
        self.assertTrue(resumed.requires_protection_rescan)

    def test_p5_protected_continue_checks_ownership_and_alignment(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        triggered = LogicalPointIdentity(
            stage_task_id=amplifier.stage_task_id,
            measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
            scan_round=1,
            frequency_ghz=2.5,
            power_dbm=20.0,
        )
        protection_start = ResumeStartPosition(
            stage_task_id=amplifier.stage_task_id,
            stage=STAGE_AMPLIFIER,
            scan_round=2,
            path=None,
            frequency_ghz=2.5,
            power_dbm=10.0,
            target_input_dbm=None,
            reason="protection_rescan",
        )
        base_facts = ResumeFacts(
            explicit_user_continue=True,
            safety_check_passed=True,
            protection_cleared=True,
            protection_triggered_point=triggered,
            resume_start_position=protection_start,
        )
        cross_stage = evaluate_resume_transition(
            ResumeLifecycleState.PROTECTION_BLOCKED,
            ResumeEvent.CONTINUE,
            base_facts,
            stage_task_id=cable.stage_task_id,
        )
        self.assertFalse(cross_stage.allowed)
        self.assertEqual(cross_stage.reason_code, "protection_point_stage_mismatch")
        allowed = evaluate_resume_transition(
            ResumeLifecycleState.PROTECTION_BLOCKED,
            ResumeEvent.CONTINUE,
            base_facts,
            stage_task_id=amplifier.stage_task_id,
        )
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.to_state, ResumeLifecycleState.MEASURING)
        self.assertTrue(allowed.requires_protection_rescan)
        self.assertEqual(allowed.rescan_start, protection_start)
        # 保护仍激活时即使 cleared 标志为真也不得继续。
        active = evaluate_resume_transition(
            ResumeLifecycleState.PROTECTION_BLOCKED,
            ResumeEvent.CONTINUE,
            ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=True,
                protection_active=True,
                protection_cleared=True,
                protection_triggered_point=triggered,
                resume_start_position=protection_start,
            ),
            stage_task_id=amplifier.stage_task_id,
        )
        self.assertFalse(active.allowed)
        self.assertEqual(active.reason_code, "protection_active")
        # 安全门/显式继续缺失、起点原因/频率/轮次不对均拒绝。
        bad_cases = {
            "explicit_continue_required": ResumeFacts(
                explicit_user_continue=False,
                safety_check_passed=True,
                protection_cleared=True,
                protection_triggered_point=triggered,
                resume_start_position=protection_start,
            ),
            "safety_check_required": ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=False,
                protection_cleared=True,
                protection_triggered_point=triggered,
                resume_start_position=protection_start,
            ),
            "protection_rescan_wrong_start": ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=True,
                protection_cleared=True,
                protection_triggered_point=triggered,
                resume_start_position=ResumeStartPosition(
                    stage_task_id=amplifier.stage_task_id,
                    stage=STAGE_AMPLIFIER,
                    scan_round=2,
                    path=None,
                    frequency_ghz=2.4,
                    power_dbm=10.0,
                    target_input_dbm=None,
                    reason="protection_rescan",
                ),
            ),
        }
        for reason, facts in bad_cases.items():
            with self.subTest(reason=reason):
                decision = evaluate_resume_transition(
                    ResumeLifecycleState.PROTECTION_BLOCKED,
                    ResumeEvent.CONTINUE,
                    facts,
                    stage_task_id=amplifier.stage_task_id,
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reason_code, reason)
        wrong_reason_start = ResumeStartPosition(
            stage_task_id=amplifier.stage_task_id,
            stage=STAGE_AMPLIFIER,
            scan_round=2,
            path=None,
            frequency_ghz=2.5,
            power_dbm=10.0,
            target_input_dbm=None,
            reason="unfinished_frequency",
        )
        wrong_reason = evaluate_resume_transition(
            ResumeLifecycleState.PROTECTION_BLOCKED,
            ResumeEvent.CONTINUE,
            ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=True,
                protection_cleared=True,
                protection_triggered_point=triggered,
                resume_start_position=wrong_reason_start,
            ),
            stage_task_id=amplifier.stage_task_id,
        )
        self.assertFalse(wrong_reason.allowed)
        self.assertEqual(wrong_reason.reason_code, "protection_rescan_wrong_start")

    def test_p6_driver_start_uses_unified_frequency_completion_basis(self):
        driver = _identity(stage=STAGE_DRIVER_MAPPING)
        grid = _grid(driver)
        only_frequency_flags = CompletionMarkers(
            stage_task_id=driver.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4, 2.5),
        )
        self.assertFalse(only_frequency_flags.is_grid_complete(grid))
        start = determine_resume_start(
            driver.stage_task_id,
            grid,
            only_frequency_flags,
            next_scan_round=2,
        )
        self.assertIsNotNone(start)
        self.assertEqual(start.frequency_ghz, 2.4)
        self.assertEqual(start.target_input_dbm, 10.0)
        self.assertEqual(start.reason, "unfinished_frequency_group")

        first_frequency_complete = CompletionMarkers(
            stage_task_id=driver.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
            completed_target_points=((2.4, 10.0), (2.4, 12.0), (2.5, 10.0), (2.5, 12.0)),
        )
        self.assertFalse(first_frequency_complete.is_grid_complete(grid))
        next_start = determine_resume_start(
            driver.stage_task_id,
            grid,
            first_frequency_complete,
            next_scan_round=2,
        )
        self.assertIsNotNone(next_start)
        self.assertEqual(next_start.frequency_ghz, 2.5)
        self.assertEqual(next_start.target_input_dbm, 10.0)

        target_flags_only_for_second = CompletionMarkers(
            stage_task_id=driver.stage_task_id,
            scan_round=1,
            completed_frequencies=(2.4,),
            completed_target_points=((2.4, 10.0), (2.4, 12.0), (2.5, 10.0), (2.5, 12.0)),
        )
        self.assertEqual(
            determine_resume_start(
                driver.stage_task_id,
                grid,
                target_flags_only_for_second,
                next_scan_round=2,
            ).frequency_ghz,
            2.5,
        )
        complete = _complete_markers(driver)
        self.assertTrue(complete.is_grid_complete(grid))
        self.assertIsNone(
            determine_resume_start(
                driver.stage_task_id,
                grid,
                complete,
                next_scan_round=2,
            )
        )

    def test_p7_protection_abort_checks_triggered_point_ownership(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        triggered = LogicalPointIdentity(
            stage_task_id=amplifier.stage_task_id,
            measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
            scan_round=1,
            frequency_ghz=2.5,
            power_dbm=20.0,
        )
        cross_stage = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.PROTECTION_ABORT,
            ResumeFacts(
                protection_triggered_point=triggered,
                protection_active=True,
            ),
            stage_task_id=cable.stage_task_id,
        )
        self.assertFalse(cross_stage.allowed)
        self.assertEqual(cross_stage.to_state, ResumeLifecycleState.MEASURING)
        self.assertEqual(
            cross_stage.reason_code, "protection_point_stage_mismatch"
        )
        allowed = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.PROTECTION_ABORT,
            ResumeFacts(
                protection_triggered_point=triggered,
                protection_active=True,
            ),
            stage_task_id=amplifier.stage_task_id,
        )
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.to_state, ResumeLifecycleState.PROTECTION_BLOCKED)
        missing_point = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.PROTECTION_ABORT,
            ResumeFacts(protection_active=True),
        )
        self.assertFalse(missing_point.allowed)
        self.assertEqual(missing_point.reason_code, "protection_point_required")
        inactive = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.PROTECTION_ABORT,
            ResumeFacts(
                protection_triggered_point=triggered,
                protection_active=False,
            ),
            stage_task_id=amplifier.stage_task_id,
        )
        self.assertFalse(inactive.allowed)
        self.assertEqual(inactive.reason_code, "protection_not_active")

    def test_stage_ownership_validation_for_invalid_or_payload_facts(self):
        with self.assertRaises(ResumeContractError):
            evaluate_resume_transition(
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                ResumeFacts(),
                stage_task_id="bad-id",
            )
        with self.assertRaises(ResumeContractError):
            ResumeFacts(resume_start_position="not-a-position")
        with self.assertRaises(ResumeContractError):
            ResumeFacts(protection_triggered_point="not-a-point")
        with self.assertRaises(ResumeContractError):
            ResumeFacts(point_identity="not-a-point")
        cable = _identity(stage=STAGE_CABLE_LOSS)
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        protection = ProtectionRecord(
            stage_task_id=amplifier.stage_task_id,
            triggered=True,
            active=True,
            trigger_reason="input power protection",
            triggered_round=1,
            triggered_point=LogicalPointIdentity(
                stage_task_id=amplifier.stage_task_id,
                measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
                scan_round=1,
                frequency_ghz=2.5,
                power_dbm=20.0,
            ),
        )
        with self.assertRaises(ResumeContractError):
            determine_resume_start(
                cable.stage_task_id,
                _grid(cable),
                _complete_markers(cable),
                next_scan_round=2,
                protection=protection,
            )


class CrossStagePayloadUnifiedGuardTests(unittest.TestCase):
    """统一跨阶段 payload 守卫：进入事件分支前拒绝 foreign 归属。"""

    def _cable_and_foreign(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        foreign_point = LogicalPointIdentity(
            stage_task_id=amplifier.stage_task_id,
            measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
            scan_round=1,
            frequency_ghz=2.5,
            power_dbm=20.0,
        )
        foreign_trigger = LogicalPointIdentity(
            stage_task_id=amplifier.stage_task_id,
            measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
            scan_round=1,
            frequency_ghz=2.5,
            power_dbm=20.0,
        )
        foreign_start = ResumeStartPosition(
            stage_task_id=amplifier.stage_task_id,
            stage=STAGE_AMPLIFIER,
            scan_round=2,
            path=None,
            frequency_ghz=2.5,
            power_dbm=10.0,
            target_input_dbm=None,
            reason="protection_rescan",
        )
        own_point = LogicalPointIdentity(
            stage_task_id=cable.stage_task_id,
            measurement_type=MEASUREMENT_TYPE_CABLE_LOSS,
            scan_round=1,
            frequency_ghz=2.5,
            path="path1",
        )
        own_start = ResumeStartPosition(
            stage_task_id=cable.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path1",
            frequency_ghz=2.5,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        return cable, foreign_point, foreign_trigger, foreign_start, own_point, own_start

    def test_independent_matrix_accepted_cases_now_rejected(self):
        cable, foreign_point, foreign_trigger, foreign_start, own_point, own_start = (
            self._cable_and_foreign()
        )
        cases = [
            (
                "PROTECTION_ABORT foreign start_position (unused payload)",
                ResumeLifecycleState.MEASURING,
                ResumeEvent.PROTECTION_ABORT,
                dict(
                    protection_active=True,
                    protection_triggered_point=own_point,
                    resume_start_position=foreign_start,
                ),
                "resume_start_stage_mismatch",
            ),
            (
                "RESCAN foreign triggered_point + cleared=True",
                ResumeLifecycleState.MEASURING,
                ResumeEvent.RESCAN,
                dict(
                    rescan_requested=True,
                    protection_cleared=True,
                    protection_triggered_point=foreign_trigger,
                ),
                "protection_point_stage_mismatch",
            ),
            (
                "RESCAN foreign start_position (unused payload)",
                ResumeLifecycleState.MEASURING,
                ResumeEvent.RESCAN,
                dict(rescan_requested=True, resume_start_position=foreign_start),
                "resume_start_stage_mismatch",
            ),
            (
                "MEASUREMENT_COMPLETE foreign triggered_point + cleared=True",
                ResumeLifecycleState.MEASURING,
                ResumeEvent.MEASUREMENT_COMPLETE,
                dict(
                    valid_points_complete=True,
                    grid_complete=True,
                    complete_valid_round_exists=True,
                    protection_cleared=True,
                    protection_triggered_point=foreign_trigger,
                ),
                "protection_point_stage_mismatch",
            ),
            (
                "CONTINUE foreign point_identity (unused payload)",
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                dict(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    resume_start_position=own_start,
                    point_identity=foreign_point,
                ),
                "point_identity_mismatch",
            ),
        ]
        for name, state, event, fact_kwargs, expected_reason in cases:
            with self.subTest(case=name):
                decision = evaluate_resume_transition(
                    state,
                    event,
                    ResumeFacts(**fact_kwargs),
                    stage_task_id=cable.stage_task_id,
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.to_state, state)
                self.assertEqual(decision.reason_code, expected_reason)
                self.assertIsNone(decision.rescan_start)

    def test_all_three_payload_fields_guarded_before_every_event_branch(self):
        cable, foreign_point, foreign_trigger, foreign_start, own_point, own_start = (
            self._cable_and_foreign()
        )
        foreign_payloads = {
            "point_identity": (foreign_point, "point_identity_mismatch"),
            "protection_triggered_point": (
                foreign_trigger,
                "protection_point_stage_mismatch",
            ),
            "resume_start_position": (foreign_start, "resume_start_stage_mismatch"),
        }
        events = [
            (None, ResumeEvent.CREATE, {}),
            (ResumeLifecycleState.MEASURING, ResumeEvent.COMMIT_POINT, dict(point_valid=True)),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.PROTECTION_ABORT,
                dict(protection_active=True, protection_triggered_point=own_point),
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.RESCAN,
                dict(
                    rescan_requested=True,
                    protection_cleared=True,
                    protection_triggered_point=own_point,
                ),
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.MEASUREMENT_COMPLETE,
                dict(
                    valid_points_complete=True,
                    grid_complete=True,
                    complete_valid_round_exists=True,
                    protection_cleared=True,
                    protection_triggered_point=own_point,
                ),
            ),
            (ResumeLifecycleState.MEASURING, ResumeEvent.STOP, {}),
            (ResumeLifecycleState.MEASURING, ResumeEvent.INTERRUPT, {}),
            (
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                dict(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    resume_start_position=own_start,
                ),
            ),
            (ResumeLifecycleState.STOPPED, ResumeEvent.DELETE, {}),
        ]
        for state, event, base_facts in events:
            for field_name, (foreign_value, expected_reason) in foreign_payloads.items():
                with self.subTest(state=state, event=event, field=field_name):
                    fact_kwargs = dict(base_facts)
                    fact_kwargs[field_name] = foreign_value
                    decision = evaluate_resume_transition(
                        state,
                        event,
                        ResumeFacts(**fact_kwargs),
                        stage_task_id=cable.stage_task_id,
                    )
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.to_state, state)
                    self.assertEqual(decision.reason_code, expected_reason)
                    self.assertIsNone(decision.rescan_start)
            with self.subTest(state=state, event=event, field="all_three"):
                fact_kwargs = dict(base_facts)
                fact_kwargs.update(
                    {
                        "point_identity": foreign_point,
                        "protection_triggered_point": foreign_trigger,
                        "resume_start_position": foreign_start,
                    }
                )
                decision = evaluate_resume_transition(
                    state,
                    event,
                    ResumeFacts(**fact_kwargs),
                    stage_task_id=cable.stage_task_id,
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.to_state, state)
                self.assertEqual(decision.reason_code, "point_identity_mismatch")

    def test_same_stage_payloads_and_no_payload_keep_old_behavior(self):
        cable, _foreign_point, _foreign_trigger, _foreign_start, own_point, own_start = (
            self._cable_and_foreign()
        )
        own_cases = [
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.COMMIT_POINT,
                ResumeFacts(point_valid=True, point_identity=own_point),
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.PROTECTION_ABORT,
                ResumeFacts(
                    protection_active=True,
                    protection_triggered_point=own_point,
                    resume_start_position=own_start,
                ),
                ResumeLifecycleState.PROTECTION_BLOCKED,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.RESCAN,
                ResumeFacts(
                    rescan_requested=True,
                    protection_cleared=True,
                    protection_triggered_point=own_point,
                    resume_start_position=own_start,
                ),
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.MEASUREMENT_COMPLETE,
                ResumeFacts(
                    valid_points_complete=True,
                    grid_complete=True,
                    complete_valid_round_exists=True,
                    protection_cleared=True,
                    protection_triggered_point=own_point,
                    resume_start_position=own_start,
                ),
                ResumeLifecycleState.MEASUREMENT_COMPLETE,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.STOP,
                ResumeFacts(
                    point_identity=own_point,
                    protection_triggered_point=own_point,
                    resume_start_position=own_start,
                ),
                ResumeLifecycleState.STOPPED,
            ),
            (
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    point_identity=own_point,
                    resume_start_position=own_start,
                ),
                ResumeLifecycleState.MEASURING,
            ),
        ]
        for state, event, facts, expected_state in own_cases:
            with self.subTest(state=state, event=event):
                decision = evaluate_resume_transition(
                    state,
                    event,
                    facts,
                    stage_task_id=cable.stage_task_id,
                )
                self.assertTrue(decision.allowed)
                self.assertEqual(decision.to_state, expected_state)
        no_payload = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.STOP,
            ResumeFacts(),
            stage_task_id=cable.stage_task_id,
        )
        self.assertTrue(no_payload.allowed)
        self.assertEqual(no_payload.to_state, ResumeLifecycleState.STOPPED)
        # 主控裁决：携带阶段 payload 却缺目标 stage_task_id 必须 fail closed，
        # 在事件分派前拒绝并保持原状态，不再保留旧“None 视为未提供目标”语义。
        stop_missing_target = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.STOP,
            ResumeFacts(
                point_identity=LogicalPointIdentity(
                    stage_task_id=_identity(stage=STAGE_AMPLIFIER).stage_task_id,
                    measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
                    scan_round=1,
                    frequency_ghz=2.5,
                    power_dbm=20.0,
                ),
                protection_triggered_point=LogicalPointIdentity(
                    stage_task_id=_identity(stage=STAGE_AMPLIFIER).stage_task_id,
                    measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
                    scan_round=1,
                    frequency_ghz=2.5,
                    power_dbm=20.0,
                ),
                resume_start_position=ResumeStartPosition(
                    stage_task_id=_identity(stage=STAGE_AMPLIFIER).stage_task_id,
                    stage=STAGE_AMPLIFIER,
                    scan_round=2,
                    path=None,
                    frequency_ghz=2.5,
                    power_dbm=10.0,
                    target_input_dbm=None,
                    reason="protection_rescan",
                ),
            ),
        )
        self.assertFalse(stop_missing_target.allowed)
        self.assertEqual(stop_missing_target.to_state, ResumeLifecycleState.MEASURING)
        self.assertEqual(stop_missing_target.reason_code, "point_identity_stage_required")


class FailClosedMissingTargetStageTests(unittest.TestCase):
    """携带阶段数据的转换缺目标 stage_task_id 时统一在分派前 fail closed。"""

    def _payloads(self):
        cable = _identity(stage=STAGE_CABLE_LOSS)
        point = LogicalPointIdentity(
            stage_task_id=cable.stage_task_id,
            measurement_type=MEASUREMENT_TYPE_CABLE_LOSS,
            scan_round=1,
            frequency_ghz=2.5,
            path="path1",
        )
        start = ResumeStartPosition(
            stage_task_id=cable.stage_task_id,
            stage=STAGE_CABLE_LOSS,
            scan_round=2,
            path="path1",
            frequency_ghz=2.5,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        return cable, {
            "point_identity": (point, "point_identity_stage_required"),
            "protection_triggered_point": (
                point,
                "protection_point_stage_required",
            ),
            "resume_start_position": (start, "resume_start_stage_required"),
        }

    def test_stop_commit_continue_missing_target_rejected_with_state_preserved(self):
        cable, payloads = self._payloads()
        point_reason = "point_identity_stage_required"
        trigger_reason = "protection_point_stage_required"
        start_reason = "resume_start_stage_required"
        explicit_cases = [
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.STOP,
                ResumeFacts(point_identity=payloads["point_identity"][0]),
                ResumeLifecycleState.MEASURING,
                point_reason,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.STOP,
                ResumeFacts(protection_triggered_point=payloads["protection_triggered_point"][0]),
                ResumeLifecycleState.MEASURING,
                trigger_reason,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.STOP,
                ResumeFacts(resume_start_position=payloads["resume_start_position"][0]),
                ResumeLifecycleState.MEASURING,
                start_reason,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.COMMIT_POINT,
                ResumeFacts(point_valid=True, point_identity=payloads["point_identity"][0]),
                ResumeLifecycleState.MEASURING,
                point_reason,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.COMMIT_POINT,
                ResumeFacts(
                    point_valid=True,
                    protection_triggered_point=payloads["protection_triggered_point"][0],
                ),
                ResumeLifecycleState.MEASURING,
                trigger_reason,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.COMMIT_POINT,
                ResumeFacts(
                    point_valid=True,
                    resume_start_position=payloads["resume_start_position"][0],
                ),
                ResumeLifecycleState.MEASURING,
                start_reason,
            ),
            (
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    resume_start_position=payloads["resume_start_position"][0],
                ),
                ResumeLifecycleState.STOPPED,
                start_reason,
            ),
            (
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    point_identity=payloads["point_identity"][0],
                ),
                ResumeLifecycleState.STOPPED,
                point_reason,
            ),
            (
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    protection_triggered_point=payloads["protection_triggered_point"][0],
                ),
                ResumeLifecycleState.STOPPED,
                trigger_reason,
            ),
        ]
        for state, event, facts, expected_state, expected_reason in explicit_cases:
            with self.subTest(state=state, event=event, reason=expected_reason, facts=facts):
                decision = evaluate_resume_transition(state, event, facts)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.to_state, expected_state)
                self.assertEqual(decision.reason_code, expected_reason)
                self.assertIsNone(decision.rescan_start)
        # 多 payload 同时携带但缺目标：仍按统一守卫优先级拒绝。
        all_payloads = ResumeFacts(
            point_identity=payloads["point_identity"][0],
            protection_triggered_point=payloads["protection_triggered_point"][0],
            resume_start_position=payloads["resume_start_position"][0],
        )
        priority = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING, ResumeEvent.STOP, all_payloads
        )
        self.assertFalse(priority.allowed)
        self.assertEqual(priority.to_state, ResumeLifecycleState.MEASURING)
        self.assertEqual(priority.reason_code, point_reason)

    def test_all_three_payload_fields_missing_target_across_representative_events(self):
        cable, payloads = self._payloads()
        events = [
            (None, ResumeEvent.CREATE, {}, None),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.COMMIT_POINT,
                dict(point_valid=True),
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.PROTECTION_ABORT,
                dict(protection_active=True),
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.RESCAN,
                dict(rescan_requested=True),
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.MEASUREMENT_COMPLETE,
                dict(
                    valid_points_complete=True,
                    grid_complete=True,
                    complete_valid_round_exists=True,
                    protection_cleared=True,
                ),
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.STOP,
                {},
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.INTERRUPT,
                {},
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.STOPPED,
                ResumeEvent.CONTINUE,
                dict(explicit_user_continue=True, safety_check_passed=True),
                ResumeLifecycleState.STOPPED,
            ),
            (
                ResumeLifecycleState.STOPPED,
                ResumeEvent.DELETE,
                {},
                ResumeLifecycleState.STOPPED,
            ),
        ]
        for state, event, base_facts, expected_state in events:
            for field_name, (payload, expected_reason) in payloads.items():
                with self.subTest(state=state, event=event, field=field_name):
                    fact_kwargs = dict(base_facts)
                    fact_kwargs[field_name] = payload
                    decision = evaluate_resume_transition(
                        state, event, ResumeFacts(**fact_kwargs)
                    )
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.to_state, expected_state)
                    self.assertEqual(decision.reason_code, expected_reason)
                    self.assertIsNone(decision.rescan_start)

    def test_pure_transition_without_payload_may_omit_stage_task_id(self):
        cases = [
            (None, ResumeEvent.CREATE, ResumeFacts(), ResumeLifecycleState.MEASURING),
            (ResumeLifecycleState.MEASURING, ResumeEvent.STOP, ResumeFacts(), ResumeLifecycleState.STOPPED),
            (ResumeLifecycleState.MEASURING, ResumeEvent.INTERRUPT, ResumeFacts(), ResumeLifecycleState.INTERRUPTED),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.RESCAN,
                ResumeFacts(rescan_requested=True),
                ResumeLifecycleState.MEASURING,
            ),
            (
                ResumeLifecycleState.MEASURING,
                ResumeEvent.MEASUREMENT_COMPLETE,
                ResumeFacts(
                    valid_points_complete=True,
                    grid_complete=True,
                    complete_valid_round_exists=True,
                    protection_cleared=True,
                ),
                ResumeLifecycleState.MEASUREMENT_COMPLETE,
            ),
            (ResumeLifecycleState.STOPPED, ResumeEvent.DELETE, ResumeFacts(delete_delivery_eligible=True, delete_ownership_clear=True), ResumeLifecycleState.DELETED),
            (ResumeLifecycleState.MEASURING, ResumeEvent.DELETE, ResumeFacts(delete_delivery_eligible=True, delete_ownership_clear=True), ResumeLifecycleState.DELETED),
        ]
        for state, event, facts, expected_state in cases:
            with self.subTest(state=state, event=event):
                decision = evaluate_resume_transition(state, event, facts)
                self.assertTrue(decision.allowed)
                self.assertEqual(decision.to_state, expected_state)
                self.assertIsNone(decision.reason_code)

    def test_explicit_target_cross_stage_rejection_and_legal_same_stage_unchanged(self):
        cable, payloads = self._payloads()
        amplifier = _identity(stage=STAGE_AMPLIFIER)
        foreign_point = LogicalPointIdentity(
            stage_task_id=amplifier.stage_task_id,
            measurement_type=MEASUREMENT_TYPE_AMPLIFIER,
            scan_round=1,
            frequency_ghz=2.5,
            power_dbm=20.0,
        )
        rejected = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.STOP,
            ResumeFacts(point_identity=foreign_point),
            stage_task_id=cable.stage_task_id,
        )
        self.assertFalse(rejected.allowed)
        self.assertEqual(rejected.to_state, ResumeLifecycleState.MEASURING)
        self.assertEqual(rejected.reason_code, "point_identity_mismatch")
        allowed = evaluate_resume_transition(
            ResumeLifecycleState.MEASURING,
            ResumeEvent.COMMIT_POINT,
            ResumeFacts(
                point_valid=True,
                point_identity=payloads["point_identity"][0],
            ),
            stage_task_id=cable.stage_task_id,
        )
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.to_state, ResumeLifecycleState.MEASURING)


class AmplifierS24DomainContractTests(unittest.TestCase):
    """S2.4 用户定案：主功放跨轮选轮、选中轮并集进度、短网格/早停与保护边界。"""

    def setUp(self):
        self.identity = _identity(stage=STAGE_AMPLIFIER)

    def _grid(self, frequencies=(1.0, 2.0), powers=(0.0, 10.0, 20.0, 30.0, 40.0)):
        return PlannedMeasurementGrid(
            stage_task_id=self.identity.stage_task_id,
            stage=STAGE_AMPLIFIER,
            frequencies=tuple(frequencies),
            power_points_dbm=tuple(powers),
        )

    def _round(self, number, status=ScanRoundStatus.COMPLETED, started=_T0, ended=_T1):
        return ScanRound(
            stage_task_id=self.identity.stage_task_id,
            scan_round=number,
            status=status,
            started_at=started,
            ended_at=ended if status is not ScanRoundStatus.IN_PROGRESS else None,
            protection_triggered=status is ScanRoundStatus.PROTECTION_ABORTED,
        )

    def test_formal_curve_selects_latest_closed_round_per_frequency_not_stale_or_protected(self):
        identity = self.identity
        grid = self._grid()
        r1 = self._round(1)
        r2 = self._round(2, started=_T1, ended=_T2)
        r3_prot = self._round(3, status=ScanRoundStatus.PROTECTION_ABORTED, started=_T2, ended=_T3)
        rounds = (r1, r2, r3_prot)
        # 频点 1 在轮 1 和轮 2 都闭合（新值覆盖旧值）；轮 3 在频点 2 保护中止（2 点）
        points = tuple(
            _amp_committed(identity, scan_round=1, frequency=1.0, power=p, gain=20.0)
            for p in grid.power_points_dbm
        ) + tuple(
            _amp_committed(identity, scan_round=1, frequency=2.0, power=p, gain=20.0)
            for p in grid.power_points_dbm
        ) + tuple(
            _amp_committed(identity, scan_round=2, frequency=1.0, power=p, gain=15.0)
            for p in grid.power_points_dbm
        ) + tuple(
            _amp_committed(identity, scan_round=3, frequency=2.0, power=p)
            for p in (0.0, 10.0)
        )
        markers_by_round = {
            1: CompletionMarkers(
                stage_task_id=identity.stage_task_id, scan_round=1, completed_frequencies=(1.0, 2.0)
            ),
            2: CompletionMarkers(
                stage_task_id=identity.stage_task_id, scan_round=2, completed_frequencies=(1.0,)
            ),
        }
        selected = select_amplifier_formal_rounds(
            rounds, points, grid, markers_by_round=markers_by_round, require_markers=True
        )
        self.assertEqual({f: r.scan_round for f, r in selected.items()}, {1.0: 2, 2.0: 1})
        self.assertEqual(select_formal_result_round(rounds, stage_task_id=identity.stage_task_id), r2)

        # 进度：频点 1 有最新 IN_PROGRESS 轮 4（2 点），替代轮 2 的旧闭合 5 点；
        # 频点 2 最新保护中止轮 3 不计进度（0 点）——保护后需从首功率点新轮重扫。
        r4_ip = self._round(4, status=ScanRoundStatus.IN_PROGRESS, started=_T3, ended=None)
        p_ip = tuple(
            _amp_committed(identity, scan_round=4, frequency=1.0, power=p)
            for p in (0.0, 10.0)
        )
        all_points = points + p_ip
        all_rounds = rounds + (r4_ip,)
        progress_rounds = select_amplifier_progress_rounds(
            all_rounds, all_points, grid, markers_by_round=markers_by_round, require_markers=True
        )
        self.assertEqual(set(progress_rounds), {1.0})
        self.assertEqual(progress_rounds[1.0].scan_round, 4)
        union, closed_freqs = amplifier_progress_summary(
            all_rounds, all_points, grid, markers_by_round=markers_by_round, require_markers=True
        )
        self.assertEqual(len(union), 2)
        self.assertEqual(closed_freqs, ())
        self.assertLessEqual(len(union), grid.planned_points_total)

    def test_short_grid_full_sweep_closes_but_partial_does_not(self):
        identity = self.identity
        for powers in ((0.0,), (0.0, 10.0)):
            grid = self._grid(powers=powers)
            r1 = self._round(1)
            markers = CompletionMarkers(
                stage_task_id=identity.stage_task_id, scan_round=1, completed_frequencies=(1.0,)
            )
            # 两个频点，只测 1.0 测满、2.0 差 1 点或全部测满
            full_points = tuple(
                _amp_committed(identity, frequency=f, power=p)
                for f in grid.frequencies
                for p in powers
            )
            closed_rnd = self._round(1)
            self.assertTrue(
                amplifier_frequency_round_closure_valid(
                    full_points, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=False
                )
            )
            self.assertFalse(
                amplifier_frequency_round_closure_valid(
                    full_points, frequency_ghz=2.0, scan_round=2, grid=grid, closed=True, protected=False
                )
            )
            self.assertFalse(
                amplifier_frequency_round_closure_valid(
                    full_points, frequency_ghz=1.0, scan_round=1, grid=grid, closed=False, protected=False
                )
            )
            self.assertFalse(
                amplifier_frequency_round_closure_valid(
                    full_points, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=True
                )
            )
            partial_points = tuple(
                _amp_committed(identity, frequency=1.0, power=p)
                for p in powers[:-1]
            )
            self.assertFalse(
                amplifier_frequency_round_closure_valid(
                    partial_points,
                    frequency_ghz=1.0,
                    scan_round=1,
                    grid=grid,
                    closed=True,
                    protected=False,
                )
            )
            self.assertEqual(
                select_amplifier_formal_rounds(
                    (closed_rnd,),
                    full_points,
                    grid,
                    markers_by_round={1: markers},
                    require_all_frequencies=False,
                    require_markers=True,
                )[1.0],
                r1,
            )
            self.assertRaises(
                ResumeContractError,
                select_amplifier_formal_rounds,
                (closed_rnd,),
                full_points,
                grid,
                markers_by_round={1: markers},
                require_all_frequencies=True,
                require_markers=True,
            )

    def test_early_stop_formula_and_fourth_point_trigger_verified(self):
        identity = self.identity
        grid = self._grid(frequencies=(1.0,), powers=(0.0, 10.0, 20.0, 30.0, 40.0))
        # 仅 3 点即使压缩达标也不闭合（触发位置 index >= 3，至少 4 点采样）
        three_pts = (
            _amp_committed(identity, frequency=1.0, power=0.0, gain=20.0, compression_db=3.0),
            _amp_committed(identity, frequency=1.0, power=10.0, gain=20.0, compression_db=3.0),
            _amp_committed(identity, frequency=1.0, power=20.0, gain=20.0, compression_db=3.0),
        )
        self.assertFalse(
            amplifier_frequency_round_closure_valid(
                three_pts, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=False
            )
        )
        # 4 点但压缩差 2 dB < 3 dB：不满足早停公式，不闭合
        four_weak = three_pts + (
            _amp_committed(identity, frequency=1.0, power=30.0, gain=18.0, compression_db=3.0),
        )
        self.assertFalse(
            amplifier_frequency_round_closure_valid(
                four_weak, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=False
            )
        )
        # 第 4 点压缩 4.5 dB >= 3 dB：正常早停闭合，未采样的 40.0 不补写
        four_valid = three_pts + (
            _amp_committed(
                identity, frequency=1.0, power=30.0, gain=15.5, compression_db=3.0, compression_reached=True
            ),
        )
        self.assertTrue(
            amplifier_frequency_round_closure_valid(
                four_valid, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=False
            )
        )
        # 跳点（缺 10.0 却采了 20.0/30.0）不满足连续前缀，不闭合
        non_prefix = (four_valid[0], four_valid[2], four_valid[3])
        self.assertFalse(
            amplifier_frequency_round_closure_valid(
                non_prefix, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=False
            )
        )


if __name__ == "__main__":
    unittest.main()
